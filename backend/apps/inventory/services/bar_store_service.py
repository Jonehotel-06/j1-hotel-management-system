"""Bar Store daily stock account (bin card) workflow.

This module is the engine behind the Bar Store bin-card page. It follows the
hotel's paper stock card exactly:

    Opening Stocks + New Stocks = Total Stocks
    Total Stocks − Quantity Sold − Complementary − Damage = Closing Stock

with the closing balance becoming the next session's opening balance.

EVERY quantity-affecting event posts through the authoritative, append-only
``StockMovement`` ledger (``record_stock_movement``) exactly once — the rows
created here are the human-readable evidence beside those movements. The
bin-card figures are derived FROM the ledger inside each session's accounting
window, so there is still one source of truth and no second stock system.

Accounting window
-----------------
A session accounts for every stock movement at the Bar Store from
``window_start`` (the previous session's close, or this session's open for the
hotel's first account) up to its own ``closed_at``. Movements that happen
between one close and the next open — a late POS synchronisation, a night
transfer — land on the next page instead of silently vanishing between pages,
and the opening balance still equals the previous closing balance exactly.

Manual lifecycle
----------------
A session is opened by hand (``open_session``) and closed by hand
(``close_session``). Nothing auto-closes at midnight, at shift end or when the
application restarts, so a shift may span several days while each daily stock
account is still opened and closed deliberately.

Permissions
-----------
All entry points enforce server-side capabilities (``bar_store.view`` /
``bar_store.operate`` / ``bar_store.adjust.approve``). Complimentary items,
damages and corrections additionally record an authorised approver who holds
``bar_store.adjust.approve``, and closed sessions are immutable to ordinary
staff: corrections are posted to the open account as auditable ledger
adjustments, never by rewriting frozen history.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import IntegrityError, transaction
from django.db.models import Count, DateTimeField, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.audit.services import log_action
from apps.core.utils import hotel_today

from ..models import (
    BarStoreClosingLine, BarStoreComplementary, BarStoreDamage, BarStoreOpeningLine,
    BarStoreReconciliation, BarStoreSession, StockBalance, StockItem, StockLocation,
    StockMovement,
)
from .inventory_service import (
    adjust_stock_balance, record_stock_movement, require_whole_count, unit_label,
)
from .stock_routing import service_area_store

ZERO = Decimal("0.0000")
QTY = Decimal("0.0001")
MONEY = Decimal("0.01")

BAR_VIEW_CAPABILITY = "bar_store.view"
BAR_OPERATE_CAPABILITY = "bar_store.operate"
BAR_APPROVE_CAPABILITY = "bar_store.adjust.approve"

VIEW_REFUSAL = "You do not have permission to view the Bar Store stock account."
OPERATE_REFUSAL = (
    "You do not have permission to operate the Bar Store stock account. "
    "Opening, closing and stock recording require the Bar Store operator permission."
)
APPROVE_REFUSAL = (
    "This record needs an authorising approver with the Bar Store adjustment-approval "
    "permission (General Manager, Manager or Administrator)."
)

#: Movement types that count as "New Stocks" on the bin card: goods that
#: physically arrived in the Bar Store (issued from the Main Store or bought
#: directly into it).
NEW_STOCK_TYPES = (StockMovement.Type.TRANSFER_IN, StockMovement.Type.RECEIPT)
#: Sales leave through POS consumption only. Reversals of a consumption
#: hand-off are ledger ``ADJUSTMENT`` rows carrying this source-key prefix.
POS_REVERSAL_KEY_PREFIX = "pos-consumption-reversal:"


def _require_capability(actor, capability: str, refusal: str) -> None:
    from rest_framework.exceptions import PermissionDenied

    if actor is None or not getattr(actor, "is_authenticated", False):
        raise PermissionDenied(refusal)
    from apps.accounts.capabilities import has_capability

    if not has_capability(actor, capability):
        raise PermissionDenied(refusal)


def assert_can_view_bar_store(actor) -> None:
    _require_capability(actor, BAR_VIEW_CAPABILITY, VIEW_REFUSAL)


def assert_can_operate_bar_store(actor) -> None:
    _require_capability(actor, BAR_OPERATE_CAPABILITY, OPERATE_REFUSAL)


def assert_can_approve_bar_store(actor) -> bool:
    """True when the actor may authorise adjustments; never raises."""
    from apps.accounts.capabilities import has_capability

    return bool(actor is not None and getattr(actor, "is_authenticated", False)
                and has_capability(actor, BAR_APPROVE_CAPABILITY))


def _approver_or_refuse(actor, approved_by):
    """Resolve the authorising approver for a sensitive stock record.

    A staff member who records complimentary stock, damage or a correction
    must name the staff member who authorised it. The approver must hold
    ``bar_store.adjust.approve``; an actor who holds it themselves may be
    their own approver (management recording their own decision).
    """
    from rest_framework.exceptions import PermissionDenied, ValidationError

    if approved_by is not None and not getattr(approved_by, "is_active", False):
        raise ValidationError({"approved_by_id": "That staff account is inactive."})
    if approved_by is not None:
        if approved_by.pk == getattr(actor, "pk", None):
            if assert_can_approve_bar_store(actor):
                return approved_by
            raise ValidationError({
                "approved_by_id": (
                    "You cannot approve your own record. Name the manager or "
                    "administrator who authorised it."
                )
            })
        if assert_can_approve_bar_store(approved_by):
            return approved_by
        raise PermissionDenied(APPROVE_REFUSAL)
    if assert_can_approve_bar_store(actor):
        return actor
    raise ValidationError({
        "approved_by_id": (
            "Record who authorised this (a manager or administrator with the "
            "Bar Store adjustment-approval permission)."
        )
    })


def _quantity(value, *, field="quantity", positive=False):
    from rest_framework.exceptions import ValidationError

    try:
        quantity = Decimal(str(value)).quantize(QTY, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValidationError({field: "Enter a valid quantity (up to four decimal places)."}) from exc
    if positive and quantity <= ZERO:
        raise ValidationError({field: "The quantity must be greater than zero."})
    if not positive and quantity < ZERO:
        raise ValidationError({field: "The quantity cannot be negative."})
    return quantity


def _money(value, *, field="amount"):
    from rest_framework.exceptions import ValidationError

    try:
        return Decimal(str(value)).quantize(MONEY, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValidationError({field: "Enter a valid money amount."}) from exc


def _reason(value, *, field="reason", minimum=5):
    from rest_framework.exceptions import ValidationError

    text = str(value or "").strip()
    if len(text) < minimum:
        raise ValidationError({field: f"Give a reason (at least {minimum} characters)."})
    return text


# ---------------------------------------------------------------------------
# Location resolution — never creates, renames or reclassifies a location.
# ---------------------------------------------------------------------------

def bar_store_location() -> StockLocation:
    """The Bar Store inventory location, or an actionable refusal.

    Resolution order (read-only): an explicitly classified ``BAR`` location,
    then the service-area resolver (settings override / legacy name aliases
    such as "Bar Store", "Drinks Store"). A hotel without one is told exactly
    what to do — nothing is invented.
    """
    from rest_framework.exceptions import ValidationError

    explicit = (
        StockLocation.objects.filter(
            operational_role=StockLocation.OperationalRole.BAR, is_active=True
        ).order_by("pk").first()
    )
    if explicit is not None:
        return explicit
    via_area = service_area_store("BAR")
    if via_area is not None:
        return via_area
    raise ValidationError({
        "location": (
            "No active Bar Store stock location is configured. Create a stock "
            "location (for example 'Bar Store') and classify its operational "
            "role as Bar Store in the Inventory catalog."
        )
    })


# ---------------------------------------------------------------------------
# Session lifecycle
# ---------------------------------------------------------------------------

def _session_reference() -> str:
    from ..models import _bar_reference

    return _bar_reference("BSS")


@transaction.atomic
def open_session(*, actor, session_date=None, notes="", request=None) -> tuple[BarStoreSession, bool]:
    """Open the Bar Store stock account for one stock day.

    * refuses when a session is already open (no overlapping accounts);
    * refuses a second session for the same stock day;
    * inherits the previous session's FINAL closing balance (never the
      previous opening, never a zero reset);
    * for the hotel's first session, freezes the verified starting stock
      actually held at the Bar Store;
    * is concurrency-safe: the location row is locked and a database unique
      constraint backstops two simultaneous "open" clicks.
    """
    from rest_framework.exceptions import ValidationError

    assert_can_operate_bar_store(actor)
    location = bar_store_location()
    # Serialise open/close decisions for this store at the row level.
    StockLocation.objects.select_for_update().get(pk=location.pk)
    now = timezone.now()
    day = session_date or hotel_today()
    from apps.hotel.models import HotelSettings
    from datetime import timedelta

    commencement_date = HotelSettings.get_settings().opening_stock_commencement_date
    if commencement_date is not None and day < commencement_date:
        raise ValidationError({
            "session_date": (
                f"Opening stock accounting commences on {commencement_date:%d %B %Y}. "
                f"Select {commencement_date.isoformat()} or a later date."
            )
        })
    existing_open = (
        BarStoreSession.objects.select_for_update()
        .filter(location=location, status=BarStoreSession.Status.OPEN)
        .first()
    )
    if existing_open is not None:
        raise ValidationError({
            "session": (
                f"The Bar Store stock account for {existing_open.session_date:%d %B %Y} "
                f"({existing_open.reference}) is still OPEN, opened by "
                f"{_display_name(existing_open.opened_by)} at {existing_open.opened_at:%H:%M}. "
                "Close that account before opening a new one."
            )
        })
    if BarStoreSession.objects.filter(location=location, session_date=day).exists():
        latest_day = (
            BarStoreSession.objects.filter(location=location)
            .order_by("-session_date", "-pk")
            .values_list("session_date", flat=True)
            .first()
        )
        next_day = (max(latest_day, day) + timedelta(days=1)) if latest_day else (day + timedelta(days=1))
        raise ValidationError({
            "session_date": (
                f"A stock account already exists for {day:%d %B %Y}. Closed accounts "
                f"stay on record permanently and cannot be re-opened. Choose {next_day:%d %B %Y} "
                "or another unrecorded stock day."
            )
        })
    previous = (
        BarStoreSession.objects.filter(location=location)
        .exclude(status=BarStoreSession.Status.OPEN)
        .order_by("-session_date", "-pk")
        .first()
    )
    window_start = previous.closed_at if (previous and previous.closed_at) else now
    try:
        session = BarStoreSession.objects.create(
            reference=_session_reference(), location=location, session_date=day,
            status=BarStoreSession.Status.OPEN, window_start=window_start,
            opened_at=now, opened_by=actor, notes=str(notes or "")[:500],
            open_guard=location.pk,
        )
    except IntegrityError as exc:
        raise ValidationError({
            "session": "Another staff member just opened the Bar Store stock account. Refresh the page."
        }) from exc

    # Freeze the opening balances exactly as an inherited hand-over.
    if previous is not None:
        prior_lines = {
            row.item_id: row for row in previous.closing_lines.select_related("item")
        }
        for row in prior_lines.values():
            BarStoreOpeningLine.objects.create(
                session=session, item=row.item,
                item_name=row.item_name, item_sku=row.item_sku, base_unit=row.base_unit,
                opening_quantity=row.closing_quantity,
                source="PREVIOUS_CLOSING", source_reference=previous.reference,
                created_at=now,
            )
    else:
        balances = (
            StockBalance.objects.filter(location=location, quantity_on_hand__gt=ZERO)
            .select_related("item")
            .order_by("item__name", "pk")
        )
        for balance in balances:
            BarStoreOpeningLine.objects.create(
                session=session, item=balance.item,
                item_name=balance.item.name, item_sku=balance.item.sku,
                base_unit=balance.item.base_unit,
                opening_quantity=Decimal(balance.quantity_on_hand).quantize(QTY),
                source="OPENING_STOCK", source_reference="Verified starting stock",
                created_at=now,
            )
    log_action(
        actor=actor, action="bar_store.session.opened", instance=session, request=request,
        summary=f"Opened Bar Store stock account {session.reference} for {day:%d %B %Y}",
        changes={"session_date": str(day), "location": location.code},
    )
    return session, True


@transaction.atomic
def close_session(
    *, session, actor, physical_counts=None, closing_notes="", approved_by=None, request=None,
) -> BarStoreSession:
    """Finalise the stock account — only ever by an explicit manual action.

    1. recomputes the bin card from the ledger;
    2. when physical counts were entered, records each difference as an
       authorised reconciliation (never silently forcing the balance);
    3. freezes the closing lines (the next session's opening balance and the
       permanent history);
    4. stamps who closed the account and when.

    The account is NOT closed by the date changing, by a shift ending or by
    the application restarting — only by this call.
    """
    from rest_framework.exceptions import PermissionDenied, ValidationError

    assert_can_operate_bar_store(actor)
    session = BarStoreSession.objects.select_for_update().select_related("location").get(pk=session.pk)
    if session.status == BarStoreSession.Status.CLOSED:
        raise ValidationError({
            "session": (
                f"This stock account was already closed on "
                f"{session.closed_at:%d %B %Y at %H:%M} by {_display_name(session.closed_by)}."
            )
        })
    now = timezone.now()
    rows = session_rows(session=session)
    counts = {}
    for raw in (physical_counts or ()):
        try:
            item_id = int(raw.get("item_id"))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValidationError({"physical_counts": "Each physical count needs a valid item."}) from exc
        counts[item_id] = raw

    reconciliations = []
    created_reconciliations = []
    count_results = {}
    needs_approval = False
    for row in rows:
        entry = counts.get(row["item_id"])
        if entry is None:
            continue
        physical = _quantity(entry.get("physical_quantity"), field="physical_quantity")
        expected = row["closing"]
        difference = (physical - expected).quantize(QTY)
        count_results[row["item_id"]] = {"physical": physical, "discrepancy": difference}
        if difference == ZERO:
            continue
        needs_approval = True
        reconciliations.append((row, physical, expected, difference, entry))

    approver = None
    if needs_approval:
        approver = _approver_or_refuse(actor, approved_by)
    elif approved_by is not None:
        approver = _approver_or_refuse(actor, approved_by)

    for row, physical, expected, difference, entry in reconciliations:
        reason = _reason(entry.get("reason"), field="physical_counts")
        category = str(entry.get("category") or BarStoreReconciliation.Category.SHRINKAGE).upper()
        if category not in BarStoreReconciliation.Category.values:
            raise ValidationError({"physical_counts": "Choose a valid reconciliation category."})
        item = StockItem.objects.get(pk=row["item_id"])
        balance = StockBalance.objects.select_for_update().filter(item=item, location=session.location).first()
        if balance is None:
            raise ValidationError({
                "physical_counts": (
                    f"No stock balance record exists yet for {row['item_name']} at {session.location.name}. "
                    "Record opening or received stock before reconciling a physical count."
                )
            })
        # The controlled adjustment path: an immutable ADJUSTMENT movement
        # plus StockBalanceAdjustment evidence — history is never rewritten.
        adjustment, _created = adjust_stock_balance(
            balance=balance,
            new_quantity=physical,
            reason=f"Bar Store reconciliation {session.reference}: {reason}",
            actor=actor,
            notes=f"[{session.reference}] physical count reconciliation ({category})",
        )
        created_reconciliations.append(BarStoreReconciliation.objects.create(
            reference=_reconciliation_reference(), session=session, item=item,
            item_name=row["item_name"], item_sku=row["item_sku"], base_unit=row["base_unit"],
            expected_quantity=expected, physical_quantity=physical,
            difference=difference, category=category, reason=reason,
            occurred_at=now, approved_by=approver,
            approver_name=_display_name(approver) or "",
            actor=actor, movement=adjustment.movement,
        ))

    # Freeze the closing lines AFTER reconciliation adjustments posted, so the
    # frozen closing quantity equals the physical, ledger-consistent balance.
    frozen_rows = session_rows(session=session, count_results=count_results)
    for row in frozen_rows:
        BarStoreClosingLine.objects.create(
            session=session, item_id=row["item_id"],
            item_name=row["item_name"], item_sku=row["item_sku"], base_unit=row["base_unit"],
            unit_price=row["unit_price"], opening_quantity=row["opening"],
            new_stock=row["new_stock"], quantity_sold=row["quantity_sold"],
            sales_amount=row["sales_amount"], complementary=row["complementary"],
            damage=row["damage"], adjustments_net=row["adjustments_net"],
            closing_quantity=row["closing"], physical_count=row.get("physical_count"),
            discrepancy=row.get("discrepancy"), created_at=now,
        )

    session.status = BarStoreSession.Status.CLOSED
    session.closed_at = now
    session.closed_by = actor
    session.closing_notes = str(closing_notes or "")[:500]
    session.open_guard = None
    closing_summary = session_summary(session=session, rows=frozen_rows)
    session.closing_evidence = _json_safe({
        "summary": closing_summary,
        "financial_summary": closing_summary["financial_summary"],
        "reconciliations": [r.reference for r in created_reconciliations],
        "approved_by": _display_name(approver) or "",
        "closed_by": _display_name(actor) or "",
    })
    session.save(update_fields=[
        "status", "closed_at", "closed_by", "closing_notes", "open_guard",
        "closing_evidence", "updated_at",
    ])
    log_action(
        actor=actor, action="bar_store.session.closed", instance=session, request=request,
        summary=(
            f"Closed Bar Store stock account {session.reference} for "
            f"{session.session_date:%d %B %Y}"
        ),
        changes={
            "reconciliation_count": len(reconciliations),
            "approved_by": _display_name(approver) or "",
        },
    )
    return session


# ---------------------------------------------------------------------------
# Complimentary items and damage
# ---------------------------------------------------------------------------

def _complementary_reference() -> str:
    from ..models import _bar_reference

    return _bar_reference("BSC")


def _damage_reference() -> str:
    from ..models import _bar_reference

    return _bar_reference("BSD")


def _reconciliation_reference() -> str:
    from ..models import _bar_reference

    return _bar_reference("BSR")


@transaction.atomic
def record_complementary(
    *, session, item, quantity, recipient, reason, actor,
    approved_by=None, notes="", idempotency_key="", request=None,
) -> tuple[BarStoreComplementary, bool]:
    """Record stock given out without customer payment (CEO/management/comp).

    Stock leaves the Bar Store exactly once (an immutable ``ISSUE`` movement),
    the evidence row names the item, quantity, time, approving staff member,
    recipient account and reason — and it is NEVER counted as a paid sale.
    """
    from rest_framework.exceptions import ValidationError

    assert_can_operate_bar_store(actor)
    approver = _approver_or_refuse(actor, approved_by)
    session = BarStoreSession.objects.select_for_update().select_related("location").get(pk=session.pk)
    _assert_session_open(session, action="record complimentary items")
    item = StockItem.objects.select_for_update().get(pk=item.pk)
    require_whole_count(quantity, unit=item.base_unit)
    quantity = _quantity(quantity, positive=True)
    recipient = str(recipient or "").strip()
    if not recipient:
        raise ValidationError({"recipient": "Record who the stock was given to (CEO, Management, a department…)."})
    reason = _reason(reason)
    key = str(idempotency_key or "").strip()
    source_key = f"bar-comp:{session.reference}:{item.pk}:{key}" if key else ""

    movement, created = record_stock_movement(
        item=item, location=session.location,
        movement_type=StockMovement.Type.ISSUE, quantity_delta=-quantity,
        source_key=source_key or f"bar-comp:{session.reference}:{item.pk}:{timezone.now():%Y%m%d%H%M%S%f}",
        actor=actor, source_reference=session.reference,
        notes=f"Complimentary — {recipient}: {reason}"[:500],
        department="", recipient=recipient[:120],
        metadata={
            "bar_workflow": "COMPLEMENTARY", "bar_session": session.reference,
            "recipient": recipient, "reason": reason,
            "approved_by": _display_name(approver) or "",
        },
    )
    if not created:
        existing = BarStoreComplementary.objects.filter(movement=movement).first()
        if existing is not None:
            return existing, False
        raise ValidationError({"idempotency_key": "This key was already used for a different record."})
    record = BarStoreComplementary.objects.create(
        reference=_complementary_reference(), session=session, item=item,
        item_name=item.name, item_sku=item.sku, base_unit=item.base_unit,
        quantity=quantity, occurred_at=movement.occurred_at,
        recipient=recipient[:120], reason=reason[:500],
        approved_by=approver, approver_name=_display_name(approver) or "",
        actor=actor, movement=movement, notes=str(notes or "")[:500],
    )
    log_action(
        actor=actor, action="bar_store.complementary.recorded", instance=record, request=request,
        summary=f"{quantity} {unit_label(item.base_unit)} {item.name} given to {recipient}",
        changes={"quantity": str(quantity), "recipient": recipient, "reason": reason},
    )
    return record, True


@transaction.atomic
def record_damage(
    *, session, item, quantity, reason, actor, category="BROKEN",
    responsible_staff="", approved_by=None, notes="", idempotency_key="", request=None,
) -> tuple[BarStoreDamage, bool]:
    """Record approved broken/spoiled/lost stock.

    Stock is deducted exactly once (an immutable ``WRITE_OFF`` movement).
    Damaged items are never sales and never inflate revenue.
    """
    from rest_framework.exceptions import ValidationError

    assert_can_operate_bar_store(actor)
    approver = _approver_or_refuse(actor, approved_by)
    session = BarStoreSession.objects.select_for_update().select_related("location").get(pk=session.pk)
    _assert_session_open(session, action="record damages")
    item = StockItem.objects.select_for_update().get(pk=item.pk)
    require_whole_count(quantity, unit=item.base_unit)
    quantity = _quantity(quantity, positive=True)
    category = str(category or "BROKEN").upper()
    if category not in BarStoreDamage.Category.values:
        raise ValidationError({"category": "Choose a valid damage category."})
    reason = _reason(reason)
    key = str(idempotency_key or "").strip()
    source_key = f"bar-damage:{session.reference}:{item.pk}:{key}" if key else ""

    movement, created = record_stock_movement(
        item=item, location=session.location,
        movement_type=StockMovement.Type.WRITE_OFF, quantity_delta=-quantity,
        source_key=source_key or f"bar-damage:{session.reference}:{item.pk}:{timezone.now():%Y%m%d%H%M%S%f}",
        actor=actor, source_reference=session.reference,
        notes=f"Damage ({category}): {reason}"[:500],
        metadata={
            "bar_workflow": "DAMAGE", "bar_session": session.reference,
            "category": category, "reason": reason,
            "responsible_staff": responsible_staff,
            "approved_by": _display_name(approver) or "",
        },
    )
    if not created:
        existing = BarStoreDamage.objects.filter(movement=movement).first()
        if existing is not None:
            return existing, False
        raise ValidationError({"idempotency_key": "This key was already used for a different record."})
    record = BarStoreDamage.objects.create(
        reference=_damage_reference(), session=session, item=item,
        item_name=item.name, item_sku=item.sku, base_unit=item.base_unit,
        quantity=quantity, category=category, occurred_at=movement.occurred_at,
        reason=reason[:500], responsible_staff=str(responsible_staff or "")[:120],
        approved_by=approver, approver_name=_display_name(approver) or "",
        actor=actor, movement=movement, notes=str(notes or "")[:500],
    )
    log_action(
        actor=actor, action="bar_store.damage.recorded", instance=record, request=request,
        summary=f"{quantity} {unit_label(item.base_unit)} {item.name} written off ({category})",
        changes={"quantity": str(quantity), "category": category, "reason": reason},
    )
    return record, True


@transaction.atomic
def record_correction(
    *, session, item, new_quantity, reason, actor,
    approved_by=None, notes="", idempotency_key="", request=None,
):
    """The Edit column: one authorised, auditable correction of stock at hand.

    Posts through the existing controlled adjustment mechanism (immutable
    ``ADJUSTMENT`` movement + ``StockBalanceAdjustment`` evidence with the
    previous and corrected quantities, the reason, the user and the time).
    The original POS sale is NEVER edited and frozen history NEVER changes.
    """
    from rest_framework.exceptions import ValidationError

    assert_can_operate_bar_store(actor)
    approver = _approver_or_refuse(actor, approved_by)
    session = BarStoreSession.objects.select_for_update().select_related("location").get(pk=session.pk)
    _assert_session_open(session, action="correct stock records")
    item = StockItem.objects.select_for_update().get(pk=item.pk)
    reason = _reason(reason)
    balance = StockBalance.objects.filter(item=item, location=session.location).first()
    if balance is None:
        raise ValidationError({"item_id": "This item has no Bar Store stock record to correct."})
    adjustment, created = adjust_stock_balance(
        balance=balance, new_quantity=new_quantity, reason=reason, actor=actor,
        notes=f"[{session.reference}] authorised correction; approver {_display_name(approver) or 'n/a'}"
              f"{'; ' + notes if notes else ''}",
        idempotency_key=idempotency_key,
    )
    log_action(
        actor=actor, action="bar_store.correction.recorded", instance=adjustment, request=request,
        summary=(
            f"Bar Store correction {item.name}: {adjustment.previous_quantity} → "
            f"{adjustment.new_quantity} ({reason})"
        ),
        changes={
            "previous_quantity": str(adjustment.previous_quantity),
            "new_quantity": str(adjustment.new_quantity),
            "reason": reason,
            "approved_by": _display_name(approver) or "",
            "session": session.reference,
        },
    )
    return adjustment, created


def _assert_session_open(session, *, action):
    from rest_framework.exceptions import ValidationError

    if session.status != BarStoreSession.Status.OPEN:
        raise ValidationError({
            "session": (
                f"The stock account for {session.session_date:%d %B %Y} is CLOSED and cannot "
                f"be changed. You can {action} only while the day's account is open."
            )
        })


def _display_name(user) -> str:
    if user is None:
        return ""
    for attr in ("get_full_name",):
        try:
            value = getattr(user, attr)()
            if value:
                return value
        except Exception:
            pass
    return str(getattr(user, "email", "") or getattr(user, "username", "") or "")


def _json_safe(value):
    """Make evidence payloads safe for the JSONField (Decimals as strings)."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


