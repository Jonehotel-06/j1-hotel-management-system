"""Cumulative Stock-at-Hand history for the spreadsheet view.

Every number here is derived from the append-only ``StockMovement`` ledger —
never from a counter that could be reset, and never from the frontend:

    Opening Stock        sum of OPENING movements (the quantity originally recorded)
    General Total        Opening + every valid replenishment received since day one
    Last Replenished     the quantity of the most recent inbound movement
    Last Replenishment   when it happened, and who recorded it
    Last Issued Out      the quantity of the most recent outbound movement
    Last Issue Date      when it happened, and who issued it to which department
    Total Issued         cumulative outbound quantity since day one
    Balance              Opening + increases − decreases (must equal the locked
                         projection; a mismatch is reported, never hidden)
    Last Updated         the most recent movement of any kind

Design notes
------------
* Nothing is written or migrated. The ledger already holds every fact; this
  module only classifies movements into "increase" / "decrease" and aggregates
  them. That is why no data backfill or double-counted opening balance is
  possible.
* The whole page is one query. Each column is a correlated ``Subquery`` against
  the existing ``(item, location, occurred_at)`` index, so a page of balances
  costs ONE statement plus the count — the same guarantee the balances view
  already makes.
* A transfer is an increase at the receiving store and a decrease at the
  sending store, which is what an Excel stock book does. It is never netted
  across locations, so the General Total of a store can never be inflated or
  erased by an internal move.
"""
from __future__ import annotations

from decimal import Decimal

from django.db.models import (
    CharField, Count, DateTimeField, DecimalField, IntegerField, OuterRef, Q, Subquery,
    Sum, Value,
)
from django.db.models.functions import Coalesce

from ..models import StockMovement

ZERO = Decimal("0.0000")
QTY = Decimal("0.0001")

#: Movement types that ADD stock to a location.
INBOUND_TYPES = (
    StockMovement.Type.OPENING,
    StockMovement.Type.RECEIPT,
    StockMovement.Type.TRANSFER_IN,
    StockMovement.Type.POS_RETURN,
    StockMovement.Type.MAINTENANCE_RETURN,
)
#: Movement types that REMOVE stock from a location.
OUTBOUND_TYPES = (
    StockMovement.Type.ISSUE,
    StockMovement.Type.POS_CONSUMPTION,
    StockMovement.Type.MAINTENANCE_ISSUE,
    StockMovement.Type.TRANSFER_OUT,
    StockMovement.Type.WRITE_OFF,
)
#: An ADJUSTMENT can go either way, so it is classified by the sign of its delta.
ADJUSTMENT = StockMovement.Type.ADJUSTMENT

#: What counts as a "replenishment" for the General Total. OPENING is reported
#: in its own column and is added on top, never counted twice.
REPLENISHMENT_TYPES = (
    StockMovement.Type.RECEIPT,
    StockMovement.Type.TRANSFER_IN,
    StockMovement.Type.POS_RETURN,
    StockMovement.Type.MAINTENANCE_RETURN,
)

INBOUND_FILTER = Q(type__in=INBOUND_TYPES) | Q(type=ADJUSTMENT, quantity_delta__gt=ZERO)
#: Everything that ADDS stock EXCEPT the opening balance. The General Total is
#: ``opening + received``, so the opening must never appear on both sides.
RECEIVED_FILTER = INBOUND_FILTER & ~Q(type=StockMovement.Type.OPENING)
OUTBOUND_FILTER = Q(type__in=OUTBOUND_TYPES) | Q(type=ADJUSTMENT, quantity_delta__lt=ZERO)
REPLENISHMENT_FILTER = Q(type__in=REPLENISHMENT_TYPES) | Q(
    type=ADJUSTMENT, quantity_delta__gt=ZERO
)

_QTY_FIELD = DecimalField(max_digits=16, decimal_places=4)
_COUNT_FIELD = DecimalField(max_digits=14, decimal_places=0)


