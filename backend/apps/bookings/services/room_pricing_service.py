"""Durable per-room/per-night pricing and cross-room-type moves.

A booking historically stores one room type and one total, while nightly
accommodation recognition divides that total across the whole stay.  That is
safe while every assigned room has the same type, but a cross-type move must
not revalue elapsed nights or another room.  This module adds two things:

* :func:`ensure_room_night_prices` writes the current per-room/night snapshot
  the first time a booking needs it, derived from the authoritative booking
  totals (never from a browser figure);
* :func:`preview_cross_type_room_change` / :func:`apply_cross_type_room_change`
  price only the moved room from the current hotel business date to checkout,
  using offers/personal-discount eligibility current at the move, retain all
  payments, and leave a downgrade overpayment as guest credit rather than
  auto-refunding it.

Posted nights are never rewritten.  An unposted night may be superseded by a
new current revision, and nightly recognition reads the same current rows so
it can never disagree with the reservation.
"""
from __future__ import annotations

import hashlib
from datetime import timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from apps.audit.services import log_action
from apps.core.exceptions import BookingStateError, RoomUnavailableError
from apps.core.utils import hotel_today, money
from apps.rooms.models import Room, RoomType

from ..models import Booking, BookingRoom, BookingRoomChange, BookingRoomNight
from . import availability, pricing

CENT = Decimal("0.01")
ZERO = Decimal("0.00")


def _q(value) -> Decimal:
    return Decimal(value or 0).quantize(CENT, rounding=ROUND_HALF_UP)


def _component(total, *, count, index) -> Decimal:
    """Same deterministic split/rounding-last-residual as nightly posting."""
    total = _q(total)
    if count <= 0 or not 0 <= index < count:
        raise ValidationError("Nightly pricing requires a valid room/night index.")
    base = (total / Decimal(count)).quantize(CENT, rounding=ROUND_DOWN)
    if index == count - 1:
        return total - (base * (count - 1))
    return base


def _night_dates(check_in, check_out):
    return [check_in + timedelta(days=i) for i in range((check_out - check_in).days)]


def _assignment_nights(assignment):
    return _night_dates(assignment.check_in, assignment.check_out)


def _current_qs(booking):
    return BookingRoomNight.objects.filter(booking=booking, is_current=True)


def _has_snapshots(booking) -> bool:
    return _current_qs(booking).exists()


@transaction.atomic
def ensure_room_night_prices(booking, *, actor=None, source=BookingRoomNight.Source.ORIGINAL,
                            source_reference="") -> list[BookingRoomNight]:
    """Create the per-room/night snapshot for a booking if it has none.

    Amounts are derived from the booking's frozen totals and split exactly the
    way ``occupied_night_components`` does today (per night, then across rooms,
    rounding residual on the last room/night).  The result is a faithful
    snapshot of the CURRENT contract, not a re-price.
    """
    booking = Booking.objects.select_for_update().get(pk=booking.pk)
    if _has_snapshots(booking):
        return list(_current_qs(booking).select_related("room", "room_type", "booking_room"))
    assignments = list(
        booking.room_assignments.select_related("room", "room__room_type").order_by("pk")
    )
    if not assignments:
        return []
    nights = _night_dates(booking.check_in, booking.check_out)
    room_count = max(1, int(booking.number_of_rooms or len(assignments)))
    net_total = _q(booking.total_amount) - _q(booking.tax_amount) - _q(booking.fee_amount)
    tax_total = _q(booking.tax_amount)
    fee_total = _q(booking.fee_amount)
    discount_total = _q(booking.discount_amount)
    extra_total = _q(booking.extra_guest_fee_amount)
    rows = []
    for night_index, service_date in enumerate(nights):
        night_net = _component(net_total, count=len(nights), index=night_index)
        night_tax = _component(tax_total, count=len(nights), index=night_index)
        night_fee = _component(fee_total, count=len(nights), index=night_index)
        night_discount = _component(discount_total, count=len(nights), index=night_index)
        night_extra = _component(extra_total, count=len(nights), index=night_index)
        for room_index, assignment in enumerate(assignments):
            share = [
                _component(value, count=room_count, index=room_index)
                for value in (night_net, night_tax, night_fee, night_discount, night_extra)
            ]
            net, tax, fee, discount, extra = share
            # ``base`` is the rental before discount (and before the extra
            # guest supplement), so the historical booking equation holds:
            # net = base - discount + extra.
            base = _q(net + discount - extra)
            rows.append(BookingRoomNight(
                booking=booking,
                booking_room=assignment,
                service_date=service_date,
                room=assignment.room,
                room_type=assignment.room.room_type,
                revision=1,
                is_current=True,
                base_amount=base,
                discount_amount=discount,
                extra_guest_fee=extra,
                net_amount=net,
                tax_amount=tax,
                service_fee_amount=fee,
                total_amount=_q(net + tax + fee),
                currency=booking.currency,
                source=source,
                source_reference=source_reference,
                created_by=actor,
            ))
    BookingRoomNight.objects.bulk_create(rows)
    return list(_current_qs(booking).select_related("room", "room_type", "booking_room"))