# ---------------------------------------------------------------------------
# Bin-card computation — everything derived from the immutable ledger
# ---------------------------------------------------------------------------

def _window_bounds(session):
    """``[window_start, closed_at)`` — closed-at is exclusive."""
    end = session.closed_at or timezone.now()
    return session.window_start, end


def session_financial_summary(*, session, end_at=None):
    """Summarise Bar POS financial events in one stock-session window.

    The reporting period is the same half-open accounting window as the stock
    bin card: ``[window_start, closed_at)``. Sales charges, captured tenders,
    return credits, refunds and their posted reversals are attributed by their
    own recorded event timestamps. Gross events and reversal events are shown
    separately, so a same-session reversal nets to zero without erasing the
    immutable transaction history.

    No financial rows are written here. Existing POS and finance records remain
    the sources of truth. Closed sessions with saved close-time evidence return
    that snapshot unchanged; legacy closed sessions without one are reconstructed
    from their recorded event windows.
    """
    from apps.finance.models import FinancialLine, FinancialTransaction
    from apps.pos.models import PosOrder, PosOrderReturn, PosTender
    from apps.pos.services.order_classification import exclude_minimart_orders

    # Preserve the report staff signed off at close. This also keeps a later
    # tender/refund/reversal from rewriting historical closed-session figures.
    if session.status == BarStoreSession.Status.CLOSED and end_at is None:
        evidence = session.closing_evidence if isinstance(session.closing_evidence, dict) else {}
        snapshot = evidence.get("financial_summary")
        if not isinstance(snapshot, dict):
            closing_summary = evidence.get("summary")
            snapshot = closing_summary.get("financial_summary") if isinstance(closing_summary, dict) else None
        if isinstance(snapshot, dict):
            return dict(snapshot)

    start, window_end = _window_bounds(session)
    end = end_at or window_end
    if end < start:
        end = start

    def in_window(queryset, *event_fields):
        return queryset.annotate(
            _session_event_at=Coalesce(*event_fields, output_field=DateTimeField())
        ).filter(_session_event_at__gte=start, _session_event_at__lt=end)

    def money(value):
        return Decimal(value or 0).quantize(MONEY, rounding=ROUND_HALF_UP)

    def reversal_events(original_type, **filters):
        queryset = FinancialTransaction.objects.filter(
            type=FinancialTransaction.Type.VOID,
            status=FinancialTransaction.Status.POSTED,
            currency__iexact="NGN",
            reversal_of__type=original_type,
            reversal_of__currency__iexact="NGN",
            **filters,
        )
        return in_window(queryset, "posted_at", "occurred_at", "created_at")

    def reversal_amount_rows(queryset, *group_fields):
        return queryset.order_by().values(*group_fields).annotate(
            total=Sum(
                "lines__amount",
                filter=Q(lines__direction=FinancialLine.Direction.DEBIT),
            ),
            count=Count("pk", distinct=True),
        )

    ngn_bar_orders = exclude_minimart_orders(
        PosOrder.objects.filter(mode=PosOrder.Mode.BAR, currency__iexact="NGN")
    )
    bar_order_ids = ngn_bar_orders.values("pk")

    # Count posted charges in their own event window even if they were later
    # reversed. The reversal is a separate event below; cancelled orders that
    # never received a posted charge have no qualifying charge transaction.
    charged_orders = ngn_bar_orders.filter(
        charge_transaction__type=FinancialTransaction.Type.POS_CHARGE,
        charge_transaction__status__in=[
            FinancialTransaction.Status.POSTED,
            FinancialTransaction.Status.VOIDED,
        ],
        charge_transaction__currency__iexact="NGN",
    )
    sales_in_window = list(in_window(
        charged_orders,
        "charge_transaction__posted_at",
        "charge_transaction__occurred_at",
        "delivered_at",
        "created_at",
    ).distinct().only("pk", "total_amount", "returned_amount"))
    gross_sales = money(sum(
        (Decimal(order.total_amount or 0) for order in sales_in_window),
        Decimal("0.00"),
    ))

    # Only active charges contribute a current unpaid balance. A reversed
    # charge remains visible as its own event but cannot create an open balance.
    active_sales = ngn_bar_orders.filter(
        status=PosOrder.Status.DELIVERED,
        charge_transaction__type=FinancialTransaction.Type.POS_CHARGE,
        charge_transaction__status=FinancialTransaction.Status.POSTED,
        charge_transaction__currency__iexact="NGN",
    ).exclude(charge_transaction__reversals__status=FinancialTransaction.Status.POSTED)
    active_sales_in_window = list(in_window(
        active_sales,
        "charge_transaction__posted_at",
        "charge_transaction__occurred_at",
        "delivered_at",
        "created_at",
    ).distinct().only("pk", "total_amount", "returned_amount"))
    active_order_ids = [order.pk for order in active_sales_in_window]

    sale_reversals = reversal_events(
        FinancialTransaction.Type.POS_CHARGE,
        reversal_of__pos_order_charge__pk__in=bar_order_ids,
    ).aggregate(
        total=Sum(
            "lines__amount",
            filter=Q(lines__direction=FinancialLine.Direction.DEBIT),
        ),
        count=Count("pk", distinct=True),
    )
    sales_reversed = money(sale_reversals["total"])
    sales_reversal_count = int(sale_reversals["count"] or 0)

    # Return credits are shown as original posted events, including a credit
    # later reversed. The reversing VOID is a separate, positive sales
    # adjustment in the session where it was posted.
    return_credit_events = in_window(
        PosOrderReturn.objects.filter(
            order_id__in=bar_order_ids,
            credit_transaction__type=FinancialTransaction.Type.ADJUSTMENT,
            credit_transaction__status__in=[
                FinancialTransaction.Status.POSTED,
                FinancialTransaction.Status.VOIDED,
            ],
            credit_transaction__currency__iexact="NGN",
        ),
        "credit_transaction__posted_at",
        "credit_transaction__occurred_at",
        "created_at",
    )
    return_totals = return_credit_events.aggregate(
        total=Sum("returned_amount"), count=Count("pk", distinct=True),
    )
    sales_returns = money(return_totals["total"])
    sales_return_count = int(return_totals["count"] or 0)
    active_return_events = return_credit_events.filter(
        credit_transaction__status=FinancialTransaction.Status.POSTED,
    ).exclude(credit_transaction__reversals__status=FinancialTransaction.Status.POSTED)

    return_credit_reversals = reversal_events(
        FinancialTransaction.Type.ADJUSTMENT,
        reversal_of__pos_return_credit__order_id__in=bar_order_ids,
    ).aggregate(
        total=Sum(
            "lines__amount",
            filter=Q(lines__direction=FinancialLine.Direction.DEBIT),
        ),
        count=Count("pk", distinct=True),
    )
    sales_return_reversals = money(return_credit_reversals["total"])
    sales_return_reversal_count = int(return_credit_reversals["count"] or 0)
    total_amount_sold = money(
        gross_sales - sales_returns + sales_return_reversals - sales_reversed
    )

    # A PosTender row is one captured receipt. Keep gross captured events even
    # when a linked transaction was later voided; the posted reversal is shown
    # separately so event-period totals reconcile without double counting.
    payment_tenders = (
        PosTender.objects.filter(
            order_id__in=ngn_bar_orders.filter(
                status__in=[PosOrder.Status.DELIVERED, PosOrder.Status.VOIDED],
            ).values("pk"),
            status=PosTender.Status.CAPTURED,
            currency__iexact="NGN",
            order__currency__iexact="NGN",
        )
        .filter(
            Q(collection_transaction__isnull=True)
            | Q(
                collection_transaction__type=FinancialTransaction.Type.PAYMENT_COLLECTION,
                collection_transaction__status__in=[
                    FinancialTransaction.Status.POSTED,
                    FinancialTransaction.Status.VOIDED,
                ],
            )
        )
    )
    payment_events = in_window(
        payment_tenders,
        "captured_at",
        "collection_transaction__posted_at",
        "collection_transaction__occurred_at",
        "created_at",
    )
    payment_rows = payment_events.values("method").annotate(
        total=Sum("amount"), count=Count("pk", distinct=True),
    )
    payment_totals = {row["method"]: money(row["total"]) for row in payment_rows}
    known_methods = {
        PosTender.Method.CASH,
        PosTender.Method.CARD,
        PosTender.Method.BANK_TRANSFER,
    }
    cash_received = payment_totals.get(PosTender.Method.CASH, money(0))
    pos_card_received = payment_totals.get(PosTender.Method.CARD, money(0))
    bank_transfer_received = payment_totals.get(PosTender.Method.BANK_TRANSFER, money(0))
    other_received = money(sum(
        (amount for method, amount in payment_totals.items() if method not in known_methods),
        Decimal("0.00"),
    ))
    total_received = money(sum(payment_totals.values(), Decimal("0.00")))
    tender_count = sum(int(row["count"] or 0) for row in payment_rows)

    # A posted reversal of a collection is a cash/card/bank outflow. Link it
    # through the original collection's tender and restrict it to Bar orders.
    collection_reversal_rows = reversal_amount_rows(
        reversal_events(
            FinancialTransaction.Type.PAYMENT_COLLECTION,
            reversal_of__pos_tender_collection__order_id__in=bar_order_ids,
        ),
        "reversal_of__pos_tender_collection__method",
    )
    collection_reversal_totals = {
        row["reversal_of__pos_tender_collection__method"]: money(row["total"])
        for row in collection_reversal_rows
    }
    cash_collections_reversed = collection_reversal_totals.get(PosTender.Method.CASH, money(0))
    pos_card_collections_reversed = collection_reversal_totals.get(PosTender.Method.CARD, money(0))
    bank_transfer_collections_reversed = collection_reversal_totals.get(
        PosTender.Method.BANK_TRANSFER, money(0)
    )
    other_collections_reversed = money(sum(
        (amount for method, amount in collection_reversal_totals.items() if method not in known_methods),
        Decimal("0.00"),
    ))
    total_collections_reversed = money(sum(collection_reversal_totals.values(), Decimal("0.00")))
    collection_reversal_count = sum(int(row["count"] or 0) for row in collection_reversal_rows)

    # Refund payouts are gross outflow events. If a later posted VOID reverses
    # one, preserve the payout in its original window and report the return of
    # funds separately in the reversal window.
    refund_rows = in_window(
        PosOrderReturn.objects.filter(
            order_id__in=bar_order_ids,
            refund_status=PosOrderReturn.RefundStatus.COMPLETED,
            refund_transaction__type=FinancialTransaction.Type.REFUND,
            refund_transaction__status__in=[
                FinancialTransaction.Status.POSTED,
                FinancialTransaction.Status.VOIDED,
            ],
            refund_transaction__currency__iexact="NGN",
        ),
        "refund_transaction__posted_at",
        "refund_transaction__occurred_at",
        "refund_recorded_at",
        "created_at",
    ).values("refund_method").annotate(
        total=Sum("refund_due"), count=Count("pk", distinct=True),
    )
    refund_totals = {row["refund_method"]: money(row["total"]) for row in refund_rows}
    cash_refunded = refund_totals.get(PosOrderReturn.RefundMethod.CASH, money(0))
    pos_card_refunded = refund_totals.get(PosOrderReturn.RefundMethod.CARD, money(0))
    bank_transfer_refunded = refund_totals.get(PosOrderReturn.RefundMethod.BANK_TRANSFER, money(0))
    refund_methods = {
        PosOrderReturn.RefundMethod.CASH,
        PosOrderReturn.RefundMethod.CARD,
        PosOrderReturn.RefundMethod.BANK_TRANSFER,
    }
    other_refunded = money(sum(
        (amount for method, amount in refund_totals.items() if method not in refund_methods),
        Decimal("0.00"),
    ))
    total_refunds_paid = money(sum(refund_totals.values(), Decimal("0.00")))
    refund_count = sum(int(row["count"] or 0) for row in refund_rows)

    refund_reversal_events = reversal_events(
        FinancialTransaction.Type.REFUND,
        reversal_of__pos_return_refund__order_id__in=bar_order_ids,
    )
    refund_reversal_rows = reversal_amount_rows(
        refund_reversal_events,
        "reversal_of__pos_return_refund__refund_method",
    )
    pending_refund_reversals = refund_reversal_events.filter(
        reversal_of__pos_return_refund__credit_transaction__status=FinancialTransaction.Status.POSTED,
    ).exclude(
        reversal_of__pos_return_refund__credit_transaction__reversals__status=FinancialTransaction.Status.POSTED
    ).aggregate(
        total=Sum(
            "lines__amount",
            filter=Q(lines__direction=FinancialLine.Direction.DEBIT),
        ),
        count=Count("pk", distinct=True),
    )
    refund_reversal_totals = {
        row["reversal_of__pos_return_refund__refund_method"]: money(row["total"])
        for row in refund_reversal_rows
    }
    cash_refund_reversals_received = refund_reversal_totals.get(
        PosOrderReturn.RefundMethod.CASH, money(0)
    )
    pos_card_refund_reversals_received = refund_reversal_totals.get(
        PosOrderReturn.RefundMethod.CARD, money(0)
    )
    bank_transfer_refund_reversals_received = refund_reversal_totals.get(
        PosOrderReturn.RefundMethod.BANK_TRANSFER, money(0)
    )
    other_refund_reversals_received = money(sum(
        (amount for method, amount in refund_reversal_totals.items() if method not in refund_methods),
        Decimal("0.00"),
    ))
    total_refund_reversals_received = money(sum(refund_reversal_totals.values(), Decimal("0.00")))
    refund_reversal_count = sum(int(row["count"] or 0) for row in refund_reversal_rows)

    # The balance uses active postings across the order's life, not just this
    # window. Cap each order separately so an overpayment cannot hide another
    # sale's unpaid balance.
    paid_by_order = {}
    credited_by_order = {}
    if active_order_ids:
        paid_rows = (
            PosTender.objects.filter(
                order_id__in=active_order_ids,
                status=PosTender.Status.CAPTURED,
                currency__iexact="NGN",
            )
            .filter(
                Q(collection_transaction__isnull=True)
                | Q(
                    collection_transaction__type=FinancialTransaction.Type.PAYMENT_COLLECTION,
                    collection_transaction__status=FinancialTransaction.Status.POSTED,
                )
            )
            .exclude(collection_transaction__reversals__status=FinancialTransaction.Status.POSTED)
            .values("order_id")
            .annotate(total=Sum("amount"))
        )
        paid_by_order = {row["order_id"]: money(row["total"]) for row in paid_rows}
        credit_rows = (
            PosOrderReturn.objects.filter(
                order_id__in=active_order_ids,
                credit_transaction__type=FinancialTransaction.Type.ADJUSTMENT,
                credit_transaction__status=FinancialTransaction.Status.POSTED,
                credit_transaction__currency__iexact="NGN",
            )
            .exclude(credit_transaction__reversals__status=FinancialTransaction.Status.POSTED)
            .values("order_id")
            .annotate(total=Sum("returned_amount"))
        )
        credited_by_order = {row["order_id"]: money(row["total"]) for row in credit_rows}
    outstanding_balance = money(sum((
        max(
            Decimal("0.00"),
            money(order.total_amount)
            - credited_by_order.get(order.pk, money(0))
            - paid_by_order.get(order.pk, money(0)),
        )
        for order in active_sales_in_window
    ), Decimal("0.00")))

    pending_return_statuses = [
        PosOrderReturn.RefundStatus.PENDING,
        PosOrderReturn.RefundStatus.AWAITING_APPROVAL,
        PosOrderReturn.RefundStatus.PROCESSING,
        PosOrderReturn.RefundStatus.FAILED,
    ]
    pending_return_totals = active_return_events.filter(
        refund_due__gt=0,
        refund_status__in=pending_return_statuses,
    ).aggregate(total=Sum("refund_due"), count=Count("pk", distinct=True))
    pending_refunds = money(
        (pending_return_totals["total"] or 0) + (pending_refund_reversals["total"] or 0)
    )
    pending_refund_count = (
        int(pending_return_totals["count"] or 0)
        + int(pending_refund_reversals["count"] or 0)
    )
    # A posted refund reversal always remains an inflow event. It reopens a
    # refund obligation only while the corresponding sales credit is active.

    return {
        "session_reference": session.reference,
        "session_date": session.session_date,
        "session_status": session.status,
        "currency": "NGN",
        "window_start": start,
        "window_end": end,
        "sales_order_count": len(sales_in_window),
        "sales_value_before_returns": gross_sales,
        "sales_returns": sales_returns,
        "sales_return_count": sales_return_count,
        "sales_reversals": sales_reversed,
        "sales_reversal_count": sales_reversal_count,
        "sales_return_reversals": sales_return_reversals,
        "sales_return_reversal_count": sales_return_reversal_count,
        "total_amount_sold": total_amount_sold,
        "cash_received": cash_received,
        "pos_card_received": pos_card_received,
        "bank_transfer_received": bank_transfer_received,
        "other_received": other_received,
        "total_received": total_received,
        "captured_tender_count": tender_count,
        "cash_collections_reversed": cash_collections_reversed,
        "pos_card_collections_reversed": pos_card_collections_reversed,
        "bank_transfer_collections_reversed": bank_transfer_collections_reversed,
        "other_collections_reversed": other_collections_reversed,
        "total_collections_reversed": total_collections_reversed,
        "collection_reversal_count": collection_reversal_count,
        "cash_refunded": cash_refunded,
        "pos_card_refunded": pos_card_refunded,
        "bank_transfer_refunded": bank_transfer_refunded,
        "other_refunded": other_refunded,
        "total_refunds_paid": total_refunds_paid,
        "refund_count": refund_count,
        "cash_refund_reversals_received": cash_refund_reversals_received,
        "pos_card_refund_reversals_received": pos_card_refund_reversals_received,
        "bank_transfer_refund_reversals_received": bank_transfer_refund_reversals_received,
        "other_refund_reversals_received": other_refund_reversals_received,
        "total_refund_reversals_received": total_refund_reversals_received,
        "refund_reversal_count": refund_reversal_count,
        "net_received": money(
            total_received
            - total_refunds_paid
            - total_collections_reversed
            + total_refund_reversals_received
        ),
        "outstanding_balance": outstanding_balance,
        "pending_refunds": pending_refunds,
        "pending_refund_count": pending_refund_count,
    }