def _movements_for(balance_ref):
    """Movements of the outer balance row (correlated against ``StockBalance``)."""
    return StockMovement.objects.filter(
        item_id=OuterRef("item_id"), location_id=OuterRef("location_id")
    )


def _sum_annotation(predicate=None):
    queryset = _movements_for(None)
    if predicate is not None:
        queryset = queryset.filter(predicate)
    return Coalesce(
        Subquery(
            queryset.order_by()
            .values("item_id")
            .annotate(total=Sum("quantity_delta"))
            .values("total")[:1],
            output_field=_QTY_FIELD,
        ),
        Value(ZERO, output_field=_QTY_FIELD),
    )


def _latest_annotation(field: str, predicate=None, output_field=None):
    """The ``field`` of the newest movement matching ``predicate``.

    ``occurred_at`` is the movement's own append-only timestamp, so the
    "latest" value is always the newest ledger row — history is never
    overwritten by a later movement.
    """
    queryset = _movements_for(None)
    if predicate is not None:
        queryset = queryset.filter(predicate)
    return Subquery(
        queryset.order_by("-occurred_at", "-pk").values(field)[:1],
        output_field=output_field or DateTimeField(),
    )


def annotate_stock_history(queryset):
    """Attach every Stock-at-Hand history column to a ``StockBalance`` queryset.

    One statement: each annotation is a correlated subquery served by the
    ledger's ``(item, location, occurred_at)`` index.
    """
    return queryset.annotate(
        # -- opening -------------------------------------------------------
        history_opening=Coalesce(
            Subquery(
                _movements_for(None)
                .filter(type=StockMovement.Type.OPENING)
                .order_by()
                .values("item_id")
                .annotate(total=Sum("quantity_delta"))
                .values("total")[:1],
                output_field=_QTY_FIELD,
            ),
            Value(ZERO, output_field=_QTY_FIELD),
        ),
        history_opening_at=_latest_annotation("occurred_at", Q(type=StockMovement.Type.OPENING)),
        # -- cumulative totals --------------------------------------------
        history_received=_sum_annotation(RECEIVED_FILTER),
        history_issued_net=_sum_annotation(OUTBOUND_FILTER),
        history_total_issued=Coalesce(
            Subquery(
                _movements_for(None)
                .filter(OUTBOUND_FILTER)
                .order_by()
                .values("item_id")
                .annotate(total=Sum("quantity_delta"))
                .values("total")[:1],
                output_field=_QTY_FIELD,
            ),
            Value(ZERO, output_field=_QTY_FIELD),
        ),
        # -- most recent replenishment ------------------------------------
        history_last_replenished=_latest_annotation(
            "quantity_delta", REPLENISHMENT_FILTER, _QTY_FIELD
        ),
        history_last_replenishment_at=_latest_annotation("occurred_at", REPLENISHMENT_FILTER),
        history_last_replenishment_by=_latest_annotation(
            "actor__email", REPLENISHMENT_FILTER, CharField()
        ),
        history_last_replenishment_reference=_latest_annotation(
            "reference", REPLENISHMENT_FILTER, CharField()
        ),
        history_last_replenishment_source=_latest_annotation(
            "source_reference", REPLENISHMENT_FILTER, CharField()
        ),
        # -- most recent issue-out ---------------------------------------
        history_last_issued=_latest_annotation("quantity_delta", OUTBOUND_FILTER, _QTY_FIELD),
        history_last_issue_at=_latest_annotation("occurred_at", OUTBOUND_FILTER),
        history_last_issue_by=_latest_annotation("actor__email", OUTBOUND_FILTER, CharField()),
        history_last_issue_department=_latest_annotation(
            "department", OUTBOUND_FILTER, CharField()
        ),
        history_last_issue_recipient=_latest_annotation(
            "recipient", OUTBOUND_FILTER, CharField()
        ),
        history_last_issue_reference=_latest_annotation(
            "reference", OUTBOUND_FILTER, CharField()
        ),
        # -- coverage ------------------------------------------------------
        history_first_movement_at=Subquery(
            _movements_for(None).order_by("occurred_at", "pk").values("occurred_at")[:1],
            output_field=DateTimeField(),
        ),
        history_movement_count=Coalesce(
            Subquery(
                _movements_for(None)
                .order_by()
                .values("item_id")
                .annotate(total=Count("pk"))
                .values("total")[:1],
                output_field=IntegerField(),
            ),
            Value(0, output_field=IntegerField()),
        ),
    )