def _next_revision(booking_room, service_date) -> int:
    current = BookingRoomNight.objects.filter(
        booking_room=booking_room, service_date=service_date,
    ).aggregate(value=Max("revision"))["value"]
    return int(current or 0) + 1


def _effective_from(booking, assignment=None) -> object:
    """The first night a move may reprice: the current hotel business date.

    A staggered room assignment may start after the booking header, so the
    moved room's own arrival is the earliest night that can be repriced.
    """
    start = assignment.check_in if assignment is not None else booking.check_in
    return max(hotel_today(), start)


def _room_guest_allocation(booking, assignment) -> tuple[int, int]:
    """Resolve the guests who actually belong to the moved room.

    A multi-room booking must not put every guest into the moved room's
    capacity check (or its extra-guest fee).  The per-room occupant register
    is authoritative when the desk has filled it in; otherwise the booking
    party is split deterministically by assignment id, with the remainder on
    the earliest rooms.  Every priced room keeps at least one adult.
    """
    occupants = assignment.occupants.count()
    if occupants:
        # Occupants are people, not an adult/child split.  Preserve the
        # booking's adult/child proportion while never inventing more guests
        # than the room register actually names.
        total_party = max(1, int(booking.adults or 0) + int(booking.children or 0))
        adult_share = int(booking.adults or 0) / total_party
        adults = max(1, min(occupants, int(round(occupants * adult_share))))
        children = max(0, occupants - adults)
        return adults, children

    assignment_ids = list(
        booking.room_assignments.order_by("pk").values_list("pk", flat=True)
    )
    room_count = max(1, len(assignment_ids) or int(booking.number_of_rooms or 1))
    try:
        index = assignment_ids.index(assignment.pk)
    except ValueError:
        index = 0

    def share(total):
        total = max(0, int(total or 0))
        base, remainder = divmod(total, room_count)
        return base + (1 if index < remainder else 0)

    return max(1, share(booking.adults)), share(booking.children)


def _live_quote_for_room(*, room_type, booking, assignment, guest, start=None):
    """Price the moved room using offers/personal discounts current at the move.

    The reprice window is the remaining stay, so an offer that starts today is
    eligible and one that expired before today is not.  ``start`` is the first
    night being charged (the current hotel business date, or the assignment's
    own check-in when that is later).
    """
    start = start or assignment.check_in
    adults, children = _room_guest_allocation(booking, assignment)
    return pricing.calculate_quote(
        room_type=room_type,
        check_in=start,
        check_out=assignment.check_out,
        rooms=1,
        adults=adults,
        children=children,
        settings_obj=None,
        for_staff=True,
        guest=guest,
    )


def _remaining_old_share(booking, assignment, effective) -> Decimal:
    """What the moved room currently costs for the remaining nights.

    Uses durable snapshots when they exist (including a previous cross-type
    move); otherwise allocates the booking's frozen total exactly as nightly
    recognition does for a same-type assignment.
    """
    rows = list(
        BookingRoomNight.objects.filter(
            booking=booking, booking_room=assignment, is_current=True,
            service_date__gte=effective,
        )
    )
    if rows:
        return _q(sum((row.total_amount for row in rows), ZERO))
    assignments = list(booking.room_assignments.order_by("pk"))
    try:
        room_index = next(i for i, row in enumerate(assignments) if row.pk == assignment.pk)
    except StopIteration:
        room_index = 0
    room_count = max(1, int(booking.number_of_rooms or len(assignments) or 1))
    nights = _night_dates(booking.check_in, booking.check_out)
    total = ZERO
    for night_index, service_date in enumerate(nights):
        if service_date < effective or not assignment.check_in <= service_date < assignment.check_out:
            continue
        night_total = _component(_q(booking.total_amount), count=len(nights), index=night_index)
        total += _component(night_total, count=room_count, index=room_index)
    return _q(total)