def _session_movement_rows(session):
    """Every ledger movement at this store inside the session's window.

    Only the columns the bin card actually aggregates are selected, and the
    stock item is NOT joined here: the caller resolves every item in one
    catalogue query instead (a per-row join/relationship walk was the source
    of the page's hundreds of round trips). The window predicate is served by
    ``inv_movement_loc_occurred_idx`` (inventory migration 0023).
    """
    start, end = _window_bounds(session)
    return (
        StockMovement.objects.filter(
            location=session.location, occurred_at__gte=start, occurred_at__lt=end,
        )
        .only(
            # ``reference`` is read for a mid-session OPENING movement, so it
            # must be selected here — omitting it made Django reload the row
            # once per newly-opened item (a deferred-field N+1).
            "id", "reference", "type", "quantity_delta", "source_key",
            "source_reference", "metadata", "item_id",
        )
        .order_by("occurred_at", "pk")
    )


def _unit_price_for(item: StockItem):
    """The applicable selling price per base unit from existing configuration.

    1. the explicit ``StockItem.unit_selling_price`` when configured;
    2. otherwise the linked POS menu price divided by the direct-sale
       quantity per menu unit (a crate of 24 priced per bottle).
    Never hard-coded here.
    """
    if item.unit_selling_price is not None:
        return Decimal(item.unit_selling_price).quantize(MONEY)
    menu = getattr(item, "direct_sale_menu_item", None)
    per_unit = Decimal(item.direct_sale_quantity or 0)
    if menu is not None and per_unit > ZERO:
        try:
            return (Decimal(menu.base_price) / per_unit).quantize(MONEY, rounding=ROUND_HALF_UP)
        except (InvalidOperation, ZeroDivisionError):
            return None
    return None


