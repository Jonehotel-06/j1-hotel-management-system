# apps/finance/services/extension_charge_service.py
"""Post a stay-extension charge to the guest's folio as an approved credit.

Issue 5 of the December repair. Extending a stay used to be inseparable from
taking money: the confirm endpoint *required* ``amount_paid`` and recorded a
``Payment`` (and, for cash, moved the cashier's drawer). The desk could not let
a known guest stay another night on account.

This service is the one place an extension becomes money:

* the extra nights are billed at the rate the booking already carries (the same
  figures the quote/confirm path uses), plus tax and service fee pro rata;
* the charge is posted through the existing immutable ledger exactly ONCE
  (``source_key = extension-charge:<booking>:<new_check_out>``), so a retry or a
  double click cannot bill the nights twice;
* the receivable lands on the guest's main folio as a CHARGE posting, so it
  appears on the guest's statement and is settled later through the existing
  folio-settlement/payment workflow;
* revenue is recognised through the normal nightly accommodation posting (which
  runs over the new nights because the checkout date moved) — this entry books
  the RECEIVABLE and the corresponding deferred/unearned accommodation
  liability, never a second revenue line.

No payment row is created and nothing is marked paid. A zero-value payment is
specifically refused: the amount stays as a guest receivable until real money
is recorded.
"""
from __future__ import annotations

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.core.utils import hotel_today
from apps.finance.models import FinancialLine, FinancialTransaction, FolioPosting
from apps.stays.models import Stay

from . import accounting
from .folio_service import get_or_create_main_folio_for_stay
from .ledger_service import create_posted_transaction

CENT = Decimal("0.01")
ZERO = Decimal("0.00")

#: Chart account used to hold accommodation money that has been billed to the
#: guest but not yet recognised as revenue for an elapsed night. It is a
#: liability, which is what an extension charge is until the night is served.
UNEARNED_ACCOMMODATION = getattr(accounting, "UNEARNED_REVENUE", None) or accounting.GUEST_DEPOSITS


def _q(value) -> Decimal:
    return Decimal(value or 0).quantize(CENT)


def extension_source_key(*, booking, new_check_out) -> str:
    return f"extension-charge:{booking.booking_reference}:{new_check_out.isoformat()}"


def existing_extension_charge(*, booking, new_check_out):
    """The ledger entry already posted for this extension date, if any."""
    return FinancialTransaction.objects.filter(
        source_key=extension_source_key(booking=booking, new_check_out=new_check_out)
    ).first()