def _discounted_night_amounts(quote, *, night_index, nights) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """(base, discount, net, tax+fee) for one night of a one-room quote."""
    subtotal = _q(quote.subtotal)
    discount = _q(quote.discount)
    extra = _q(quote.extra_guest_fee)
    tax = _q(quote.tax)
    fee = _q(quote.service_fee)
    base = _component(subtotal, count=nights, index=night_index)
    discount_share = _component(discount, count=nights, index=night_index)
    extra_share = _component(extra, count=nights, index=night_index)
    tax_share = _component(tax, count=nights, index=night_index)
    fee_share = _component(fee, count=nights, index=night_index)
    net = _q(base - discount_share + extra_share)
    return base, discount_share, net, _q(tax_share + fee_share)


def _assignment_for(booking, assignment_id):
    assignment = (
        booking.room_assignments.select_related("room", "room__room_type")
        .filter(pk=assignment_id).first()
    )
    if assignment is None:
        raise ValidationError("Room assignment not found on this booking.")
    return assignment


def _validate_target_room(booking, assignment, room):
    if room.pk == assignment.room_id:
        raise RoomUnavailableError("Choose a different room for this move.")
    if booking.room_assignments.exclude(pk=assignment.pk).filter(room=room).exists():
        raise RoomUnavailableError("This room is already assigned to another room in this booking.")
    if not room.is_active:
        raise RoomUnavailableError(f"Room {room.room_number} has been withdrawn from inventory.")
    if room.status == Room.Status.OCCUPIED:
        raise RoomUnavailableError(f"Room {room.room_number} is occupied.")
    reason = availability.unready_room_reason(room)
    if reason:
        raise RoomUnavailableError(reason)
    if room.room_type_id == assignment.room.room_type_id:
        raise ValidationError({
            "room_id": "This is the same room type. Use the existing same-type room change action."
        })
    conflicts = availability.blocked_room_ids(
        room_type_id=room.room_type_id,
        check_in=assignment.check_in,
        check_out=assignment.check_out,
        exclude_booking_id=booking.pk,
    )
    if room.pk in set(conflicts):
        raise RoomUnavailableError(
            f"Room {room.room_number} is already reserved for overlapping dates."
        )
    return room


def _serialize_night(row) -> dict:
    return {
        "service_date": row.service_date.isoformat(),
        "booking_room_id": row.booking_room_id,
        "room_id": row.room_id,
        "room_number": row.room.room_number if row.room_id else "",
        "room_type_id": row.room_type_id,
        "room_type": row.room_type.name if row.room_type_id else "",
        "base_amount": money(row.base_amount),
        "discount_amount": money(row.discount_amount),
        "net_amount": money(row.net_amount),
        "tax_amount": money(row.tax_amount),
        "service_fee_amount": money(row.service_fee_amount),
        "total_amount": money(row.total_amount),
        "revision": row.revision,
        "is_current": row.is_current,
        "posted": row.posted_transaction_id is not None,
        "source": row.source,
    }


def cross_type_room_options(booking, assignment) -> list[dict]:
    """Available rooms of OTHER types for a cross-type move, with live price.

    "Other" is relative to the assignment's CURRENT type, not the booking
    header: after a cross-type move the guest may move back to the original
    header type, and that option must remain available.
    """
    rooms = (
        Room.objects.filter(is_active=True)
        .exclude(room_type_id=assignment.room.room_type_id)
        .exclude(status=Room.Status.OCCUPIED)
        .select_related("room_type")
        .order_by("room_type__name", "room_number")
    )
    blocked_by_type = {}
    for room_type_id in {room.room_type_id for room in rooms}:
        blocked_by_type[room_type_id] = set(availability.blocked_room_ids(
            room_type_id=room_type_id,
            check_in=assignment.check_in,
            check_out=assignment.check_out,
            exclude_booking_id=booking.pk,
        ))
    occupied_elsewhere = set(
        booking.room_assignments.exclude(pk=assignment.pk).values_list("room_id", flat=True)
    )
    rows = []
    for room in rooms:
        if room.pk in blocked_by_type.get(room.room_type_id, set()):
            continue
        if room.pk in occupied_elsewhere:
            continue
        if availability.unready_room_reason(room):
            continue
        quote = _live_quote_for_room(
            room_type=room.room_type, booking=booking, assignment=assignment,
            guest=booking.guest, start=_effective_from(booking, assignment),
        )
        rows.append({
            "id": room.pk,
            "room_number": room.room_number,
            "floor": room.floor,
            "room_type_id": room.room_type_id,
            "room_type": room.room_type.name,
            "nightly_rate": money(quote.price_per_night),
            "discount": money(quote.discount),
            "discount_source": quote.discount_source,
            "total_for_remaining_nights": money(quote.total),
        })
    return rows