def _sales_amount_for(session, item: StockItem, consumption_movements):
    """Actual revenue from the individual POS transaction lines.

    Falls back to quantity × applicable unit price when the transaction lines
    cannot be recovered (never a fabricated price). Revenue is sales revenue,
    not profit; complimentary stock and damages never touch it.
    """
    if not consumption_movements:
        return Decimal("0.00")
    order_refs = []
    qty = Decimal(ZERO)
    for movement in consumption_movements:
        meta = movement.metadata or {}
        ref = str(meta.get("pos_order") or movement.source_reference or "").strip()
        if ref:
            order_refs.append(ref)
        qty += -Decimal(movement.quantity_delta)
    if not order_refs:
        price = _unit_price_for(item)
        return ((qty * price).quantize(MONEY, rounding=ROUND_HALF_UP)) if price is not None else Decimal("0.00")
    from apps.pos.models import PosOrder

    menu_id = item.direct_sale_menu_item_id
    amount = Decimal("0.00")
    matched = False
    orders = PosOrder.objects.filter(reference__in=sorted(set(order_refs))).prefetch_related("lines")
    for order in orders:
        for line in order.lines.all():
            if menu_id is not None and line.menu_item_id == menu_id:
                amount += Decimal(line.line_total)
                matched = True
    if matched:
        return amount.quantize(MONEY, rounding=ROUND_HALF_UP)
    price = _unit_price_for(item)
    return ((qty * price).quantize(MONEY, rounding=ROUND_HALF_UP)) if price is not None else Decimal("0.00")


