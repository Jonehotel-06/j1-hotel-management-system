"""Mini Mart returns, controlled refunds and receipt authority.

Mini Mart is a reception retail surface.  It reuses the hotel's inventory,
POS and immutable finance ledgers, but it is NOT the bar/restaurant return
workflow: a retail sale credits ``REVENUE.OTHER_OPERATING`` and its stock is
linked one-to-one to the sale line.  This module therefore implements the
retail-specific reversal while preserving every existing return/refund
control (append-only evidence, source-keyed stock, maker-checker threshold,
drawer-bound cash, provider confirmation for card/bank).
"""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.accounts.capabilities import has_capability
from apps.audit.services import log_action
from apps.core.utils import hotel_today, parse_whole_count
from apps.finance.models import (
    CashMovement, CashSession, FinancialLine, FinancialTransaction, Folio, FolioPosting,
)
from apps.finance.services import accounting
from apps.finance.services.approval_service import request_approval, requires_manager_approval
from apps.finance.services.ledger_service import create_posted_transaction
from apps.inventory.models import StockBalance, StockItem, StockLocation, StockMovement
from apps.inventory.services.inventory_service import record_stock_movement
from apps.pos.models import PosOrder, PosOrderEvent, PosTender

from .models import MiniMartReceipt, MiniMartReturn, MiniMartReturnLine, MiniMartSale, MiniMartSaleLine

CENT = Decimal("0.01")
ZERO = Decimal("0.00")


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def _require(actor, capability: str, message: str):
    """Fail-closed capability gate for the reception Mini Mart surface."""
    if not (actor and getattr(actor, "is_authenticated", False)
            and getattr(actor, "is_active", False)
            and has_capability(actor, capability)):
        raise PermissionDenied(message)


def captured_total(order) -> Decimal:
    total = order.tenders.filter(status=PosTender.Status.CAPTURED).aggregate(
        total=Sum("amount")
    )["total"]
    return _money(total)


def returned_quantity_map(sale) -> dict[int, int]:
    rows = (
        MiniMartReturnLine.objects.filter(return_record__sale=sale)
        .values("sale_line_id")
        .annotate(total=Sum("quantity_returned"))
    )
    return {row["sale_line_id"]: int(row["total"] or 0) for row in rows}


def returned_amount_total(order) -> Decimal:
    """Sum of posted return value for one order."""
    total = MiniMartReturn.objects.filter(order=order).aggregate(
        total=Sum("returned_amount")
    )["total"]
    return _money(total)


def line_net_unit_price(line) -> Decimal:
    quantity = max(int(line.quantity or 0), 1)
    return (_money(line.line_total) / quantity).quantize(CENT, rounding=ROUND_HALF_UP)


def line_net_amount_for(line, quantity: int, *, already_returned_amount: Decimal) -> Decimal:
    sold = max(int(line.quantity or 0), 1)
    quantity = int(quantity or 0)
    if quantity <= 0:
        raise ValidationError({"lines": "A returned quantity must be greater than zero."})
    if quantity >= sold:
        amount = _money(line.line_total)
    else:
        amount = (_money(line.line_total) * quantity / sold).quantize(CENT, rounding=ROUND_HALF_UP)
    remaining = max(_money(line.line_total) - _money(already_returned_amount), ZERO)
    return min(amount, remaining)


def _lock_sale(sale) -> MiniMartSale:
    if not isinstance(sale, MiniMartSale):
        sale = MiniMartSale.objects.get(pk=sale.pk)
    return (
        MiniMartSale.objects.select_for_update()
        .select_related("order", "order__folio", "order__charge_transaction", "guest", "booking")
        .get(pk=sale.pk)
    )


def _assert_sale_returnable(sale):
    order = sale.order
    if not (order.metadata or {}).get("minimart"):
        raise ValidationError("This order is not a Mini Mart sale.")
    if order.status == PosOrder.Status.CANCELLED or order.status == PosOrder.Status.VOIDED:
        raise ValidationError("A cancelled Mini Mart sale cannot be returned.")
    if order.status != PosOrder.Status.DELIVERED:
        raise ValidationError("Only a completed Mini Mart sale can be returned.")
    if order.charge_transaction_id is None:
        raise ValidationError("This Mini Mart sale has no posted charge, so there is nothing to correct.")
    if order.returned_amount >= order.total_amount and order.total_amount > ZERO:
        raise ValidationError("Every item on this Mini Mart sale has already been returned.")