def preview_cross_type_room_change(*, booking, assignment, new_room, actor=None) -> dict:
    """Price only the moved room from today forward; change nothing."""
    booking = Booking.objects.select_related("guest", "room_type").get(pk=booking.pk)
    assignment = _assignment_for(booking, assignment.pk if hasattr(assignment, "pk") else assignment)
    new_room = _validate_target_room(booking, assignment, new_room)
    effective = _effective_from(booking, assignment)
    if effective >= assignment.check_out:
        raise BookingStateError(
            "There are no remaining nights to reprice for this room. Change the room without repricing."
        )
    quote = _live_quote_for_room(
        room_type=new_room.room_type, booking=booking, assignment=assignment,
        guest=booking.guest, start=effective,
    )
    nights = _assignment_nights(assignment)
    remaining_nights = [day for day in nights if day >= effective]
    planned = []
    new_room_total = ZERO
    for index, service_date in enumerate(remaining_nights):
        base, discount, net, tax_fee = _discounted_night_amounts(
            quote, night_index=index, nights=len(remaining_nights)
        )
        total = _q(net + tax_fee)
        new_room_total += total
        planned.append({
            "service_date": service_date.isoformat(),
            "base_amount": money(base),
            "discount_amount": money(discount),
            "net_amount": money(net),
            "tax_amount": money(_component(_q(quote.tax), count=len(remaining_nights), index=index)),
            "service_fee_amount": money(_component(_q(quote.service_fee), count=len(remaining_nights), index=index)),
            "total_amount": money(total),
        })
    old_room_total = _remaining_old_share(booking, assignment, effective)
    difference = _q(new_room_total - old_room_total)
    new_total = _q(_q(booking.total_amount) + difference)
    paid = _q(booking.amount_paid)
    outstanding = max(_q(new_total - paid), ZERO)
    credit = max(_q(paid - new_total), ZERO)
    return {
        "booking_reference": booking.booking_reference,
        "assignment_id": assignment.pk,
        "from_room": assignment.room.room_number,
        "from_room_type": assignment.room.room_type.name,
        "to_room": new_room.room_number,
        "to_room_type": new_room.room_type.name,
        "effective_date": effective.isoformat(),
        "check_out": assignment.check_out.isoformat(),
        "nights_repriced": len(planned),
        "currency": booking.currency,
        "current_booking_total": money(booking.total_amount),
        "moved_room_current_share": money(old_room_total),
        "moved_room_new_total": money(new_room_total),
        "new_booking_total": money(new_total),
        "difference": money(difference),
        "amount_paid": money(paid),
        "outstanding_balance": money(outstanding),
        "credit_balance": money(credit),
        "discount_source": quote.discount_source,
        "discount_amount": money(quote.discount),
        "price_per_night": money(quote.price_per_night),
        "nights": planned,
        "policy": (
            "Only the moved room is repriced, from the current hotel business date to checkout. "
            "Payments are retained; a downgrade overpayment stays as guest credit and is not auto-refunded. "
            "Elapsed/posted nights are never rewritten."
        ),
    }