#: Chunk size for the ``IN (...)`` lookups below. One very long stock-session
#: window must never build an unbounded SQL statement, and MySQL/PostgreSQL
#: both plan a bounded list better than a five-figure one.
_ORDER_REF_CHUNK = 500


def _items_by_id(item_ids):
    """Every stock item one bin-card page needs — in ONE query.

    The page used to re-query ``StockItem`` once per rendered row (once per
    item, plus one more inside the revenue helper), which is what turned a
    single stock-account load into hundreds of round trips against the
    production database. ``direct_sale_menu_item`` is joined here because the
    applicable unit price and the POS revenue roll-up both need it.
    """
    ids = {int(pk) for pk in item_ids if pk is not None}
    if not ids:
        return {}
    return {
        item.pk: item
        for item in StockItem.objects.filter(pk__in=sorted(ids)).select_related(
            "direct_sale_menu_item"
        )
    }


def _sales_amounts_for_rows(rows):
    """Amount Sold That Day for EVERY row, from the real POS transaction lines.

    One query per 500 referenced POS orders for the whole page, instead of the
    previous "one PosOrder query (plus its line prefetch) per item" — with a
    full bar catalogue that alone was several hundred queries.

    The figures are unchanged: for each item the amount is the sum of the
    ``line_total`` of the transaction lines that sold THAT item's linked menu
    product, across the POS orders this session's consumption movements name.
    When those lines cannot be recovered the applicable unit price × quantity
    is used, exactly as before (never a fabricated price).
    """
    from apps.pos.models import PosOrderLine

    refs_by_item: dict[int, set[str]] = {}
    qty_by_item: dict[int, Decimal] = {}
    menu_by_item: dict[int, int | None] = {}
    all_refs: set[str] = set()
    for row in rows:
        movements = row.get("_consumption") or []
        if not movements:
            continue
        refs: set[str] = set()
        quantity = Decimal("0.0000")
        for movement in movements:
            meta = movement.metadata or {}
            ref = str(meta.get("pos_order") or movement.source_reference or "").strip()
            if ref:
                refs.add(ref)
            quantity += -Decimal(movement.quantity_delta)
        item_id = row["item_id"]
        refs_by_item[item_id] = refs
        qty_by_item[item_id] = quantity
        menu_by_item[item_id] = row.get("_menu_item_id")
        all_refs |= refs

    wanted_menu_ids = {menu_id for menu_id in menu_by_item.values() if menu_id is not None}
    line_totals: dict[tuple[str, int], Decimal] = {}
    if all_refs and wanted_menu_ids:
        ordered_refs = sorted(all_refs)
        for start in range(0, len(ordered_refs), _ORDER_REF_CHUNK):
            chunk = ordered_refs[start:start + _ORDER_REF_CHUNK]
            for ref, menu_id, line_total in (
                PosOrderLine.objects.filter(
                    order__reference__in=chunk,
                    menu_item_id__in=sorted(wanted_menu_ids),
                ).values_list("order__reference", "menu_item_id", "line_total")
            ):
                key = (ref, menu_id)
                line_totals[key] = line_totals.get(key, Decimal("0.00")) + Decimal(line_total or 0)

    prices = {row["item_id"]: row.get("unit_price") for row in rows}
    amounts: dict[int, Decimal] = {}
    for item_id, refs in refs_by_item.items():
        menu_id = menu_by_item.get(item_id)
        amount = Decimal("0.00")
        matched = False
        if menu_id is not None:
            for ref in refs:
                value = line_totals.get((ref, menu_id))
                if value is not None:
                    amount += value
                    matched = True
        if matched:
            amounts[item_id] = amount.quantize(MONEY, rounding=ROUND_HALF_UP)
            continue
        price = prices.get(item_id)
        if price is None:
            amounts[item_id] = Decimal("0.00")
            continue
        quantity = qty_by_item.get(item_id, Decimal("0.0000"))
        amounts[item_id] = (quantity * price).quantize(MONEY, rounding=ROUND_HALF_UP)
    return amounts