def _recompute_settlement(order, *, paid: Decimal, refunded: Decimal) -> str:
    net_total = _money(order.net_total)
    if net_total <= ZERO:
        status = (
            PosOrder.SettlementStatus.REFUNDED if paid > ZERO
            else PosOrder.SettlementStatus.PAID
        )
    elif paid >= net_total:
        status = (
            PosOrder.SettlementStatus.PARTIALLY_REFUNDED
            if refunded > ZERO else PosOrder.SettlementStatus.PAID
        )
    elif paid > ZERO:
        status = PosOrder.SettlementStatus.PARTIALLY_PAID
    else:
        status = PosOrder.SettlementStatus.UNPAID
    if status != order.settlement_status:
        order.settlement_status = status
        order.save(update_fields=["settlement_status", "updated_at"])
    return status


@transaction.atomic
def sale_return_preview(sale) -> dict:
    """Authoritative preview under a real transaction.

    ``select_for_update`` is a no-op-ish error outside a transaction on
    production MySQL (Django refuses it in autocommit mode), so the read is
    wrapped even though it changes nothing.
    """
    sale = _lock_sale(sale) if getattr(sale, "pk", None) else sale
    order = sale.order
    already = returned_quantity_map(sale)
    already_amount: dict[int, Decimal] = {}
    for row in MiniMartReturnLine.objects.filter(return_record__sale=sale):
        already_amount[row.sale_line_id] = already_amount.get(row.sale_line_id, ZERO) + _money(row.line_net_amount)
    lines = []
    for sale_line in sale.lines.select_related("order_line", "product", "product__item", "movement", "movement__location").order_by("pk"):
        line = sale_line.order_line
        returned = int(already.get(sale_line.pk, 0))
        returnable = max(int(line.quantity) - returned, 0)
        lines.append({
            "sale_line_id": sale_line.pk,
            "order_line_id": line.pk,
            "item_name": line.item_name,
            "item_sku": line.item_sku,
            "quantity_sold": int(line.quantity),
            "quantity_returned": returned,
            "quantity_returnable": returnable,
            "unit_net_price": str(line_net_unit_price(line)),
            "line_net_total": str(_money(line.line_total)),
            "returnable_value": str(line_net_amount_for(
                line, returnable, already_returned_amount=already_amount.get(sale_line.pk, ZERO)
            )),
            "location": sale_line.movement.location.code if sale_line.movement_id else "",
        })
    returned_total = returned_amount_total(order)
    net_total = _money(order.total_amount) - returned_total
    paid = captured_total(order)
    return {
        "sale_reference": order.reference,
        "sale_id": sale.pk,
        "status": order.status,
        "mode": order.mode,
        "settlement_status": order.settlement_status,
        "guest_name": order.guest_name,
        "room_number": sale.room_number,
        "booking_reference": sale.booking.booking_reference if sale.booking_id else None,
        "currency": order.currency,
        "original_total": str(_money(order.total_amount)),
        "returned_amount": str(returned_total),
        "final_total": str(_money(net_total)),
        "amount_paid": str(paid),
        "outstanding_balance": str(max(_money(net_total) - paid, ZERO)),
        "refund_due": str(min(returned_total, max(paid - _money(net_total), ZERO))),
        "payment_basis": "ROOM_FOLIO" if order.folio_id else "DIRECT_TENDER",
        "returnable": order.status == PosOrder.Status.DELIVERED and order.charge_transaction_id is not None
                      and any(row["quantity_returnable"] > 0 for row in lines),
        "lines": lines,
        "returns": [
            return_payload(record)
            for record in sale.returns.select_related("order", "recorded_by", "refund_recorded_by").order_by("-created_at", "-pk")
        ],
    }


