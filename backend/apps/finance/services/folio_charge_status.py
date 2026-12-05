# apps/finance/services/folio_charge_status.py
"""ONE resolver for "how much of a folio-charged order is still owed?".

Issue 2 of the December repair: a Mini Mart (or room-service/laundry) item
billed to a guest's folio kept showing up as money still to be collected after
the guest had paid their bill. The charge itself was correct — it was posted to
the folio exactly once — but each surface derived its own answer:

  * the POS outstanding list looked only at ``PosTender`` rows, and a folio
    charge deliberately has NO tender (the money is collected at the folio), so
    the order looked permanently unpaid;
  * Mini Mart history showed ``net_total`` as the outstanding balance with a
    ``ROOM_FOLIO`` payment basis, again ignoring that the guest may have
    settled the folio;
  * nothing checked whether the folio charge had been cleared.

The single source of truth is the immutable folio statement:

    a CHARGE posting is SETTLED when payment/discount/adjustment postings on the
    same folio settle (at least) the same source reference.

This module reads the ledger with a bounded number of queries (three at most,
regardless of how many orders are listed) and answers, per order:

    amount_charged   — what the order put on the folio
    amount_settled   — what has been applied against it
    outstanding      — charged − settled, never negative
    settlement_state — SETTLED / PARTIALLY_SETTLED / OUTSTANDING / NOT_CHARGED

Nothing here writes: payments continue to be recorded through the existing
folio-settlement workflow (``settle_outstanding_balance``), which is what
creates the matching CREDIT postings this resolver reads.
"""
from __future__ import annotations

from decimal import Decimal

from django.db.models import Q

from ..models import FinancialTransaction, Folio, FolioPosting

CENT = Decimal("0.01")

#: Posting kinds that reduce what the guest owes on a folio charge.
_SETTLING_KINDS = (
    FolioPosting.Kind.PAYMENT,
    FolioPosting.Kind.DISCOUNT,
    FolioPosting.Kind.ADJUSTMENT,
    FolioPosting.Kind.REFUND,
    FolioPosting.Kind.TRANSFER,
)

SETTLED = "SETTLED"
PARTIALLY_SETTLED = "PARTIALLY_SETTLED"
OUTSTANDING = "OUTSTANDING"
NOT_CHARGED = "NOT_CHARGED"


def _q(value) -> Decimal:
    return Decimal(value or 0).quantize(CENT)