def session_rows(*, session, search: str = "", count_results=None, item_ids=None):
    """The bin-card rows: one dict per item, every figure from the ledger.

    Columns follow the page exactly: opening, new stock, total, quantity sold,
    unit price, amount sold that day, complementary, damage, closing.
    ``adjustments_net`` carries every other legitimate movement in the window
    (POS unopened-item returns, approved corrections, cross-window sale
    reversals) so the closing figure always equals the real ledger balance —
    disclosed in History and the summary, never silently folded away.

    ``count_results`` (item_id → {"physical": …, "discrepancy": …}) attaches
    the close-time physical count evidence while the session is being
    finalised; once closed, the frozen closing lines are read back instead.

    ``item_ids`` restricts the computation to the given items (used by the
    History panel, which needs one item's live line rather than the whole
    page). Every figure is produced by exactly the same code either way, so a
    restricted call can never disagree with the full bin card.

    The query plan is deliberately flat — a fixed number of set-based queries
    (openings, movements, catalog, POS lines, frozen counts) regardless of how
    many items or transactions the page holds — because the previous per-row
    lookups made one page load issue hundreds of round trips and time out.
    """
    wanted_ids = None
    if item_ids is not None:
        wanted_ids = {int(pk) for pk in item_ids if pk is not None}
        if not wanted_ids:
            return []

    openings = {
        row.item_id: row for row in session.opening_lines.all()
    }
    if wanted_ids is not None:
        openings = {item_id: row for item_id, row in openings.items() if item_id in wanted_ids}
    comp_movements = {
        row.movement_id: row for row in BarStoreComplementary.objects.filter(session=session)
    }
    damage_movements = {
        row.movement_id: row for row in BarStoreDamage.objects.filter(session=session)
    }
    physical_counts = dict(count_results or {})
    if not physical_counts and session.status == BarStoreSession.Status.CLOSED:
        physical_counts = {
            row.item_id: {"physical": row.physical_count, "discrepancy": row.discrepancy}
            for row in BarStoreClosingLine.objects.filter(session=session)
            if row.physical_count is not None
        }
    buckets: dict[int, dict] = {}

    def bucket(item):
        row = buckets.get(item.pk)
        if row is None:
            opening = openings.get(item.pk)
            row = {
                "item_id": item.pk,
                "item_name": (opening.item_name if opening else item.name),
                "item_sku": (opening.item_sku if opening else item.sku),
                "category": str(getattr(item, "category", "") or "").strip(),
                "base_unit": (opening.base_unit if opening else item.base_unit) or item.base_unit,
                "opening": (opening.opening_quantity if opening else ZERO),
                "opening_source": (opening.source if opening else "MID_SESSION"),
                "opening_source_reference": (opening.source_reference if opening else ""),
                "new_stock": ZERO,
                "quantity_sold": ZERO,
                "sales_amount": Decimal("0.00"),
                "complementary": ZERO,
                "damage": ZERO,
                "adjustments_net": ZERO,
                "sold_reversed": ZERO,
                "returns_net": ZERO,
                "_consumption": [],
                "_menu_item_id": getattr(item, "direct_sale_menu_item_id", None),
            }
            buckets[item.pk] = row
        return row

    movement_queryset = _session_movement_rows(session)
    if wanted_ids is not None:
        movement_queryset = movement_queryset.filter(item_id__in=sorted(wanted_ids))
    movements = list(movement_queryset)

    # ONE catalog query for every item on the page (was: one per row).
    items = _items_by_id(set(openings) | {movement.item_id for movement in movements})

    for item_id in list(openings):
        item = items.get(item_id)
        if item is not None:
            bucket(item)

    for movement in movements:
        item = items.get(movement.item_id)
        if item is None:
            # A stock item that no longer resolves can never produce a bin-card
            # row; its movement stays in the ledger untouched.
            continue
        row = bucket(item)
        delta = Decimal(movement.quantity_delta).quantize(QTY)
        if movement.id in comp_movements:
            row["complementary"] += -delta
        elif movement.id in damage_movements:
            row["damage"] += -delta
        elif movement.type == StockMovement.Type.POS_CONSUMPTION:
            sold_here = -delta
            row["quantity_sold"] += sold_here
            if sold_here < ZERO:
                row["sold_reversed"] += -sold_here
            if sold_here > ZERO:
                row["_consumption"].append(movement)
        elif movement.type in NEW_STOCK_TYPES and delta > ZERO:
            row["new_stock"] += delta
        elif (movement.type == StockMovement.Type.OPENING
              and delta > ZERO
              and row["opening"] == ZERO
              and row["opening_source"] == "MID_SESSION"):
            # First-time opening stock posted after the session started belongs
            # in Opening Stocks rather than being hidden inside adjustments_net.
            row["opening"] += delta
            row["opening_source"] = "OPENING_STOCK"
            row["opening_source_reference"] = movement.reference
        elif (movement.type == StockMovement.Type.ADJUSTMENT
              and str(movement.source_key or "").startswith(POS_REVERSAL_KEY_PREFIX)
              and delta > ZERO):
            # A reversed POS consumption: the sale it cancels must not stay
            # counted as sold in the same session's page. Beyond the sold
            # quantity of this window it becomes a disclosed adjustment (the
            # original sale happened on an earlier, now-frozen page).
            reduction = min(row["quantity_sold"], delta)
            row["quantity_sold"] -= reduction
            row["sold_reversed"] += reduction
            row["adjustments_net"] += (delta - reduction)
        else:
            # Every other legitimate ledger movement (POS_RETURN of unopened
            # items, approved ADJUSTMENTs, write-offs recorded outside the
            # damage workflow, transfers out, …) is disclosed here.
            row["adjustments_net"] += delta
            if movement.type == StockMovement.Type.POS_RETURN and delta > ZERO:
                row["returns_net"] += delta

    rows = []
    search_text = str(search or "").strip().lower()
    for row in buckets.values():
        row["total"] = row["opening"] + row["new_stock"]
        row["closing"] = (
            row["total"] - row["quantity_sold"] - row["complementary"] - row["damage"]
            + row["adjustments_net"]
        )
        item = items.get(row["item_id"])
        row["unit_price"] = _unit_price_for(item) if item is not None else None

    # ONE set of POS-line queries for the whole page (was: two per item).
    amounts = _sales_amounts_for_rows(list(buckets.values()))
    for row in buckets.values():
        row["sales_amount"] = amounts.get(row["item_id"], Decimal("0.00"))
        row.pop("_consumption", None)
        row.pop("_menu_item_id", None)
        closing = physical_counts.get(row["item_id"])
        if closing is not None and closing.get("physical") is not None:
            row["physical_count"] = closing["physical"]
            row["discrepancy"] = closing.get("discrepancy")
        if search_text and search_text not in row["item_name"].lower() and search_text not in row["item_sku"].lower() and search_text not in row["category"].lower():
            continue
        rows.append(row)
    from .category_ordering import category_rank_map, category_sort_key

    rank_map = category_rank_map()
    rows.sort(key=lambda r: (category_sort_key(r["category"], rank_map), r["item_name"].lower(), r["item_id"]))
    return rows