@transaction.atomic
def post_extension_charge_to_folio(
    *, booking, extension_amount, new_check_out, nights, actor=None, notes="", request=None
):
    """Bill one extension's extra nights to the guest folio on credit.

    Returns ``(transaction, created)``. ``created`` is False when this exact
    extension was already billed — the caller must then NOT record anything
    else for it.
    """
    amount = _q(extension_amount)
    if amount <= ZERO:
        raise ValidationError("An extension charge must be greater than zero.")

    stay = Stay.objects.select_for_update().filter(booking=booking).first()
    if stay is None:
        raise ValidationError(
            "This booking has no operational stay, so the extension cannot be "
            "posted to a folio. Extend a checked-in stay, or collect payment for "
            "a reservation that has not arrived."
        )
    if stay.status not in (Stay.Status.IN_HOUSE, Stay.Status.EXPECTED):
        raise ValidationError(
            "The extension charge can only be posted to an in-house (or arriving) stay's folio."
        )
    folio, _ = get_or_create_main_folio_for_stay(stay=stay, actor=actor)
    if folio.status.name != "OPEN":
        raise ValidationError("The guest's folio is not open, so the extension charge cannot be posted.")

    # Tax/fee are carried on the booking as a proportion of the stay total, so
    # the extension inherits the same commercial terms instead of inventing new
    # ones. Net is the residual, exactly like the nightly recogniser does.
    total_amount = _q(booking.total_amount) or amount
    tax_total = _q(booking.tax_amount)
    fee_total = _q(booking.fee_amount)
    gross = amount
    if total_amount > ZERO and (tax_total + fee_total) > ZERO:
        ratio = (gross / total_amount).quantize(Decimal("0.000001"))
        tax = _q(tax_total * ratio)
        fee = _q(fee_total * ratio)
        if tax + fee >= gross:  # pathological config: keep the entry balanced
            tax, fee = ZERO, ZERO
    else:
        tax, fee = ZERO, ZERO
    net = _q(gross - tax - fee)

    source_key = extension_source_key(booking=booking, new_check_out=new_check_out)
    description = f"Accommodation extension to {new_check_out.isoformat()} ({nights} night(s))"
    lines = [
        {
            "account_code": accounting.ACCOUNTS_RECEIVABLE,
            "direction": FinancialLine.Direction.DEBIT,
            "amount": gross,
            "folio": folio,
            "description": description,
        },
        {
            "account_code": UNEARNED_ACCOMMODATION,
            "direction": FinancialLine.Direction.CREDIT,
            "amount": net,
            "description": f"Accommodation billed in advance — {description}",
        },
    ]
    if tax > ZERO:
        lines.append(
            {
                "account_code": accounting.TAX_PAYABLE,
                "direction": FinancialLine.Direction.CREDIT,
                "amount": tax,
                "description": f"Tax on {description}",
            }
        )
    if fee > ZERO:
        lines.append(
            {
                "account_code": accounting.SERVICE_FEE_REVENUE,
                "direction": FinancialLine.Direction.CREDIT,
                "amount": fee,
                "description": f"Service fee on {description}",
            }
        )

    financial_transaction, created = create_posted_transaction(
        transaction_type=FinancialTransaction.Type.OTHER_CHARGE,
        source_key=source_key,
        idempotency_key=source_key,
        actor=actor,
        source_reference=booking.booking_reference,
        external_reference=stay.reference,
        narrative=description,
        currency=booking.currency,
        business_date=hotel_today(),
        metadata={
            "booking_reference": booking.booking_reference,
            "stay_reference": stay.reference,
            "folio_reference": folio.reference,
            "new_check_out": new_check_out.isoformat(),
            "additional_nights": nights,
            "extension_amount": str(gross),
            "credit_extension": True,
            "on_credit": True,
            "billed_at": timezone.now().isoformat(),
        },
        lines=lines,
        postings=[
            {
                "line_index": 0,
                "folio": folio,
                "kind": FolioPosting.Kind.CHARGE,
                "effect": FolioPosting.Effect.DEBIT,
                "amount": gross,
                # The reference is on the posting so the folio settlement
                # resolver can tie a later payment to this exact charge.
                "source_reference": source_key,
                "description": description,
            }
        ],
    )
    if not created:
        # Idempotent replay: the nights are already billed and the folio already
        # carries the receivable. Nothing else may be recorded for this call.
        return financial_transaction, False
    return financial_transaction, True


def extension_charge_outstanding(*, booking) -> Decimal:
    """Unsettled amount of every credit extension charge on this booking."""
    from .folio_charge_status import settlement_for_orders  # noqa: F401  (shared helpers)

    rows = (
        FolioPosting.objects.filter(
            folio__booking=booking,
            transaction__status=FinancialTransaction.Status.POSTED,
            transaction__source_key__startswith=f"extension-charge:{booking.booking_reference}:",
        )
        .values_list("amount", flat=True)
    )
    charged = sum((_q(value) for value in rows), ZERO)
    if charged <= ZERO:
        return ZERO
    settled = ZERO
    settlements = FolioPosting.objects.filter(
        folio__booking=booking,
        transaction__status=FinancialTransaction.Status.POSTED,
        kind__in=[
            FolioPosting.Kind.PAYMENT,
            FolioPosting.Kind.DISCOUNT,
            FolioPosting.Kind.ADJUSTMENT,
            FolioPosting.Kind.TRANSFER,
        ],
        source_reference__startswith=f"extension-charge:{booking.booking_reference}:",
    ).values_list("amount", flat=True)
    settled = sum((_q(value) for value in settlements), ZERO)
    outstanding = (charged - settled).quantize(CENT)
    return outstanding if outstanding > ZERO else ZERO