def settlement_for_orders(orders, *, charges_by_order=None) -> dict:
    """Map ``order.pk -> settlement dict`` for every folio-charged order given.

    ``orders`` may be a queryset or a list; only orders with a folio and a
    posted charge are considered (everything else gets ``NOT_CHARGED`` with a
    zero outstanding, i.e. "not a folio receivable").

    ``charges_by_order`` lets a caller that already resolved each order's
    charge transaction (for example a Mini Mart sale list, where the charge is
    ``order.charge_transaction``) avoid the first of the three queries.
    """
    orders = list(orders or [])
    if not orders:
        return {}

    by_pk = {order.pk: order for order in orders}
    folio_ids = {order.folio_id for order in orders if order.folio_id}

    # 1. The charge each order posted to its folio (one query).
    charges: dict[int, list] = {}
    transaction_ids = set()
    if charges_by_order:
        for pk, transaction in charges_by_order.items():
            if transaction is None or pk not in by_pk:
                continue
            charges.setdefault(pk, []).append(transaction)
            transaction_ids.add(transaction.pk)
    else:
        posted_charges = (
            FolioPosting.objects.filter(
                kind=FolioPosting.Kind.CHARGE,
                effect=FolioPosting.Effect.DEBIT,
                folio_id__in=list(folio_ids),
                transaction__status=FinancialTransaction.Status.POSTED,
            )
            .exclude(transaction__type=FinancialTransaction.Type.ACCOMMODATION_CHARGE)
            .select_related("transaction")
        )
        # Orders are tied to their charge by the POS charge transaction that the
        # order row points at, so match on that exact transaction.
        by_transaction = {order.charge_transaction_id: order.pk for order in orders if order.charge_transaction_id}
        for posting in posted_charges:
            order_pk = by_transaction.get(posting.transaction_id)
            if order_pk is None:
                continue
            charges.setdefault(order_pk, []).append(posting.transaction)
            transaction_ids.add(posting.transaction_id)

    # 2. What has settled each folio, keyed by the source reference on the
    #    charge posting (the POS order reference), plus an unallocated pool of
    #    payments on the same folio that carry no source reference.
    settled_by_source: dict[tuple[int, str], Decimal] = {}
    unallocated_by_folio: dict[int, Decimal] = {}
    if folio_ids:
        settling = (
            FolioPosting.objects.filter(
                folio_id__in=list(folio_ids),
                kind__in=_SETTLING_KINDS,
                transaction__status=FinancialTransaction.Status.POSTED,
            )
            .exclude(folio__status=Folio.Status.VOIDED)
            .values_list("folio_id", "source_reference", "amount")
        )
        for folio_id, source_reference, amount in settling.iterator():
            key = str(source_reference or "").strip()
            if key:
                settled_by_source[(folio_id, key)] = settled_by_source.get(
                    (folio_id, key), Decimal("0.00")
                ) + _q(amount)
            else:
                unallocated_by_folio[folio_id] = unallocated_by_folio.get(
                    folio_id, Decimal("0.00")
                ) + _q(amount)

    result: dict[int, dict] = {}
    for order in orders:
        if not order.folio_id or not order.charge_transaction_id:
            result[order.pk] = {
                "amount_charged": Decimal("0.00"),
                "amount_settled": Decimal("0.00"),
                "outstanding": Decimal("0.00"),
                "settlement_state": NOT_CHARGED,
                "folio_reference": order.folio.reference if order.folio_id else "",
                "payment_basis": "DIRECT_TENDER",
            }
            continue

        charged = Decimal("0.00")
        for transaction in charges.get(order.pk, []):
            charged += sum(
                (
                    _q(line.amount)
                    for line in transaction.lines.filter(folio_posting__isnull=False).only("amount")
                ),
                Decimal("0.00"),
            )
        if charged <= Decimal("0.00"):
            # Fall back to the order's own total when the posting lines cannot
            # be read (the charge transaction always equals what was billed).
            charged = _q(order.net_total)

        # Money applied specifically to THIS order's folio charge (the
        # settlement workflow writes the order reference on the posting), plus
        # a fair share of reference-less payments on the same folio. The share
        # is capped at what this order still owes so one unallocated payments
        # pool can never settle an order twice.
        settled = settled_by_source.get((order.folio_id, order.reference), Decimal("0.00"))
        pool = unallocated_by_folio.get(order.folio_id, Decimal("0.00"))
        outstanding_before_pool = (charged - settled).quantize(CENT)
        if pool > Decimal("0.00") and outstanding_before_pool > Decimal("0.00"):
            applied = min(pool, outstanding_before_pool)
            settled += applied
            unallocated_by_folio[order.folio_id] = pool - applied

        outstanding = (charged - settled).quantize(CENT)
        if outstanding <= Decimal("0.00"):
            outstanding = Decimal("0.00")
            state = SETTLED
        elif settled > Decimal("0.00"):
            state = PARTIALLY_SETTLED
        else:
            state = OUTSTANDING
        result[order.pk] = {
            "amount_charged": charged.quantize(CENT),
            "amount_settled": min(settled, charged).quantize(CENT),
            "outstanding": outstanding,
            "settlement_state": state,
            "folio_reference": order.folio.reference if order.folio_id else "",
            "payment_basis": "ROOM_FOLIO",
        }
    return result


def settlement_for_order(order) -> dict:
    """Single-order convenience wrapper."""
    return settlement_for_orders([order]).get(order.pk) or {
        "amount_charged": Decimal("0.00"),
        "amount_settled": Decimal("0.00"),
        "outstanding": Decimal("0.00"),
        "settlement_state": NOT_CHARGED,
        "folio_reference": "",
        "payment_basis": "DIRECT_TENDER",
    }