def session_summary(*, session, rows=None):
    """Session totals. Quantity totals are grouped per unit — never mixed."""
    rows = rows if rows is not None else session_rows(session=session)
    per_unit: dict[str, dict] = {}
    revenue = Decimal("0.00")
    for row in rows:
        unit = unit_label(row["base_unit"])
        totals = per_unit.setdefault(unit, {
            "unit": unit,
            "opening": ZERO, "new_stock": ZERO, "total": ZERO,
            "quantity_sold": ZERO, "complementary": ZERO, "damage": ZERO,
            "adjustments_net": ZERO, "closing": ZERO,
        })
        totals["opening"] += row["opening"]
        totals["new_stock"] += row["new_stock"]
        totals["total"] += row["total"]
        totals["quantity_sold"] += row["quantity_sold"]
        totals["complementary"] += row["complementary"]
        totals["damage"] += row["damage"]
        totals["adjustments_net"] += row["adjustments_net"]
        totals["closing"] += row["closing"]
        revenue += Decimal(row["sales_amount"] or 0)
    for totals in per_unit.values():
        for key, value in list(totals.items()):
            if key != "unit":
                totals[key] = value.quantize(QTY)
    # One query each: these rows are read three times below (count, net total
    # and the detail list) and were previously re-queried for every read.
    reconciliations = list(BarStoreReconciliation.objects.filter(session=session).order_by("pk"))
    discrepancy_net = sum(
        (Decimal(r.difference) for r in reconciliations), ZERO
    ).quantize(QTY)
    return {
        "item_count": len(rows),
        "per_unit": sorted(per_unit.values(), key=lambda t: t["unit"]),
        "sales_revenue": revenue.quantize(MONEY),
        "financial_summary": session_financial_summary(session=session),
        "complementary_records": BarStoreComplementary.objects.filter(session=session).count(),
        "damage_records": BarStoreDamage.objects.filter(session=session).count(),
        "reconciliation_count": len(reconciliations),
        "reconciliation_discrepancy_net": discrepancy_net,
        "reconciliation_detail": [
            {
                "reference": r.reference, "item_name": r.item_name,
                "expected": r.expected_quantity, "physical": r.physical_quantity,
                "difference": r.difference, "category": r.category,
                "reason": r.reason, "approved_by": r.approver_name,
            }
            for r in reconciliations
        ],
    }