def _request_fingerprint(*, lines, reason, notes, refund_method, cash_session, received_by):
    try:
        normalized = sorted(
            (int(row.get("sale_line_id", row.get("line_id"))),
             parse_whole_count(row.get("quantity_returned", row.get("quantity"))))
            for row in lines
        )
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValidationError({"lines": "Each return line needs integer identifiers and quantities."}) from exc
    payload = {
        "lines": normalized,
        "reason": str(reason or ""),
        "notes": str(notes or ""),
        "refund_method": str(refund_method or "").strip().upper(),
        "cash_session": getattr(cash_session, "pk", None),
        "received_by": str(received_by or "").strip()[:120],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _post_return_credit(*, record, order, amount, actor):
    if amount <= ZERO:
        return None
    folio = None
    if order.folio_id:
        folio = Folio.objects.select_for_update().get(pk=order.folio_id)
    lines = [
        {
            "account_code": accounting.OTHER_OPERATING_REVENUE,
            "direction": FinancialLine.Direction.DEBIT,
            "amount": amount,
            "description": f"Mini Mart goods returned {record.reference}",
        },
        {
            "account_code": accounting.ACCOUNTS_RECEIVABLE,
            "direction": FinancialLine.Direction.CREDIT,
            "amount": amount,
            "folio": folio,
            "description": f"Credit for returned Mini Mart goods on {order.reference}",
        },
    ]
    postings = []
    if folio is not None:
        postings.append({
            "line_index": 1,
            "folio": folio,
            "kind": FolioPosting.Kind.ADJUSTMENT,
            "effect": FolioPosting.Effect.CREDIT,
            "amount": amount,
            "description": f"Mini Mart return on {order.reference}",
            "source_reference": record.reference,
        })
    source_key = f"minimart-return-credit:{record.reference}"
    financial_transaction, _created = create_posted_transaction(
        transaction_type=FinancialTransaction.Type.ADJUSTMENT,
        source_key=source_key,
        idempotency_key=source_key,
        actor=actor,
        source_reference=order.reference,
        external_reference=record.reference,
        narrative=f"Mini Mart goods returned against {order.reference}",
        metadata={
            "pos_order_id": order.pk,
            "minimart_sale_id": record.sale_id,
            "minimart_return_id": record.pk,
            "amount": str(amount),
        },
        currency=order.currency,
        business_date=hotel_today(),
        lines=lines,
        postings=postings,
    )
    record.credit_transaction = financial_transaction
    record.save(update_fields=["credit_transaction", "updated_at"])
    return financial_transaction


def _refund_asset_account(method: str) -> str:
    if method == MiniMartReturn.RefundMethod.CASH:
        return accounting.CASH_ON_HAND
    if method == MiniMartReturn.RefundMethod.CARD:
        return accounting.CARD_CLEARING
    return accounting.BANK_CLEARING


def _settle_refund(*, record, order, actor, method, cash_session=None, provider_reference=""):
    if record.refund_transaction_id or record.refund_status == MiniMartReturn.RefundStatus.COMPLETED:
        return record.refund_transaction
    amount = _money(record.refund_due)
    if amount <= ZERO:
        raise ValidationError("This return has no refundable balance to pay out.")
    session = None
    if method == MiniMartReturn.RefundMethod.CASH:
        if cash_session is None:
            raise ValidationError({"refund_method": "A cash refund requires the open cashier session that pays it out."})
        session = CashSession.objects.select_for_update().get(pk=cash_session.pk)
        if session.status != CashSession.Status.OPEN:
            raise ValidationError({"refund_method": "The cashier session for this refund is not open."})
        if session.cashier_id != actor.pk:
            raise ValidationError({"refund_method": "A Mini Mart cash refund must come from your own open drawer."})
        if session.expected_cash < amount:
            raise ValidationError({
                "refund_method": (
                    f"The drawer holds {session.expected_cash} but the refund is {amount}; "
                    "record the refund after a safe drop or through a manager-authorised payout."
                )
            })
    elif method not in MiniMartReturn.RefundMethod.values or method == MiniMartReturn.RefundMethod.NONE:
        raise ValidationError({"refund_method": "Choose how the guest is refunded."})

    source_key = f"minimart-return-refund:{record.reference}"
    financial_transaction, _created = create_posted_transaction(
        transaction_type=FinancialTransaction.Type.REFUND,
        source_key=source_key,
        idempotency_key=source_key,
        actor=actor,
        source_reference=order.reference,
        external_reference=provider_reference or record.reference,
        narrative=f"Mini Mart return refund {record.reference}",
        metadata={
            "pos_order_id": order.pk,
            "minimart_sale_id": record.sale_id,
            "minimart_return_id": record.pk,
            "method": method,
            "provider_reference": provider_reference,
        },
        currency=order.currency,
        business_date=hotel_today(),
        lines=[
            {
                "account_code": accounting.ACCOUNTS_RECEIVABLE,
                "direction": FinancialLine.Direction.DEBIT,
                "amount": amount,
                "description": f"Mini Mart refund due {record.reference}",
            },
            {
                "account_code": _refund_asset_account(method),
                "direction": FinancialLine.Direction.CREDIT,
                "amount": amount,
                "description": f"{method.title()} Mini Mart refund {record.reference}",
            },
        ],
    )
    if session is not None:
        CashMovement.objects.create(
            cash_session=session,
            transaction=financial_transaction,
            type=CashMovement.Type.REFUND,
            amount=amount,
            currency=order.currency,
            actor=actor,
            source_reference=record.reference,
            notes=f"Mini Mart return refund on {order.reference}",
        )
        session.expected_cash = (_money(session.expected_cash) - amount).quantize(CENT)
        session.save(update_fields=["expected_cash", "updated_at"])
    record.refund_transaction = financial_transaction
    record.refund_method = method
    record.refund_status = MiniMartReturn.RefundStatus.COMPLETED
    record.refund_reference = (provider_reference or financial_transaction.reference)[:120]
    record.refund_recorded_by = actor
    record.refund_recorded_at = timezone.now()
    record.refund_cash_session = session
    record.refund_failure_reason = ""
    record.save(update_fields=[
        "refund_transaction", "refund_method", "refund_status", "refund_reference",
        "refund_recorded_by", "refund_recorded_at", "refund_cash_session",
        "refund_failure_reason", "updated_at",
    ])
    PosOrderEvent.objects.create(
        order=order,
        type=PosOrderEvent.Type.RETURN_REFUND,
        actor=actor,
        details={
            "return_reference": record.reference,
            "amount": str(amount),
            "method": method,
            "financial_transaction": financial_transaction.reference,
            "minimart": True,
        },
    )
    return financial_transaction


def _route_refund(*, record, order, actor, refund_due, refund_method, cash_session):
    record.refund_method = refund_method or MiniMartReturn.RefundMethod.NONE
    approval_needed = requires_manager_approval(request_type="REFUND", amount=refund_due)
    if approval_needed:
        approval, _created = request_approval(
            request_type="REFUND",
            amount=refund_due,
            requester=actor,
            request_key=f"minimart-return-refund:{record.reference}",
            source_reference=order.reference,
            currency=order.currency,
            reason=(record.reason or "Mini Mart goods returned")[:255],
            metadata={
                "minimart_return": record.reference,
                "minimart_sale": order.reference,
            },
        )
        record.approval = approval
        record.refund_status = MiniMartReturn.RefundStatus.AWAITING_APPROVAL
        record.save(update_fields=["approval", "refund_status", "refund_method", "updated_at"])
        return ZERO
    if record.refund_method in {
        MiniMartReturn.RefundMethod.CARD, MiniMartReturn.RefundMethod.BANK_TRANSFER,
    }:
        record.refund_status = MiniMartReturn.RefundStatus.PROCESSING
        record.save(update_fields=["refund_status", "refund_method", "updated_at"])
        return ZERO
    if not has_capability(actor, "minimart.return.refund"):
        record.refund_status = MiniMartReturn.RefundStatus.PENDING
        record.save(update_fields=["refund_status", "refund_method", "updated_at"])
        return ZERO
    if record.refund_method == MiniMartReturn.RefundMethod.CASH:
        if cash_session is None:
            record.refund_status = MiniMartReturn.RefundStatus.PENDING
            record.save(update_fields=["refund_status", "refund_method", "updated_at"])
            return ZERO
        _settle_refund(
            record=record, order=order, actor=actor,
            method=record.refund_method, cash_session=cash_session,
        )
        return refund_due
    record.refund_status = MiniMartReturn.RefundStatus.PENDING
    record.save(update_fields=["refund_status", "refund_method", "updated_at"])
    return ZERO


@transaction.atomic
def record_minimart_return(
    *, sale, lines, actor, reason="", notes="", idempotency_key=None,
    received_by="", refund_method=MiniMartReturn.RefundMethod.NONE, cash_session=None,
    request=None,
) -> tuple[MiniMartReturn, bool]:
    """Record returned retail goods, restock them and correct the bill.

    The caller supplies only line ids, quantities and a reason.  Prices come
    from the frozen POS order lines, stock locations from the original sale
    movements, and the refund ceiling from captured tenders minus the final
    charge.  A repeated idempotency key returns the original record.
    """
    _require(actor, "minimart.return.record", "This user cannot record Mini Mart returns.")
    reason = str(reason or "").strip()
    if len(reason) > 255:
        raise ValidationError({"reason": "Keep the reason under 255 characters."})
    notes = str(notes or "").strip()[:2000]
    received_by = str(received_by or "").strip()[:120]
    idempotency_key = str(idempotency_key or "").strip() or None
    refund_method = str(refund_method or MiniMartReturn.RefundMethod.NONE).upper()
    if refund_method not in MiniMartReturn.RefundMethod.values:
        raise ValidationError({"refund_method": "Choose a valid refund method."})

    lines = list(lines or ())
    fingerprint = _request_fingerprint(
        lines=lines, reason=reason, notes=notes, refund_method=refund_method,
        cash_session=cash_session, received_by=received_by,
    )

    sale = _lock_sale(sale)
    order = PosOrder.objects.select_for_update().select_related(
        "folio", "charge_transaction", "created_by"
    ).get(pk=sale.order_id)
    sale.order = order
    _assert_sale_returnable(sale)

    # A room-charge sale is a folio receivable, not a till tender.  Its return
    # must credit the folio and must never create a cash/card refund obligation.
    # Reject an explicit payout request instead of silently accepting a method
    # the API can never honour.
    if order.folio_id:
        if refund_method != MiniMartReturn.RefundMethod.NONE:
            raise ValidationError({
                "refund_method": (
                    "This sale was charged to a room folio. The return is settled "
                    "as a folio credit, not a cash/card refund."
                )
            })
        if cash_session is not None:
            raise ValidationError({
                "cash_session_reference": "A room-charge return credits the guest folio; it does not use a cash drawer."
            })
        refund_method = MiniMartReturn.RefundMethod.NONE

    if idempotency_key:
        existing = MiniMartReturn.objects.select_for_update().filter(
            idempotency_key=idempotency_key
        ).first()
        if existing is not None:
            if existing.sale_id != sale.pk:
                raise ValidationError({"idempotency_key": "This key was already used for another sale's return."})
            saved = (existing.metadata or {}).get("request_fingerprint")
            if saved and saved != fingerprint:
                raise ValidationError({"idempotency_key": "This key was already used for different return details."})
            return existing, False

    raw_lines = []
    for raw in lines:
        try:
            sale_line_id = int(raw.get("sale_line_id") if "sale_line_id" in raw else raw.get("line_id"))
            quantity = parse_whole_count(raw.get("quantity_returned", raw.get("quantity")))
        except (TypeError, ValueError) as exc:
            raise ValidationError({"lines": "Each returned line needs an integer sale_line_id and quantity."}) from exc
        if quantity <= 0:
            raise ValidationError({"lines": "A returned quantity must be greater than zero."})
        if sale_line_id in {row["sale_line_id"] for row in raw_lines}:
            raise ValidationError({"lines": "Each sale line may only appear once per return."})
        raw_lines.append({"sale_line_id": sale_line_id, "quantity": quantity})
    if not raw_lines:
        raise ValidationError({"lines": "Select at least one Mini Mart item to return."})

    sale_lines = {
        row.pk: row
        for row in sale.lines.select_related("order_line", "product", "movement", "movement__location")
        .filter(pk__in=[row["sale_line_id"] for row in raw_lines])
    }
    missing = sorted({row["sale_line_id"] for row in raw_lines} - set(sale_lines))
    if missing:
        raise ValidationError({"lines": f"These lines do not belong to {order.reference}: {missing}."})

    already_qty = returned_quantity_map(sale)
    already_amount: dict[int, Decimal] = {}
    for row in MiniMartReturnLine.objects.filter(return_record__sale=sale):
        already_amount[row.sale_line_id] = already_amount.get(row.sale_line_id, ZERO) + _money(row.line_net_amount)

    planned = []
    returned_total = ZERO
    for row in raw_lines:
        sale_line = sale_lines[row["sale_line_id"]]
        line = sale_line.order_line
        fixed = int(already_qty.get(sale_line.pk, 0))
        returnable = int(line.quantity) - fixed
        if row["quantity"] > returnable:
            raise ValidationError({
                "lines": (
                    f"{line.item_name}: {line.quantity} sold, {fixed} already returned, so at most "
                    f"{returnable} can come back."
                )
            })
        amount = line_net_amount_for(
            line, row["quantity"], already_returned_amount=already_amount.get(sale_line.pk, ZERO)
        )
        returned_total += amount
        planned.append({"sale_line": sale_line, "line": line, "quantity": row["quantity"], "amount": amount})

    paid = captured_total(order)
    final_total = _money(order.total_amount) - (returned_amount_total(order) + returned_total)
    record = MiniMartReturn.objects.create(
        idempotency_key=idempotency_key,
        sale=sale,
        order=order,
        reason=reason,
        notes=notes,
        received_by=received_by,
        original_total=_money(order.total_amount),
        returned_amount=returned_total,
        final_total=final_total,
        amount_paid=paid,
        # Folio-linked returns are settled by the credit note itself.  Their
        # refund obligation is zero from creation, so the append-only refund
        # fields never need an illegal post-create mutation.
        refund_due=(ZERO if order.folio_id else max(min(returned_total, paid - final_total), ZERO)),
        refund_method=refund_method or MiniMartReturn.RefundMethod.NONE,
        refund_status=MiniMartReturn.RefundStatus.NOT_DUE,
        recorded_by=actor,
        metadata={
            "request_fingerprint": fingerprint,
            "mode": order.mode,
            "settlement_status_before": order.settlement_status,
            "lines": [
                {
                    "sale_line_id": row["sale_line"].pk,
                    "order_line_id": row["line"].pk,
                    "item_name": row["line"].item_name,
                    "quantity_returned": row["quantity"],
                    "line_net_amount": str(row["amount"]),
                    "unit_net_price": str(line_net_unit_price(row["line"])),
                }
                for row in planned
            ],
        },
    )

    # Put the exact original item/location quantities back into the ledger.
    # The original sale issue is never edited; every return is a new inbound
    # source-keyed movement tied to its return line.
    movement_references = []
    for row in planned:
        sale_line = row["sale_line"]
        original = sale_line.movement
        item = StockItem.objects.select_for_update().get(pk=sale_line.product.item_id)
        location = StockLocation.objects.select_for_update().get(pk=original.location_id)
        StockBalance.objects.select_for_update().filter(item=item, location=location).first()
        movement, _created = record_stock_movement(
            item=item,
            location=location,
            movement_type=StockMovement.Type.POS_RETURN,
            quantity_delta=row["quantity"],
            source_key=f"minimart-return:{record.reference}:{sale_line.pk}",
            actor=actor,
            unit_cost=item.standard_cost,
            source_reference=order.reference,
            notes=(reason or f"Mini Mart goods returned for {order.reference}")[:500],
            department="FRONT_DESK",
            recipient=order.guest_name,
            metadata={
                "minimart": True,
                "minimart_sale_id": sale.pk,
                "minimart_return_id": record.pk,
                "minimart_return_line_id": sale_line.pk,
                "original_issue_movement": original.reference,
            },
        )
        MiniMartReturnLine.objects.create(
            return_record=record,
            sale_line=sale_line,
            order_line=row["line"],
            quantity_returned=row["quantity"],
            item_name=row["line"].item_name,
            item_sku=row["line"].item_sku,
            unit_net_price=line_net_unit_price(row["line"]),
            line_net_amount=row["amount"],
            restock_quantity=row["quantity"],
            restock_movement=movement,
        )
        movement_references.append(movement.reference)

    metadata = dict(record.metadata or {})
    metadata["stock_movements"] = movement_references
    credit = _post_return_credit(record=record, order=order, amount=returned_total, actor=actor)
    if credit is not None:
        metadata["credit_transaction"] = credit.reference

    order.returned_amount = returned_amount_total(order).quantize(CENT)
    order.save(update_fields=["returned_amount", "updated_at"])

    refund_due = _money(record.refund_due)
    if refund_due <= ZERO or order.folio_id:
        # Values were already fixed at creation (folio returns always have no
        # refund due); this branch only advances direct-sale zero-balance state.
        if record.refund_status != MiniMartReturn.RefundStatus.NOT_DUE or record.refund_method != MiniMartReturn.RefundMethod.NONE:
            record.refund_status = MiniMartReturn.RefundStatus.NOT_DUE
            record.refund_method = MiniMartReturn.RefundMethod.NONE
            record.save(update_fields=["refund_status", "refund_method", "updated_at"])
        refunded = ZERO
    else:
        refunded = _route_refund(
            record=record, order=order, actor=actor, refund_due=refund_due,
            refund_method=refund_method, cash_session=cash_session,
        )
    record.metadata = metadata
    record.save(update_fields=["metadata", "updated_at"])

    _recompute_settlement(order, paid=paid, refunded=refunded if refund_due > ZERO else ZERO)
    PosOrderEvent.objects.create(
        order=order,
        type=PosOrderEvent.Type.RETURN_RECORDED,
        actor=actor,
        details={
            "return_reference": record.reference,
            "returned_amount": str(returned_total),
            "final_total": str(final_total),
            "refund_due": str(record.refund_due),
            "refund_status": record.refund_status,
            "restocked_movements": movement_references,
            "minimart": True,
        },
    )
    log_action(
        actor=actor,
        action="MINIMART_RETURN_RECORDED",
        instance=record,
        metadata={
            "sale_reference": order.reference,
            "returned_amount": str(returned_total),
            "final_total": str(final_total),
            "refund_due": str(record.refund_due),
            "refund_status": record.refund_status,
        },
        request=request,
        summary=f"Recorded Mini Mart return {record.reference} against {order.reference}",
    )
    return record, True


@transaction.atomic
def confirm_minimart_return_refund(
    *, record, actor, refund_method="", provider_reference="", succeeded=True,
    failure_reason="", cash_session=None, request=None,
) -> MiniMartReturn:
    """Pay out (or fail) a Mini Mart refund, idempotently and with evidence."""
    from apps.finance.models import ApprovalRequest

    _require(actor, "minimart.return.refund", "This user cannot process Mini Mart return refunds.")
    record = MiniMartReturn.objects.select_for_update().select_related("order", "sale").get(pk=record.pk)
    if record.refund_status == MiniMartReturn.RefundStatus.COMPLETED:
        return record
    order = PosOrder.objects.select_for_update().select_related("folio").get(pk=record.order_id)
    if _money(record.refund_due) <= ZERO:
        raise ValidationError("This return has no refundable balance.")
    if record.approval_id:
        approval = ApprovalRequest.objects.filter(pk=record.approval_id).first()
        if approval is None or approval.status != ApprovalRequest.Status.APPROVED:
            raise ValidationError(
                "This refund still needs a manager's approval before any money is paid out."
            )
    method = str(refund_method or record.refund_method or "").upper()
    if not succeeded:
        record.refund_status = MiniMartReturn.RefundStatus.FAILED
        record.refund_failure_reason = str(failure_reason or "The refund could not be completed.")[:500]
        if method in MiniMartReturn.RefundMethod.values:
            record.refund_method = method
        record.save(update_fields=[
            "refund_status", "refund_failure_reason", "refund_method", "updated_at",
        ])
        log_action(
            actor=actor, action="MINIMART_RETURN_REFUND_FAILED", instance=record,
            metadata={
                "sale_reference": order.reference,
                "reason": record.refund_failure_reason,
                "refund_due": str(record.refund_due),
            },
            request=request,
            summary=f"Mini Mart refund for {record.reference} recorded as failed",
        )
        return record
    if method not in {
        MiniMartReturn.RefundMethod.CASH,
        MiniMartReturn.RefundMethod.CARD,
        MiniMartReturn.RefundMethod.BANK_TRANSFER,
    }:
        raise ValidationError({"refund_method": "Choose cash, card, or bank transfer to pay this refund."})
    if method != MiniMartReturn.RefundMethod.CASH and not str(provider_reference or "").strip():
        raise ValidationError({
            "provider_reference": (
                "A card or bank refund needs the provider/bank confirmation reference. Do not mark it "
                "successful before the provider confirms it."
            )
        })
    _settle_refund(
        record=record, order=order, actor=actor, method=method,
        cash_session=cash_session, provider_reference=str(provider_reference or "").strip(),
    )
    paid = captured_total(order)
    _recompute_settlement(order, paid=paid, refunded=_money(record.refund_due))
    log_action(
        actor=actor, action="MINIMART_RETURN_REFUND_RECORDED", instance=record,
        metadata={
            "sale_reference": order.reference,
            "refund_due": str(record.refund_due),
            "refund_method": record.refund_method,
            "refund_reference": record.refund_reference,
        },
        request=request,
        summary=f"Refunded {record.refund_due} for Mini Mart return {record.reference}",
    )
    return record


def return_payload(record) -> dict:
    order = record.order
    final_total = _money(record.final_total)
    amount_paid = _money(record.amount_paid)
    return {
        "id": record.pk,
        "reference": record.reference,
        "sale_reference": order.reference,
        "order": order.pk,
        "reason": record.reason,
        "notes": record.notes,
        "received_by": record.received_by,
        "original_total": str(_money(record.original_total)),
        "returned_amount": str(_money(record.returned_amount)),
        "final_total": str(final_total),
        "amount_paid": str(amount_paid),
        "outstanding_balance": str(max(final_total - amount_paid, ZERO)),
        "refund_due": str(_money(record.refund_due)),
        "refund_method": record.refund_method,
        "refund_status": record.refund_status,
        "refund_reference": record.refund_reference,
        "refund_failure_reason": record.refund_failure_reason,
        "refund_recorded_at": record.refund_recorded_at,
        "recorded_by": getattr(record.recorded_by, "full_name", "") or "",
        "created_at": record.created_at,
        "lines": [
            {
                "sale_line_id": line.sale_line_id,
                "order_line_id": line.order_line_id,
                "item_name": line.item_name,
                "item_sku": line.item_sku,
                "quantity_returned": line.quantity_returned,
                "unit_net_price": str(_money(line.unit_net_price)),
                "line_net_amount": str(_money(line.line_net_amount)),
                "restock_quantity": str(line.restock_quantity),
                "restock_movement": line.restock_movement.reference if line.restock_movement_id else "",
            }
            for line in record.lines.select_related("restock_movement").order_by("pk")
        ],
    }


# ---------------------------------------------------------------------------
# Receipt authority
# ---------------------------------------------------------------------------
def _receipt_state(order):
    """``(basis, printable, blocked_reason)`` from authoritative sale evidence."""
    if order.status in (PosOrder.Status.CANCELLED, PosOrder.Status.VOIDED):
        return None, False, "This sale was cancelled; there is nothing to receipt."
    if order.status != PosOrder.Status.DELIVERED:
        return None, False, "A receipt is available only after the Mini Mart sale is completed."
    if not order.charge_transaction_id:
        return None, False, "The Mini Mart charge has not been posted yet, so no receipt can be issued."
    if order.settlement_status == PosOrder.SettlementStatus.REFUNDED:
        return None, False, "This sale has been refunded, so the previous receipt no longer states the balance."
    if order.folio_id:
        return "ROOM_FOLIO", True, ""
    net = _money(order.net_total)
    captured = captured_total(order)
    if captured <= ZERO:
        return "DIRECT_TENDER", False, (
            "No payment has been captured for this sale yet; record the payment before printing a paid receipt."
        )
    if captured + Decimal("0.0001") < net:
        return "DIRECT_TENDER", False, (
            f"{net - captured} is still outstanding on this sale; a paid receipt is available only once "
            "the full amount is captured."
        )
    if order.settlement_status not in (
        PosOrder.SettlementStatus.PAID,
        PosOrder.SettlementStatus.PARTIALLY_REFUNDED,
        PosOrder.SettlementStatus.PARTIALLY_PAID,
    ):
        return "DIRECT_TENDER", False, "The payment state for this sale does not support a paid receipt."
    return "DIRECT_TENDER", True, ""


@transaction.atomic
def receipt_payload(sale, *, width="80") -> dict:
    """Build the thermal-receipt payload from server-side sale evidence.

    Wrapped because the authoritative sale row is locked while the payload is
    assembled; production MySQL rejects ``select_for_update`` in autocommit.
    """
    from apps.hotel.models import HotelSettings

    width = str(width or "80")
    if width not in {"58", "80"}:
        raise ValidationError({"width": "Choose a 58 mm or 80 mm receipt."})
    sale = _lock_sale(sale)
    order = sale.order
    basis, printable, blocked = _receipt_state(order)
    hotel = HotelSettings.get_settings()
    captured = captured_total(order)
    net = _money(order.net_total)
    tenders = list(order.tenders.filter(status=PosTender.Status.CAPTURED).order_by("pk"))
    first = tenders[0] if tenders else None
    if basis == "ROOM_FOLIO":
        payment_method = "Guest folio"
        payment_reference = order.folio.reference if order.folio_id else ""
        paid = net
        balance_due = ZERO
        settlement_basis = f"Room {sale.room_number or '—'} · charged to the folio"
        note = (
            f"Posted to folio {payment_reference or '—'} and settled with the room. "
            "This is not a till receipt."
        )
    else:
        payment_method = first.method if first else ""
        payment_reference = (first.external_reference or first.reference) if first else ""
        paid = captured
        balance_due = max(net - captured, ZERO)
        settlement_basis = "Paid at the till" if printable else ""
        note = ""
    return {
        "hotel": {
            "name": getattr(hotel, "hotel_name", "") or "J-ONE HOTEL & LODGE",
            "address": getattr(hotel, "address", "") or "",
            "phone": getattr(hotel, "phone", "") or "",
        },
        "reference": order.reference,
        "issued_at": timezone.localtime(sale.created_at).strftime("%Y-%m-%d %H:%M") if sale.created_at else "",
        "cashier": order.created_by.full_name if order.created_by_id else "",
        "staff_name": order.created_by.full_name if order.created_by_id else "",
        "staff_label": "Cashier",
        "mode": "MINI MART",
        "items": [
            {
                "name": line.order_line.item_name,
                "quantity": line.order_line.quantity,
                "unit_price": str(_money(line.order_line.unit_price)),
                "line_total": str(_money(line.order_line.line_total)),
            }
            for line in sale.lines.select_related("order_line").order_by("pk")
        ],
        "subtotal": str(_money(order.subtotal)),
        "discount": str(_money(getattr(order, "discount_amount", 0))),
        "tax": str(_money(getattr(order, "tax_amount", 0))),
        "total": str(net),
        "returned_amount": str(_money(order.returned_amount)),
        "paid": str(_money(paid)),
        "change": "0.00",
        "balance_due": str(_money(balance_due)),
        "payment_method": payment_method,
        "payment_reference": payment_reference,
        "settlement_basis": settlement_basis,
        "note": note,
        "payment_basis": basis,
        "receipt_printable": printable,
        "receipt_blocked_reason": blocked,
        "currency": order.currency,
        "width": str(width),
    }


@transaction.atomic
def issue_minimart_receipt(*, sale, actor, width="80") -> MiniMartReceipt:
    """Persist the authoritative receipt snapshot that was handed over."""
    _require(actor, "minimart.receipt.print", "This user cannot print Mini Mart receipts.")
    width = str(width or "80")
    if width not in {"58", "80"}:
        raise ValidationError({"width": "Choose a 58 mm or 80 mm receipt."})
    sale = _lock_sale(sale)
    payload = receipt_payload(sale, width=width)
    if not payload["receipt_printable"]:
        raise ValidationError(payload["receipt_blocked_reason"])
    return MiniMartReceipt.objects.create(
        sale=sale,
        order=sale.order,
        issued_by=actor,
        width=width,
        payment_basis=payload["payment_basis"] or "",
        total=_money(payload["total"]),
        payload=payload,
    )