def _decimal(value) -> Decimal:
    if value in (None, ""):
        return ZERO
    return Decimal(str(value)).quantize(QTY)


def _department_label(value: str) -> str:
    labels = dict(StockMovement._meta.get_field("department").choices or ())
    return labels.get(value, value or "")


def stock_history_columns(balance) -> dict:
    """Read the annotated columns off one row and compute the derived figures.

    ``Balance`` is the locked projection (the value every other screen already
    uses). ``Opening + increases − decreases`` is computed beside it and
    compared; a mismatch is surfaced as ``ledger_matches_projection: false``
    with both numbers, never silently "corrected".
    """
    opening = _decimal(getattr(balance, "history_opening", None))
    received = _decimal(getattr(balance, "history_received", None))
    issued_signed = _decimal(getattr(balance, "history_issued_net", None))
    total_issued = _decimal(getattr(balance, "history_total_issued", None))
    if total_issued < ZERO:
        total_issued = -total_issued
    # ``history_issued_net`` is a signed sum (negative for outbound).
    derived_balance = (opening + received + issued_signed).quantize(QTY)
    projected = _decimal(balance.quantity_on_hand)
    general_total = (opening + received).quantize(QTY)
    last_replenished = _decimal(getattr(balance, "history_last_replenished", None))
    last_issued = _decimal(getattr(balance, "history_last_issued", None))
    if last_issued < ZERO:
        last_issued = -last_issued
    return {
        "opening_stock": str(opening),
        "opening_recorded_at": getattr(balance, "history_opening_at", None),
        "general_total": str(general_total),
        "received_total": str(received.quantize(QTY)),
        "last_replenished_quantity": str(last_replenished),
        "last_replenishment_at": getattr(balance, "history_last_replenishment_at", None),
        "last_replenishment_by": getattr(balance, "history_last_replenishment_by", None) or "",
        "last_replenishment_reference": (
            getattr(balance, "history_last_replenishment_reference", None) or ""
        ),
        "last_replenishment_source": (
            getattr(balance, "history_last_replenishment_source", None) or ""
        ),
        "last_issued_quantity": str(last_issued),
        "last_issue_at": getattr(balance, "history_last_issue_at", None),
        "last_issue_by": getattr(balance, "history_last_issue_by", None) or "",
        "last_issue_department": getattr(balance, "history_last_issue_department", None) or "",
        "last_issue_department_label": _department_label(
            getattr(balance, "history_last_issue_department", None) or ""
        ),
        "last_issue_recipient": getattr(balance, "history_last_issue_recipient", None) or "",
        "last_issue_reference": getattr(balance, "history_last_issue_reference", None) or "",
        "total_issued": str(total_issued),
        "balance": str(projected),
        "ledger_balance": str(derived_balance),
        "ledger_matches_projection": derived_balance == projected,
        "first_movement_at": getattr(balance, "history_first_movement_at", None),
        "movement_count": int(getattr(balance, "history_movement_count", None) or 0),
        "last_updated": balance.last_movement_at or getattr(balance, "history_first_movement_at", None),
    }


def stock_history_for_one(balance) -> dict:
    """Same columns for a single balance that was not annotated by a list view.

    Used by the adjust/replenish/detail responses so those payloads stay
    identical to the Stock at Hand row they came from.
    """
    annotated = annotate_stock_history(
        type(balance).objects.filter(pk=balance.pk)
    ).first()
    return stock_history_columns(annotated or balance)