def _request_fingerprint(assignment, room, reason) -> str:
    import json
    payload = {
        "assignment_id": assignment.pk,
        "room_id": room.pk,
        "reason": str(reason or "").strip(),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _new_reference(booking, assignment, room) -> str:
    digest = hashlib.sha256(
        f"{booking.pk}:{assignment.pk}:{room.pk}:{timezone.now().timestamp()}".encode()
    ).hexdigest()[:16].upper()
    return f"BRC-{timezone.now():%Y%m%d}-{digest}"


def _idempotent_change_result(change: BookingRoomChange) -> dict:
    return {
        "change": change,
        "idempotent": True,
        "preview": (change.metadata or {}).get("preview", {}),
        "nights": [
            _serialize_night(row)
            for row in _current_qs(change.booking).select_related(
                "room", "room_type", "booking_room"
            ).order_by("service_date", "booking_room_id")
        ],
    }


@transaction.atomic
def apply_cross_type_room_change(*, booking, assignment, new_room, staff_user,
                                reason="", request=None, idempotency_key=None) -> dict:
    """Move one assignment to another room type and persist per-night pricing.

    Locks the booking, both room types and both physical rooms in one stable
    order, re-runs the availability checks, writes new current revisions only
    for unposted nights from today forward, updates the booking's pricing
    projection, and records an auditable ``BookingRoomChange``.  Posted nights
    are immutable and never change.  Payments are untouched.
    """
    booking = Booking.objects.select_for_update().select_related("guest", "room_type").get(pk=booking.pk)
    assignment = BookingRoom.objects.select_for_update().select_related("room", "room__room_type").get(
        pk=assignment.pk if hasattr(assignment, "pk") else assignment, booking=booking,
    )
    if booking.status not in (Booking.Status.PENDING, Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN):
        raise BookingStateError("Rooms cannot be changed for a closed booking.")
    if booking.status == Booking.Status.PENDING and (
        not booking.expires_at or booking.expires_at <= timezone.now()
    ):
        raise BookingStateError("This pending booking no longer holds a room.")
    idempotency_key = str(idempotency_key or "").strip() or None
    fingerprint = _request_fingerprint(assignment, new_room, reason)
    if idempotency_key:
        existing = BookingRoomChange.objects.select_for_update().filter(
            idempotency_key=idempotency_key
        ).first()
        if existing is not None:
            if existing.booking_id != booking.pk:
                raise ValidationError({"idempotency_key": "This key was already used for another booking."})
            saved = (existing.metadata or {}).get("request_fingerprint")
            if saved and saved != fingerprint:
                raise ValidationError({
                    "idempotency_key": "This key was already used for a different room change."
                })
            return _idempotent_change_result(existing)

    # Stable lock order across both room types prevents two concurrent moves
    # between the same pair of room types from deadlocking.
    old_type_id = assignment.room.room_type_id
    target_type_id = new_room.room_type_id
    locked_types = {
        row.pk: row
        for row in RoomType.objects.select_for_update().filter(
            pk__in=sorted({old_type_id, target_type_id, booking.room_type_id})
        ).order_by("pk")
    }
    if target_type_id not in locked_types:
        raise RoomUnavailableError("The selected room type no longer exists.")
    new_room = Room.objects.select_for_update().select_related("room_type").get(pk=new_room.pk)
    old_room = Room.objects.select_for_update().get(pk=assignment.room_id)
    new_room = _validate_target_room(booking, assignment, new_room)

    preview = preview_cross_type_room_change(
        booking=booking, assignment=assignment, new_room=new_room, actor=staff_user,
    )
    effective = _effective_from(booking, assignment)
    ensure_room_night_prices(booking, actor=staff_user, source=BookingRoomNight.Source.CROSS_TYPE,
                             source_reference=f"move:{assignment.pk}")
    # Lock the snapshot rows while they are superseded/replaced.
    existing_rows = list(
        BookingRoomNight.objects.select_for_update().filter(
            booking=booking, booking_room=assignment, is_current=True,
        ).order_by("service_date", "pk")
    )
    posted_nights = {row.service_date for row in existing_rows if row.posted_transaction_id}
    if any(day in posted_nights for day in _assignment_nights(assignment) if day >= effective):
        raise BookingStateError(
            "One or more remaining nights has already been posted to the guest ledger. "
            "Use a controlled finance adjustment instead of rewriting a posted night."
        )

    # Re-price only the moved assignment from the current business date.
    quote = _live_quote_for_room(
        room_type=new_room.room_type, booking=booking, assignment=assignment,
        guest=booking.guest, start=effective,
    )
    nights = _assignment_nights(assignment)
    remaining_nights = [day for day in nights if day >= effective]
    new_rows = []
    revised = 0
    for index, service_date in enumerate(remaining_nights):
        base, discount, net, tax_fee = _discounted_night_amounts(
            quote, night_index=index, nights=len(remaining_nights),
        )
        tax_share = _component(_q(quote.tax), count=len(remaining_nights), index=index)
        fee_share = _component(_q(quote.service_fee), count=len(remaining_nights), index=index)
        revision = _next_revision(assignment, service_date)
        BookingRoomNight.objects.filter(
            booking=booking, booking_room=assignment,
            service_date=service_date, is_current=True,
        ).update(is_current=False, updated_at=timezone.now())
        new_rows.append(BookingRoomNight(
            booking=booking,
            booking_room=assignment,
            service_date=service_date,
            room=new_room,
            room_type=new_room.room_type,
            revision=revision,
            is_current=True,
            base_amount=base,
            discount_amount=discount,
            extra_guest_fee=_component(_q(quote.extra_guest_fee), count=len(remaining_nights), index=index),
            net_amount=net,
            tax_amount=tax_share,
            service_fee_amount=fee_share,
            total_amount=_q(net + tax_share + fee_share),
            currency=booking.currency,
            source=BookingRoomNight.Source.CROSS_TYPE,
            source_reference=f"{booking.booking_reference}:{assignment.pk}",
            created_by=staff_user,
        ))
        revised += 1
    BookingRoomNight.objects.bulk_create(new_rows)

    # Move the physical assignment and operational stay history exactly as a
    # same-type move does, but keep the booking's other room-night rows intact.
    old_room_type_name = assignment.room.room_type.name
    assignment.room = new_room
    assignment.save(update_fields=["room", "updated_at"])
    if assignment.checked_in_at is not None and booking.status == Booking.Status.CHECKED_IN:
        from apps.stays.models import Stay, StayEvent, StayRoom
        new_room.status = Room.Status.OCCUPIED
        new_room.save(update_fields=["status", "updated_at"])
        stay = Stay.objects.select_for_update().filter(
            booking=booking, status=Stay.Status.IN_HOUSE
        ).first()
        if stay is not None:
            moved_at = timezone.now()
            StayRoom.objects.filter(
                stay=stay, booking_room=assignment, released_at__isnull=True
            ).update(
                released_at=moved_at, actual_check_out_at=moved_at, updated_at=moved_at,
            )
            StayRoom.objects.create(
                stay=stay, booking_room=assignment, room=new_room,
                assigned_at=moved_at, actual_check_in_at=moved_at,
                assigned_by=staff_user, assignment_reason=reason[:255],
            )
            StayEvent.objects.create(
                stay=stay, type=StayEvent.Type.ROOM_ASSIGNED, actor=staff_user,
                occurred_at=moved_at, details={
                    "previous_room": old_room.room_number,
                    "room_number": new_room.room_number,
                    "reason": reason,
                    "booking_room_id": assignment.pk,
                    "cross_room_type": True,
                },
            )
        still_occupied = BookingRoom.objects.filter(
            room=old_room, checked_in_at__isnull=False, booking__status=Booking.Status.CHECKED_IN,
        ).exclude(pk=assignment.pk).exists() or StayRoom.objects.filter(
            room=old_room, released_at__isnull=True, stay__status=Stay.Status.IN_HOUSE,
        ).exclude(booking_room=assignment).exists()
        if not still_occupied:
            if old_room.status == Room.Status.OCCUPIED:
                old_room.status = Room.Status.AVAILABLE
            old_room.housekeeping_status = Room.HousekeepingStatus.DIRTY
            old_room.save(update_fields=["status", "housekeeping_status", "updated_at"])

    # Recompute the booking projection FROM the durable night rows so the
    # header, receipts and nightly ledger all agree.  Nights that were already
    # posted keep their frozen amounts; only the moved room's future nights
    # changed, and the other rooms' rows were snapshotted unchanged.
    current_rows = list(
        _current_qs(booking).select_related("booking_room", "room")
    )
    new_total = _q(sum((row.total_amount for row in current_rows), ZERO))
    new_net = _q(sum((row.net_amount for row in current_rows), ZERO))
    new_tax = _q(sum((row.tax_amount for row in current_rows), ZERO))
    new_fee = _q(sum((row.service_fee_amount for row in current_rows), ZERO))
    new_discount = _q(sum((row.discount_amount for row in current_rows), ZERO))
    new_base = _q(sum((row.base_amount for row in current_rows), ZERO))
    previous_total = _q(booking.total_amount)
    if assignment.checked_in_at is not None and booking.status == Booking.Status.CHECKED_IN:
        # The guest is physically in the target room now.
        new_room.status = Room.Status.OCCUPIED
        new_room.save(update_fields=["status", "updated_at"])
    booking.subtotal = new_base
    booking.discount_amount = new_discount
    booking.extra_guest_fee_amount = _q(sum((row.extra_guest_fee for row in current_rows), ZERO))
    booking.tax_amount = new_tax
    booking.fee_amount = new_fee
    booking.total_amount = new_total
    booking.save(update_fields=[
        "subtotal", "discount_amount", "extra_guest_fee_amount", "tax_amount",
        "fee_amount", "total_amount", "updated_at",
    ])

    from apps.finance.services.guest_receivables_service import booking_balance_detail
    balance = booking_balance_detail(booking=booking)
    # Guest-credit presentation: a downgrade leaves the retained payment in
    # excess of the repriced contract.  Report that excess directly from the
    # booking projection as well as through the folio-aware balance service;
    # it is NOT an automatic refund and never creates a refund row.
    contract_credit = max(_q(_q(booking.amount_paid) - new_total), ZERO)
    reported_credit = max(_q(balance["credit_balance"]), contract_credit)
    try:
        with transaction.atomic():
            change = BookingRoomChange.objects.create(
                reference=_new_reference(booking, assignment, new_room),
                idempotency_key=idempotency_key,
                booking=booking,
                booking_room=assignment,
                from_room=old_room,
                to_room=new_room,
                from_room_type_id=old_type_id,
                to_room_type_id=new_room.room_type_id,
                effective_date=effective,
                nights_repriced=revised,
                old_total=previous_total,
                new_total=new_total,
                difference=_q(new_total - previous_total),
                amount_paid=_q(booking.amount_paid),
                outstanding_balance=_q(balance["outstanding"]),
                credit_balance=reported_credit,
                currency=booking.currency,
                discount_source=quote.discount_source,
                discount_amount=_q(quote.discount),
                reason=reason[:255],
                metadata={
                    "preview": preview,
                    "request_fingerprint": fingerprint,
                    "policy": "current_business_date_moved_room_only_payments_retained_credit_not_auto_refunded",
                },
                processed_by=staff_user,
            )
    except IntegrityError:
        if not idempotency_key:
            raise
        existing = BookingRoomChange.objects.select_related(
            "booking", "from_room", "to_room", "from_room_type", "to_room_type", "processed_by"
        ).get(idempotency_key=idempotency_key)
        saved = (existing.metadata or {}).get("request_fingerprint")
        if saved and saved != fingerprint:
            raise ValidationError({
                "idempotency_key": "This key was already used for a different room change."
            })
        return _idempotent_change_result(existing)
    log_action(
        actor=staff_user,
        action="BOOKING_ROOM_TYPE_CHANGED",
        instance=booking,
        changes={
            "room": [old_room.room_number, new_room.room_number],
            "room_type": [old_room_type_name, new_room.room_type.name],
            "total_amount": [str(previous_total), str(new_total)],
        },
        metadata={
            "reference": booking.booking_reference,
            "room_change_reference": change.reference,
            "assignment_id": assignment.pk,
            "effective_date": effective.isoformat(),
            "nights_repriced": revised,
            "old_total": str(previous_total),
            "new_total": str(new_total),
            "amount_paid": str(booking.amount_paid),
            "outstanding_balance": balance["outstanding"],
            "credit_balance": str(reported_credit),
            "discount_source": quote.discount_source,
            "reason": reason,
        },
        request=request,
        summary=(
            f"Booking {booking.booking_reference}: room {old_room.room_number} "
            f"→ {new_room.room_number} ({new_room.room_type.name})"
        ),
    )
    return {
        "change": change,
        "idempotent": False,
        "preview": preview,
        "nights": [
            _serialize_night(row) for row in _current_qs(booking).select_related("room", "room_type", "booking_room")
            .order_by("service_date", "booking_room_id")
        ],
    }


def room_night_payload(booking) -> list[dict]:
    return [
        _serialize_night(row)
        for row in _current_qs(booking).select_related("room", "room_type", "booking_room")
        .order_by("service_date", "booking_room_id")
    ]


def _latest_room_rate(assignment) -> Decimal:
    """Current agreed nightly base for one assignment (snapshot or header)."""
    row = (
        BookingRoomNight.objects.filter(booking_room=assignment, is_current=True)
        .order_by("-service_date", "-revision")
        .first()
    )
    if row is not None:
        return _q(row.base_amount)
    return _q(assignment.booking.price_per_night)


def extension_room_rates(booking) -> list[dict]:
    """Per-assignment extension rates for a (possibly mixed-type) stay.

    A stay without durable snapshots uses the agreed ``Booking.price_per_night``
    for every room, preserving the historical extension contract exactly.  A
    stay that has per-room pricing (created by a cross-type move) uses each
    assignment's latest current snapshot, so adding a night never re-prices an
    existing night or forces a suite down to the original room rate.
    """
    snapshots_exist = _has_snapshots(booking)
    rates = []
    for assignment in booking.room_assignments.select_related("room", "room__room_type").order_by("pk"):
        rates.append({
            "booking_room_id": assignment.pk,
            "room_number": assignment.room.room_number,
            "room_type": assignment.room.room_type.name,
            "nightly_rate": _latest_room_rate(assignment),
            "uses_snapshot": snapshots_exist,
        })
    return rates


@transaction.atomic
def append_extension_nights(booking, *, previous_check_out, new_check_out, actor=None,
                           source_reference="") -> list[BookingRoomNight]:
    """Create per-room/night rows for an extension that was just confirmed.

    The extension service uses the same per-room rates returned here, so the
    durable snapshot and the amount charged agree exactly.  A booking without
    snapshots stays on the legacy booking-level path (no rows are invented).
    """
    if not _has_snapshots(booking):
        return []
    if new_check_out <= previous_check_out:
        return []
    created = []
    nights = _night_dates(previous_check_out, new_check_out)
    for assignment in booking.room_assignments.select_related("room", "room__room_type").order_by("pk"):
        rate = _latest_room_rate(assignment)
        for service_date in nights:
            revision = _next_revision(assignment, service_date)
            BookingRoomNight.objects.filter(
                booking=booking, booking_room=assignment,
                service_date=service_date, is_current=True,
            ).update(is_current=False, updated_at=timezone.now())
            created.append(BookingRoomNight(
                booking=booking,
                booking_room=assignment,
                service_date=service_date,
                room=assignment.room,
                room_type=assignment.room.room_type,
                revision=revision,
                is_current=True,
                base_amount=rate,
                discount_amount=ZERO,
                extra_guest_fee=ZERO,
                net_amount=rate,
                tax_amount=ZERO,
                service_fee_amount=ZERO,
                total_amount=rate,
                currency=booking.currency,
                source=BookingRoomNight.Source.EXTENSION,
                source_reference=source_reference,
                created_by=actor,
            ))
    BookingRoomNight.objects.bulk_create(created)
    return created


@transaction.atomic
def rebuild_current_nights(booking, *, actor=None, source=BookingRoomNight.Source.MODIFIED,
                           source_reference="") -> list[BookingRoomNight]:
    """Re-snapshot a booking after a whole-stay date/room change.

    Only safe while no snapshot night has been posted.  The caller must check
    that invariant (a checked-in/posted stay goes through the explicit finance
    adjustment path instead of silently rewriting revenue).
    """
    booking = Booking.objects.select_for_update().get(pk=booking.pk)
    if not _has_snapshots(booking):
        return []
    if BookingRoomNight.objects.filter(booking=booking, posted_transaction__isnull=False).exists():
        raise BookingStateError(
            "This stay has posted accommodation nights, so its pricing cannot be rebuilt. "
            "Use a controlled finance adjustment."
        )
    BookingRoomNight.objects.filter(booking=booking).delete()
    return ensure_room_night_prices(
        booking, actor=actor, source=source, source_reference=source_reference,
    )


def sync_same_type_assignment(assignment, *, new_room, actor=None):
    """Keep future per-night rows pointing at the new physical room.

    Price does not change for a same-type move.  Elapsed rows are evidence and
    keep their historical room; future/unposted rows follow the assignment.
    """
    BookingRoomNight.objects.filter(
        booking_room=assignment, is_current=True,
        service_date__gte=hotel_today(),
        posted_transaction__isnull=True,
    ).update(room=new_room, room_type=new_room.room_type, updated_at=timezone.now())