def session_payload(*, session, search=""):
    """Everything the bin-card page needs in one response."""
    rows = session_rows(session=session, search=search)
    return {
        "session": session,
        "rows": rows,
        "summary": session_summary(session=session, rows=rows),
    }


# ---------------------------------------------------------------------------
# History — per item, across sessions, with the movement ledger
# ---------------------------------------------------------------------------

def item_history(*, item, location, session=None, date_from=None, date_to=None):
    """The complete stock history of one item on the Bar Store page.

    Two views, both immutable:
    * the frozen per-session bin-card lines (opening → closing, with staff and
      session references);
    * the chronological movement ledger with transaction references.
    """
    line_q = Q(session__location=location)
    if session is not None:
        line_q &= Q(session=session)
    if date_from is not None:
        line_q &= Q(session__session_date__gte=date_from)
    if date_to is not None:
        line_q &= Q(session__session_date__lte=date_to)

    opening_by_session = {
        row.session_id: row
        for row in BarStoreOpeningLine.objects.filter(line_q, item=item)
    }
    session_lines = []
    closings = BarStoreClosingLine.objects.filter(line_q, item=item).select_related(
        "session", "session__opened_by", "session__closed_by",
    )
    for closing in closings:
        opening = opening_by_session.get(closing.session_id)
        session_lines.append({
            "session_reference": closing.session.reference,
            "session_date": closing.session.session_date,
            "status": closing.session.status,
            "opened_at": closing.session.opened_at,
            "closed_at": closing.session.closed_at,
            "opened_by": _display_name(closing.session.opened_by),
            "closed_by": _display_name(closing.session.closed_by),
            "opening": opening.opening_quantity if opening else ZERO,
            "opening_source": opening.source if opening else "PREVIOUS_CLOSING",
            "new_stock": closing.new_stock,
            "total": (opening.opening_quantity if opening else ZERO) + closing.new_stock,
            "quantity_sold": closing.quantity_sold,
            "sales_amount": closing.sales_amount,
            "unit_price": closing.unit_price,
            "complementary": closing.complementary,
            "damage": closing.damage,
            "adjustments_net": closing.adjustments_net,
            "closing": closing.closing_quantity,
            "physical_count": closing.physical_count,
            "discrepancy": closing.discrepancy,
        })
    # A session still open: show live figures labelled as such.
    if session is None or session.status == BarStoreSession.Status.OPEN:
        open_sessions = BarStoreSession.objects.filter(
            location=location, status=BarStoreSession.Status.OPEN,
        )
        if session is not None:
            open_sessions = open_sessions.filter(pk=session.pk)
        for open_session_row in open_sessions:
            if any(line["session_reference"] == open_session_row.reference for line in session_lines):
                continue
            # Only this item's live line is needed — the whole page used to be
            # recomputed (and then filtered in Python) for one History click.
            for row in session_rows(session=open_session_row, item_ids=[item.pk]):
                session_lines.append({
                    "session_reference": open_session_row.reference,
                    "session_date": open_session_row.session_date,
                    "status": open_session_row.status,
                    "opened_at": open_session_row.opened_at,
                    "closed_at": None,
                    "opened_by": _display_name(open_session_row.opened_by),
                    "closed_by": "",
                    "opening": row["opening"],
                    "opening_source": row["opening_source"],
                    "new_stock": row["new_stock"],
                    "total": row["total"],
                    "quantity_sold": row["quantity_sold"],
                    "sales_amount": row["sales_amount"],
                    "unit_price": row["unit_price"],
                    "complementary": row["complementary"],
                    "damage": row["damage"],
                    "adjustments_net": row["adjustments_net"],
                    "closing": row["closing"],
                    "physical_count": None,
                    "discrepancy": None,
                })
    session_lines.sort(key=lambda line: (line["session_date"], line["session_reference"]), reverse=True)

    movement_q = Q(location=location, item=item)
    if session is not None:
        start, end = _window_bounds(session)
        movement_q &= Q(occurred_at__gte=start, occurred_at__lt=end)
    else:
        if date_from is not None or date_to is not None:
            from apps.core.utils import hotel_date_bounds

            if date_from is not None and date_to is not None:
                start, end = hotel_date_bounds(date_from, date_to)
                movement_q &= Q(occurred_at__gte=start, occurred_at__lt=end)
            elif date_from is not None:
                start, _ = hotel_date_bounds(date_from, date_from)
                movement_q &= Q(occurred_at__gte=start)
            else:
                _, end = hotel_date_bounds(date_to, date_to)
                movement_q &= Q(occurred_at__lt=end)
    movements = []
    for movement in StockMovement.objects.filter(movement_q).select_related("actor").order_by("-occurred_at", "-pk")[:200]:
        meta = movement.metadata or {}
        movements.append({
            "reference": movement.reference,
            "type": movement.type,
            "quantity_delta": movement.quantity_delta,
            "occurred_at": movement.occurred_at,
            "actor": _display_name(movement.actor),
            "source_reference": movement.source_reference,
            "notes": movement.notes,
            "bar_workflow": meta.get("bar_workflow", ""),
            "pos_order": meta.get("pos_order", ""),
            "recipient": movement.recipient or meta.get("recipient", ""),
        })

    complementary = list(
        BarStoreComplementary.objects.filter(session__location=location, item=item)
        .select_related("session", "actor", "approved_by")
        .order_by("-occurred_at")[:100]
    )
    damages = list(
        BarStoreDamage.objects.filter(session__location=location, item=item)
        .select_related("session", "actor", "approved_by")
        .order_by("-occurred_at")[:100]
    )
    reconciliations = list(
        BarStoreReconciliation.objects.filter(session__location=location, item=item)
        .select_related("session", "actor", "approved_by")
        .order_by("-occurred_at")[:100]
    )
    return {
        "item": item,
        "session_lines": session_lines,
        "movements": movements,
        "complementary": [
            {
                "reference": r.reference, "session_reference": r.session.reference,
                "quantity": r.quantity, "occurred_at": r.occurred_at,
                "recipient": r.recipient, "reason": r.reason,
                "approved_by": r.approver_name, "actor": _display_name(r.actor),
                "notes": r.notes,
            }
            for r in complementary
        ],
        "damages": [
            {
                "reference": r.reference, "session_reference": r.session.reference,
                "quantity": r.quantity, "category": r.category,
                "occurred_at": r.occurred_at, "reason": r.reason,
                "responsible_staff": r.responsible_staff,
                "approved_by": r.approver_name, "actor": _display_name(r.actor),
                "notes": r.notes,
            }
            for r in damages
        ],
        "reconciliations": [
            {
                "reference": r.reference, "session_reference": r.session.reference,
                "expected": r.expected_quantity, "physical": r.physical_quantity,
                "difference": r.difference, "category": r.category,
                "reason": r.reason, "occurred_at": r.occurred_at,
                "approved_by": r.approver_name, "actor": _display_name(r.actor),
            }
            for r in reconciliations
        ],
    }
