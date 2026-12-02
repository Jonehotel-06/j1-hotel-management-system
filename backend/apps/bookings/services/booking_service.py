# apps/bookings/services/booking_service.py
"""Booking business operations.

All multi-step, integrity-sensitive operations live here — views stay thin.
Every state change is audited; every public notification is emitted here.
"""
import logging
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, F, Prefetch, Q
from django.utils import timezone

from apps.audit.services import log_action
from apps.core.emails import queue_email
from apps.core.exceptions import (
    BookingExpiredError,
    BookingStateError,
    CancellationNotAllowedError,
    InvalidDatesError,
    OutstandingBalanceError,
    RoomUnavailableError,
)
from apps.core.utils import combine_hotel_datetime, generate_booking_reference, hotel_today
from apps.hotel.models import HotelSettings
from apps.notifications.services import notify_staff, notify_users
from apps.offers import services as offer_services
from apps.rooms.models import Room, RoomType, RoomTypeImage

from ..models import Booking, BookingRoom, Guest, RoomOccupant
from . import availability, pricing
from .pricing import calculate_quote

logger = logging.getLogger("apps")

GUEST_BOOKING_LINK = "/my-bookings.html"
STAFF_BOOKING_LINK = "/dashboard/booking-details.html"

# Staff are warned this many minutes before a checked-in guest's scheduled
# checkout time (spec: 30-minute checkout warning).
CHECKOUT_WARNING_MINUTES = 30


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------
def resolve_room_type(value, *, active_only=True, queryset=None):
    qs = queryset or RoomType.objects.all()
    if active_only:
        qs = qs.filter(is_active=True)
    obj = qs.filter(slug=str(value)).first()
    if obj is None and str(value).isdigit():
        obj = qs.filter(pk=int(value)).first()
    return obj


def get_booking_by_reference_or_id(lookup):
    booking = Booking.objects.filter(booking_reference=lookup).first()
    if booking is None and str(lookup).isdigit():
        booking = Booking.objects.filter(pk=int(lookup)).first()
    return booking


def guest_booking_link(booking, token=None):
    """Absolute self-service link for the guest.

    Used in emails, so it must be a full URL (a relative path is dead in an
    email client).

    Two credentials can appear in the link:

    * ``token`` — the raw 256-bit session token, available only on the instance
      right after creation. The browser stores it and every later call presents
      it as a header.
    * ``access`` — always present. A signed, expiring value bound to this
      booking reference (see ``access_links``). The page exchanges it for a
      normal guest token, which is what lets a guest open the emailed link on a
      phone or after clearing site data and still pay. Without it, an emailed
      link is useless on any device but the one that created the booking.
    """
    from django.conf import settings

    from ..access_links import issue_access_link_token

    link = f"{settings.FRONTEND_URL}{GUEST_BOOKING_LINK}?ref={booking.booking_reference}"
    token = token or getattr(booking, "guest_access_token", None)
    params = []
    if token:
        params.append(f"token={token}")
    try:
        params.append(f"access={issue_access_link_token(booking)}")
    except Exception:  # pragma: no cover - a broken SECRET_KEY must not block an email
        logger.exception("Could not sign a guest access link for %s", booking.booking_reference)
    return link + (("&" + "&".join(params)) if params else "")


def staff_booking_link(booking):
    return f"{STAFF_BOOKING_LINK}?ref={booking.booking_reference}"


def _unique_booking_reference():
    for _ in range(10):
        reference = generate_booking_reference()
        if not Booking.objects.filter(booking_reference=reference).exists():
            return reference
    raise RuntimeError("Could not allocate a unique booking reference.")


def refresh_expired_pending(booking):
    """Lazily flip an expired PENDING booking and release its hold."""
    if booking.is_expired_pending:
        expire_pending_booking(booking)
        booking.refresh_from_db()
    return booking


# ---------------------------------------------------------------------------
# Availability search (public)
# ---------------------------------------------------------------------------
def search_availability(*, check_in, check_out, guests=1, rooms=1, room_type_value=None, request=None):
    from apps.rooms.serializers import RoomTypeListSerializer

    settings_obj = HotelSettings.get_settings()
    types_qs = (
        RoomType.objects.filter(is_active=True)
        .prefetch_related("amenities", Prefetch("images", queryset=RoomTypeImage.objects.filter(is_active=True)))
        .order_by("display_order", "name")
    )
    if room_type_value:
        selected = resolve_room_type(room_type_value, queryset=types_qs)
        types_qs = types_qs.filter(pk=selected.pk) if selected else types_qs.none()

    if guests and guests > rooms * 12:  # hard sanity cap on abuse
        from apps.core.exceptions import CapacityExceededError

        raise CapacityExceededError("Guest count is too large for the requested rooms.")

    # Materialise the catalog once so its amenities/images use the queryset's
    # prefetch cache. Availability and public-offer candidates are then batched
    # across the same stable list instead of adding work per room type.
    room_types = list(types_qs)
    now = timezone.now()
    available_counts = availability.available_room_counts(
        room_type_ids=[room_type.pk for room_type in room_types],
        check_in=check_in,
        check_out=check_out,
        now=now,
    )
    offer_candidates = offer_services.public_offer_candidates_for_room_types(
        room_types=room_types,
        check_in=check_in,
        check_out=check_out,
        nights=(check_out - check_in).days,
    )

    results = []
    for room_type in room_types:
        available_count = available_counts.get(room_type.pk, 0)
        capacity_error = None
        pricing = None
        bookable = False
        try:
            quote = calculate_quote(
                room_type=room_type, check_in=check_in, check_out=check_out,
                rooms=rooms, adults=guests, children=0, settings_obj=settings_obj,
                offer_candidates=offer_candidates.get(room_type.pk, ()),
            )
            pricing = quote.to_api_dict()
            bookable = available_count >= rooms
        except InvalidDatesError:
            raise
        except Exception as exc:  # capacity overflow → report but keep other types
            capacity_error = str(getattr(exc, "detail", exc))

        results.append(
            {
                "room_type": RoomTypeListSerializer(room_type, context={"request": request}).data,
                "available_rooms": available_count,
                "requested_rooms": rooms,
                "max_guests_per_room": room_type.max_guests,
                "extra_guest_allowed": room_type.extra_guest_allowed,
                "bookable": bookable and capacity_error is None,
                "pricing": pricing,
                "message": capacity_error
                or (None if bookable else "Not enough rooms available for these dates."),
            }
        )
    return results


# ---------------------------------------------------------------------------
# Guest records
# ---------------------------------------------------------------------------
def upsert_guest(*, user=None, guest_data=None, guest_id=None) -> Guest:
    """Find-or-create the Guest record used for a booking.

    Logged-in guests reuse their profile-linked record; contact details sent
    with the booking may update it. Staff-supplied data (no user account)
    matches an existing standalone record by email. An explicit ``guest_id``
    (returning-guest selection at Reception) always wins: that exact record
    is reused and never duplicated, so two different guests can never be
    silently merged by an email match.
    """
    data = guest_data or {}
    email_lookup = str(data.get("email") or "").strip()
    if guest_id:
        guest = Guest.objects.select_for_update().filter(pk=guest_id).first()
        if guest is None:
            from django.core.exceptions import ValidationError as DjangoValidationError

            raise DjangoValidationError({"guest_id": ["Unknown guest."]})
    elif user is not None:
        guest = getattr(user, "guest_profile", None)
    else:
        guest = Guest.objects.filter(
            email__iexact=email_lookup, user__isnull=True
        ).first() if email_lookup else None

    def _clean_str(val):
        return str(val).strip() if val is not None else ""

    raw_phone = _clean_str(data.get("phone") or (user.phone if user else ""))
    if len(raw_phone) > 20:
        compact_phone = "".join(ch for ch in raw_phone if not ch.isspace())
        if len(compact_phone) <= 20:
            raw_phone = compact_phone
        else:
            from django.core.exceptions import ValidationError as DjangoValidationError

            raise DjangoValidationError({"phone": ["Phone number must be 20 characters or fewer."]})

    first_name = _clean_str(data.get("first_name") or (user.first_name if user else ""))
    last_name = _clean_str(data.get("last_name") or (user.last_name if user else ""))
    email_val = _clean_str(data.get("email") or (user.email if user else "")).lower()

    field_errors = {}
    if len(first_name) > 100:
        field_errors["first_name"] = ["First name must be 100 characters or fewer."]
    if len(last_name) > 100:
        field_errors["last_name"] = ["Last name must be 100 characters or fewer."]
    if len(email_val) > 254:
        field_errors["email"] = ["Email address must be 254 characters or fewer."]
    if field_errors:
        from django.core.exceptions import ValidationError as DjangoValidationError

        raise DjangoValidationError(field_errors)

    values = {
        "first_name": first_name,
        "last_name": last_name,
        "email": email_val,
        "phone": raw_phone,
        "address": _clean_str(data.get("address", ""))[:255],
        "city": _clean_str(data.get("city", ""))[:100],
        "state": _clean_str(data.get("state", ""))[:100],
        "country": (_clean_str(data.get("country")) or "Nigeria")[:100],
        "identification_type": _clean_str(data.get("identification_type", ""))[:30],
        "identification_number": _clean_str(data.get("identification_number", ""))[:64],
        "special_requests": _clean_str(data.get("special_requests", "")),
    }
    if guest is None:
        guest = Guest(user=user)
        # A brand new record fills every field.
        for field_name, value in values.items():
            setattr(guest, field_name, value)
        guest.save()
        return guest

    changed = False
    for field_name, value in values.items():
        if value not in (None, "") and getattr(guest, field_name) != value:
            setattr(guest, field_name, value)
            changed = True
    if user is not None and guest.user_id is None:
        guest.user = user
        changed = True
    if changed:
        guest.save()
    return guest


# ---------------------------------------------------------------------------
# Exact physical room resolution (Issue 1)
# ---------------------------------------------------------------------------
# Sources for which an explicitly selected physical room is a hard promise.
# For these the backend must REJECT the booking when the chosen room cannot be
# honoured — it must never fall back to another room, because the receptionist
# has already told the guest which room they are getting.
EXACT_ROOM_GUARANTEED_SOURCES = (Booking.Source.WALK_IN, Booking.Source.PHONE)


def _resolve_exact_room(*, room_id, room_type, source, is_staff) -> Room:
    """Resolve and validate an explicitly requested physical room.

    Returns the room, or raises :class:`RoomUnavailableError` with a reason the
    desk can act on. The checks are deliberately ordered so the message names
    the REAL problem (wrong type / out of service / housekeeping / occupied /
    already reserved) instead of a generic "not available".

    For staff walk-in and phone bookings every refusal is terminal: no
    substitution is attempted anywhere in this module for those sources.
    """
    room = Room.objects.filter(pk=room_id).first()
    if room is None:
        raise RoomUnavailableError(
            "The selected physical room no longer exists. Please choose another room."
        )
    if not room.is_active:
        raise RoomUnavailableError(
            f"Room {room.room_number} has been withdrawn from inventory and cannot be booked."
        )
    if room.room_type_id != room_type.pk:
        raise RoomUnavailableError(
            f"Room {room.room_number} is a {room.room_type.name}, not the selected "
            f"{room_type.name}. Choose a room of the selected room type."
        )
    # ONE authoritative readiness rule (active + not in an operational outage +
    # released CLEAN by housekeeping) — see availability.room_readiness_q().
    readiness_reason = availability.unready_room_reason(room)
    if readiness_reason:
        raise RoomUnavailableError(readiness_reason)
    # Availability is determined solely by date-range overlap via the
    # authoritative availability engine (availability.blocked_room_ids), not
    # by the room's current operational status. A room marked OCCUPIED for a
    # current stay (e.g. Nov 8-10) must remain reservable for a non-overlapping
    # future stay (e.g. Nov 12-14). The OCCUPIED flag indicates physical
    # presence, not a permanent booking block; overlap validation handles
    # genuine conflicts.
    return room


def _assert_rooms_still_free(*, rooms, check_in, check_out, exclude_booking_id=None):
    """Final overlap guard, executed inside the booking transaction.

    ``available_rooms_queryset`` is the allocation source of truth, but it is
    evaluated before the booking row exists. This re-check runs immediately
    before the assignment rows are written and refuses to create a
    double-booking even if a concurrent request slipped past the room-type lock
    (for example on a backend where SELECT ... FOR UPDATE is not enforced).
    """
    if not rooms:
        return
    conflicts = set(
        availability.blocked_room_ids(
            room_type_id=rooms[0].room_type_id,
            check_in=check_in,
            check_out=check_out,
            exclude_booking_id=exclude_booking_id,
        )
    )
    clashing = [room for room in rooms if room.pk in conflicts]
    if clashing:
        numbers = ", ".join(sorted(room.room_number for room in clashing))
        raise RoomUnavailableError(
            f"Room(s) {numbers} were reserved by another booking while this one was "
            "being created. Please choose another room."
        )


# ---------------------------------------------------------------------------
# Booking creation (public guests + staff manual bookings)
# ---------------------------------------------------------------------------
@transaction.atomic
def create_booking(*, room_type_value, check_in, check_out, rooms, adults, children,
                   offer_code=None, special_requests="", internal_notes="", user=None,
                   guest_data=None, source=Booking.Source.WEBSITE, require_payment=True,
                   actor=None, request=None, room_id=None, idempotency_key=None,
                   room_guests=None, guest_id=None) -> Booking:
    """Create a reservation.

    ``room_id`` requests one EXACT physical room ("Book this room — Room 203").
    The backend never trusts it blindly: the room must belong to the requested
    room type, be in service and be free for the stay. Staff walk-in and phone
    selections are never substituted; public bookings retain their existing
    disclosed substitution policy.

    ``room_guests`` optionally records who is staying in the additional rooms
    (``[{email, full_name?, phone?, room_index?}]``). The booking contact is
    the guest of the first room; an entry without ``room_index`` fills the next
    free room in order.
    """
    is_staff = bool(actor and actor.is_staff_member)
    settings_obj = HotelSettings.get_settings()

    candidate = resolve_room_type(room_type_value, active_only=not is_staff)
    if candidate is None:
        from rest_framework.exceptions import NotFound

        raise NotFound("Room type not found.")
    # Lock the room type row: all bookings for the same type serialize here,
    # which makes the availability re-check below race-free.
    room_type = RoomType.objects.select_for_update().get(pk=candidate.pk)

    if rooms < 1:
        raise InvalidDatesError("At least one room must be requested.")

    # The guest row is resolved BEFORE pricing: a personal (per-guest) discount
    # is part of the authoritative price, so the pricing engine must know who
    # is booking. Everything here runs inside the same atomic block, so an
    # unsuccessful booking never leaves a stray guest behind.
    guest = upsert_guest(user=user, guest_data=guest_data, guest_id=guest_id)

    # A submitted email alone does not establish ownership of a guest record.
    # Staff can select guests; public customers must authenticate to use a
    # personal rate. Public promotions remain available to everyone.
    pricing_guest = guest if is_staff or (user is not None and guest.user_id == user.pk) else None
    quote = calculate_quote(
        room_type=room_type, check_in=check_in, check_out=check_out, rooms=rooms,
        adults=adults, children=children, offer_code=offer_code,
        settings_obj=settings_obj, for_staff=is_staff, guest=pricing_guest,
    )

    # Re-verify inventory INSIDE the lock; this check is authoritative —
    # an earlier availability search is never trusted at creation time.
    free_rooms = list(
        availability.available_rooms_queryset(
            room_type=room_type, check_in=check_in, check_out=check_out, for_update=True
        )
    )
    substitution = None

    # --- Exact physical room requested ("Book this room") -------------------
    # An explicitly chosen physical room is a promise made to the guest at the
    # desk. It is resolved, validated and pinned to the FRONT of the allocation
    # list *before* the generic "take the first N free rooms" step runs, so the
    # requested room can never be dropped or displaced by another room.
    requested_room = None
    if room_id:
        requested_room = _resolve_exact_room(
            room_id=room_id,
            room_type=room_type,
            source=source,
            is_staff=is_staff,
        )
        if any(room.pk == requested_room.pk for room in free_rooms):
            # Happy path: the exact room that was selected is still free.
            free_rooms = [requested_room] + [r for r in free_rooms if r.pk != requested_room.pk]
        else:
            if is_staff and source in (Booking.Source.WALK_IN, Booking.Source.PHONE):
                raise RoomUnavailableError(
                    f"Room {requested_room.room_number} is no longer available for the selected dates. "
                    "Choose another physical room; no substitute was assigned."
                )
            substitute = availability.find_substitute_room(
                room_type=room_type,
                check_in=check_in,
                check_out=check_out,
                guests=int(adults or 1) + int(children or 0),
                exclude_room_ids=[requested_room.pk],
            )
            if substitute is None:
                raise RoomUnavailableError(
                    f"Room {requested_room.room_number} is no longer available for your "
                    f"selected dates and no equivalent room of the same type could be "
                    f"held. Please choose different dates or another room type."
                )
            if substitute["price_changed"]:
                # Never change what the guest owes without their consent.
                raise RoomUnavailableError(
                    f"Room {requested_room.room_number} is no longer available for your "
                    f"selected dates. Please choose another room."
                )
            alt_type = substitute["room_type"]
            if alt_type.pk != room_type.pk:
                # Cross-type relocation (identical nightly rate) — re-lock the
                # new type and re-price so the snapshot stays consistent.
                room_type = RoomType.objects.select_for_update().get(pk=alt_type.pk)
                quote = calculate_quote(
                    room_type=room_type, check_in=check_in, check_out=check_out, rooms=rooms,
                    adults=adults, children=children, offer_code=offer_code,
                    settings_obj=settings_obj, for_staff=is_staff, guest=pricing_guest,
                )
            free_rooms = [substitute["room"]] + [
                r for r in free_rooms if r.pk != substitute["room"].pk
            ]
            substitution = {
                "requested_room_id": requested_room.pk,
                "requested_room_number": requested_room.room_number,
                "assigned_room_id": substitute["room"].pk,
                "assigned_room_number": substitute["room"].room_number,
                "room_type": room_type.name,
                "room_type_id": room_type.pk,
                "price_changed": False,
                "reason": substitute["reason"],
            }

    chosen_rooms = free_rooms[:rooms]
    if len(chosen_rooms) < rooms:
        remaining = availability.available_room_count(
            room_type=room_type, check_in=check_in, check_out=check_out
        )
        raise RoomUnavailableError(
            f"Only {remaining} room(s) of this type remain for the selected dates."
        )
    free_rooms = chosen_rooms

    pending = require_payment
    booking = Booking.objects.create(
        booking_reference=_unique_booking_reference(),
        idempotency_key=idempotency_key,
        guest=guest,
        room_type=room_type,
        check_in=check_in,
        check_out=check_out,
        number_of_rooms=rooms,
        adults=adults,
        children=children,
        currency=quote.currency,
        price_per_night=quote.price_per_night,
        subtotal=quote.subtotal,
        discount_amount=quote.discount,
        extra_guest_fee_amount=quote.extra_guest_fee,
        tax_amount=quote.tax,
        fee_amount=quote.service_fee,
        total_amount=quote.total,
        required_payment=quote.required_payment if require_payment else 0,
        offer=quote.offer,
        status=Booking.Status.PENDING if pending else Booking.Status.CONFIRMED,
        source=source,
        special_requests=special_requests or "",
        internal_notes=internal_notes or "",
        expires_at=(
            timezone.now() + timedelta(minutes=settings_obj.pending_booking_minutes)
            if pending
            else None
        ),
        created_by=actor if is_staff or (user and user.is_staff_member) else None,
    )
    # The raw token is returned only once to the guest; only its digest is stored.
    booking.guest_access_token = booking.issue_guest_access_token()
    # Last line of defence against a double-booking: re-check every room we are
    # about to write is still unblocked for [check_in, check_out). A clash here
    # rolls the whole booking back — a partially saved reservation is never left
    # behind.
    _assert_rooms_still_free(
        rooms=free_rooms, check_in=check_in, check_out=check_out,
        exclude_booking_id=booking.pk,
    )
    BookingRoom.objects.bulk_create(
        [
            BookingRoom(booking=booking, room=room, check_in=check_in, check_out=check_out)
            for room in free_rooms
        ]
    )
    if room_guests:
        assignments = list(booking.room_assignments.select_related("room").order_by("room__room_number"))
        attach_room_guests(
            booking=booking,
            rooms_payload=_map_room_guests_to_assignments(room_guests, assignments),
            actor=actor or user,
            request=request,
        )
    # Immutable snapshot of a personal discount that was applied. Written once,
    # never re-read from the GuestDiscount row, so deactivating or editing the
    # discount later can never change this booking's historical amounts.
    if quote.guest_discount is not None and quote.discount > 0:
        from apps.offers.models import GuestDiscountApplication

        GuestDiscountApplication.objects.create(
            booking=booking,
            guest_discount=quote.guest_discount,
            guest=guest,
            discount_type=quote.guest_discount.discount_type,
            discount_value=quote.guest_discount.discount_value,
            amount=quote.discount,
            currency=booking.currency,
            reason=quote.guest_discount.reason,
        )

    # Transient (not persisted) hand-off to the API layer: when the exact room
    # the guest picked could not be held, callers MUST surface this to them.
    booking.room_substitution = substitution

    log_action(
        actor=actor or user,
        action="BOOKING_CREATED",
        instance=booking,
        metadata={
            "reference": booking.booking_reference,
            "source": booking.source,
            "total": str(booking.total_amount),
            "rooms": [r.room_number for r in free_rooms],
            # Audit evidence that the desk pinned an EXACT physical room: the
            # promise made to the guest, and the room the system actually wrote.
            **({
                "exact_room_selected": {
                    "requested_room_id": requested_room.pk,
                    "requested_room_number": requested_room.room_number,
                    "assigned_room_id": requested_room.pk,
                    "assigned_room_number": requested_room.room_number,
                    "honoured": free_rooms[0].pk == requested_room.pk,
                }
            } if requested_room is not None else {}),
            **({
                "room_substitution": {
                    "requested": substitution["requested_room_number"],
                    "assigned": substitution["assigned_room_number"],
                    "reason": substitution["reason"],
                }
            } if substitution else {}),
        },
        request=request,
        summary=f"Booking {booking.booking_reference} created ({booking.source})",
    )

    guest_name = booking.guest.full_name
    notify_staff(
        type="BOOKING_CREATED",
        title=f"New booking {booking.booking_reference}",
        message=(
            f"{guest_name} booked {booking.number_of_rooms} × {room_type.name}, "
            f"{booking.check_in} → {booking.check_out} ({booking.nights} night(s))."
        ),
        link=staff_booking_link(booking),
    )
    if booking.guest.user_id:
        notify_users(
            [booking.guest.user],
            type="BOOKING_CREATED",
            title=f"Booking {booking.booking_reference} created",
            message="Your reservation was created and is awaiting payment."
            if pending
            else "Your reservation is confirmed.",
            link=guest_booking_link(booking),
        )

    # Emails are delivered strictly AFTER the booking transaction commits
    # (queue_email uses transaction.on_commit) and are sent SYNCHRONOUSLY in
    # this same request — no Celery, no Redis, no worker. A rolled-back
    # booking sends nothing.
    # The email is a non-critical post-creation side effect: a render or
    # queueing failure must never roll back (or misreport) a booking that
    # has already been validated and written. queue_email still defers the
    # actual send to on_commit; this guard covers preparing it.
    try:
        _queue_booking_created_email(
            booking, pending=pending, room_type=room_type
        )
    except Exception:
        logger.exception(
            "Booking %s was created but its guest email could not be prepared",
            booking.booking_reference,
        )

    # Log success only once the transaction has actually COMMITTED: this
    # line previously ran inside the atomic block, so production logs
    # showed "Booking ... created" for a booking that a later rollback
    # then erased — which made payment lookups for it inexplicable.
    transaction.on_commit(
        lambda: logger.info(
            "Booking %s created: %s x%s %s→%s total=%s source=%s",
            booking.booking_reference, room_type.slug, rooms, check_in, check_out,
            booking.total_amount, source,
        )
    )
    return booking


def _queue_booking_created_email(booking, *, pending, room_type):
    if booking.guest.email:
        if pending:
            from apps.core.email_design import render_notice_email
            from apps.core.formatting import format_date, format_datetime, format_money

            hotel = HotelSettings.get_settings()
            hold_until = format_datetime(booking.expires_at) if booking.expires_at else ""
            text_body, html_body = render_notice_email(
                category="Reservation on hold",
                title="Complete your booking",
                greeting=f"Hello {booking.guest.first_name},",
                paragraphs=[
                    (
                        f"Your reservation at {hotel.hotel_name} has been created and is "
                        + (f"on hold until {hold_until}. " if hold_until else "awaiting payment. ")
                        + "Please complete the payment below to confirm your stay."
                    ),
                ],
                details=[
                    {"label": "Booking reference", "value": booking.booking_reference},
                    {"label": "Room", "value": f"{booking.number_of_rooms} × {room_type.name}"},
                    {"label": "Check-in", "value": format_date(booking.check_in)},
                    {"label": "Check-out", "value": f"{format_date(booking.check_out)} · {booking.nights} night(s)"},
                    {"label": "Total", "value": format_money(booking.total_amount, booking.currency)},
                    {"label": "Amount to confirm", "value": format_money(booking.required_payment, booking.currency)},
                ],
                cta_label="Complete Payment",
                cta_url=guest_booking_link(booking),
                footnote=(
                    "If the hold expires before payment is received, the rooms are "
                    "released automatically and the reservation cannot be confirmed."
                ),
                preheader=f"Complete payment to confirm booking {booking.booking_reference}.",
            )
            queue_email(
                kind="BOOKING_PENDING",
                booking_reference=booking.booking_reference,
                subject=f"Complete your booking {booking.booking_reference} — {hotel.hotel_name}",
                message=text_body,
                html_message=html_body,
                recipients=[booking.guest.email],
            )
        else:
            _send_confirmation_email(booking)


def _send_confirmation_email(booking, hotel=None):
    """Send the authoritative branded receipt after verified payment.

    The payment service calls this only after its atomic reconciliation has
    committed.  A payment reference is the automatic-send idempotency key;
    staff may still intentionally send another copy from the receipt screen.
    """
    if not booking.guest.email:
        return
    from apps.bookings.serializers import ReceiptSerializer
    from apps.bookings.services.receipt_email import render_receipt_email
    from apps.notifications.models import EmailLog

    try:
        receipt = ReceiptSerializer().to_representation(booking)
        payment_reference = receipt.get("receipt_reference") or booking.booking_reference
        # Interrupted synchronous sends (deploy/timeout mid-request) leave rows in
        # PENDING/SENDING with no worker to ever resolve them. Resolve stale rows
        # to FAILED first, otherwise one interrupted attempt would silently block
        # this guest's automatic receipt forever.
        EmailLog.resolve_stale(
            EmailLog.objects.filter(booking_reference=booking.booking_reference)
        )
        if EmailLog.objects.filter(
            kind=EmailLog.Kind.RECEIPT,
            booking_reference=booking.booking_reference,
            payment_reference=payment_reference,
            created_by__isnull=True,
            status__in=[EmailLog.Status.PENDING, EmailLog.Status.SENDING,
                        EmailLog.Status.SENT],
        ).exists():
            return
    except Exception:
        logger.exception("Automatic receipt preparation failed for %s", booking.booking_reference)
        return

    try:
        subject, text_body, html_body = render_receipt_email(receipt)
    except Exception as exc:  # payment remains successful; failure stays observable
        logger.exception("Automatic receipt render failed for %s", booking.booking_reference)
        try:
            EmailLog.objects.create(
                to_email=booking.guest.email,
                subject=f"Payment Receipt — {booking.booking_reference}",
                kind=EmailLog.Kind.RECEIPT,
                booking_reference=booking.booking_reference,
                payment_reference=payment_reference,
                booking_id=booking.id,
                attach_receipt_pdf=True,
                status=EmailLog.Status.FAILED,
                failure_stage=EmailLog.FailureStage.RENDER,
                error_class=exc.__class__.__name__,
                error_message="The automatic receipt could not be generated. No email was sent.",
                failed_at=timezone.now(),
            )
        except Exception:
            logger.exception("Could not record EmailLog failure for %s", booking.booking_reference)
        return

    try:
        queue_email(
            subject, text_body, [booking.guest.email],
            html_message=html_body,
            kind=EmailLog.Kind.RECEIPT,
            booking_reference=booking.booking_reference,
            payment_reference=payment_reference,
            booking_id=booking.id,
            attach_receipt_pdf=True,
        )
    except Exception:
        logger.exception("Could not queue receipt email for %s", booking.booking_reference)


# ---------------------------------------------------------------------------
# Payments → booking state (called from the payments service in one transaction)
# ---------------------------------------------------------------------------
def register_successful_payment(booking: Booking, amount, *, request=None):
    """Credit a verified payment and (re-)derive payment status + confirmation."""
    booking.amount_paid = booking.amount_paid + amount
    if booking.amount_paid >= booking.total_amount:
        booking.payment_status = Booking.PaymentStatus.PAID
    elif booking.amount_paid > 0:
        booking.payment_status = Booking.PaymentStatus.PARTIALLY_PAID
    update_fields = ["amount_paid", "payment_status", "updated_at"]

    if (
        booking.status == Booking.Status.PENDING
        and booking.amount_paid >= booking.required_payment
    ):
        # Deposit requirement satisfied → confirm and release the hold timer.
        booking.status = Booking.Status.CONFIRMED
        booking.expires_at = None
        update_fields += ["status", "expires_at"]
        notify_staff(
            type="BOOKING_CONFIRMED",
            title=f"Booking {booking.booking_reference} confirmed",
            message="Payment received; booking confirmed automatically.",
            link=staff_booking_link(booking),
        )
    booking.save(update_fields=update_fields)
    return booking


# ---------------------------------------------------------------------------
# Expiration
# ---------------------------------------------------------------------------
def expire_pending_booking(booking: Booking):
    """Single-object expiration, safe to call twice (idempotent) AND safe under
    concurrent confirmation.

    The status flip happens under a row lock with a re-check, so the
    interleaving "beat task reads PENDING → Paystack verification commits
    CONFIRMED → beat task writes EXPIRED" can never clobber a booking that a
    verified payment confirmed in the meantime. Payment verification takes the
    same row lock (payments service), so whichever transaction wins, the loser
    sees the new state and backs off.
    """
    if booking.status != Booking.Status.PENDING:
        return
    with transaction.atomic():
        locked = (
            Booking.objects.select_for_update()
            .select_related("guest", "guest__user")
            .get(pk=booking.pk)
        )
        # Re-check under the lock: a concurrent payment/confirmation may have
        # confirmed (or staff may have cancelled) this booking already — and a
        # payment may even have pushed expires_at away by clearing it.
        if not locked.is_expired_pending:
            booking.refresh_from_db(fields=["status", "expires_at"])
            return
        locked.status = Booking.Status.EXPIRED
        locked.save(update_fields=["status", "updated_at"])
        log_action(
            actor=None, action="BOOKING_EXPIRED", instance=locked,
            summary=f"Pending booking {locked.booking_reference} expired (unpaid hold released)",
        )
        if locked.guest.user_id:
            notify_users(
                [locked.guest.user],
                type="BOOKING_CANCELLED",
                title=f"Booking {locked.booking_reference} expired",
                message="Your reserved hold expired because payment was not completed in time.",
                link=guest_booking_link(locked),
            )
    booking.status = locked.status
    logger.info("Pending booking expired: %s", booking.booking_reference)


def expire_stale_pending_bookings(now=None):
    """Batch job used by Celery beat; also invoked lazily by hot paths."""
    now = now or timezone.now()
    stale = list(
        Booking.objects.filter(status=Booking.Status.PENDING, expires_at__lte=now).order_by("pk")[:500]
    )
    for booking in stale:
        expire_pending_booking(booking)
    return len(stale)


# Opportunistic fallback sweep. Celery beat remains the primary expiration
# driver; this simply guarantees the staff bookings screen can never show
# long-dead PENDING holds when the worker/beat services are down (e.g. a
# hosting plan where they are not running). Throttled through the shared
# cache so at most one sweep runs per interval across all web workers.
LAZY_EXPIRY_SWEEP_CACHE_KEY = "bookings:lazy-expiry-sweep"
LAZY_EXPIRY_SWEEP_INTERVAL = 60  # seconds


def maybe_expire_stale_pending_bookings():
    """Run the stale-pending sweep at most once per interval (cheap no-op otherwise)."""
    try:
        from django.core.cache import cache

        if not cache.add(LAZY_EXPIRY_SWEEP_CACHE_KEY, "1", LAZY_EXPIRY_SWEEP_INTERVAL):
            return 0
    except Exception:  # cache trouble must never break a bookings request
        return 0
    try:
        return expire_stale_pending_bookings()
    except Exception:
        logger.exception("Opportunistic pending-booking sweep failed")
        return 0


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------
def calculate_cancellation_policy(booking: Booking, *, now=None, settings_obj=None):
    """Return policy math without changing booking/payment/refund state.

    The calculated refund is an amount due for staff review; it is NOT an
    indication that any refund has been submitted or processed. Actual refund
    lifecycle lives on payments.Refund and Paystack webhooks.
    """
    from decimal import Decimal

    settings_obj = settings_obj or HotelSettings.get_settings()
    now = now or timezone.now()
    check_in_dt = combine_hotel_datetime(booking.check_in, settings_obj.check_in_time)
    deadline = check_in_dt - timedelta(hours=settings_obj.cancellation_deadline_hours)
    amount_paid = Decimal(booking.amount_paid or 0).quantize(Decimal("0.01"))
    fee_percent = Decimal(settings_obj.cancellation_fee_percent or 0).quantize(Decimal("0.01"))
    fee = (amount_paid * fee_percent / Decimal("100")).quantize(Decimal("0.01"))
    refund_amount = max(amount_paid - fee, Decimal("0.00"))
    return {
        "deadline": deadline,
        "within_free_cancellation_window": now <= deadline,
        "deadline_hours": settings_obj.cancellation_deadline_hours,
        "fee_percent": fee_percent,
        "amount_paid": amount_paid,
        "cancellation_fee": fee,
        "refund_amount": refund_amount,
    }


@transaction.atomic
def cancel_booking(
    booking: Booking, *, reason="", by_user=None, staff=False, request=None,
    send_guest_email=True, cancellation_request=None,
):
    """Cancel a booking safely without pretending refunds are complete.

    Guests no longer cancel directly. Public cancellation requests are captured
    through the Contact page and reviewed by staff. This routine is therefore
    for staff/system use and only updates BOOKING state. Payment/refund state is
    reconciled separately by the payments service and Paystack webhooks.
    """
    if not staff:
        raise CancellationNotAllowedError(
            "Online self-cancellation is no longer available. Please submit a Cancellation / Refund Request from the Contact page."
        )

    from django.core.exceptions import PermissionDenied
    from apps.core.permissions import MANAGER_ROLES
    if not by_user or not by_user.is_active or by_user.role not in MANAGER_ROLES:
        raise PermissionDenied("Only authorized management may cancel a reservation; receptionists may submit a request.")
    booking = Booking.objects.select_for_update().select_related("guest", "guest__user", "room_type").get(pk=booking.pk)
    booking = refresh_expired_pending(booking)
    if booking.status == Booking.Status.CANCELLED:
        return booking  # idempotent: cancelling twice is a no-op
    if booking.status not in (Booking.Status.PENDING, Booking.Status.CONFIRMED):
        raise BookingStateError(
            f"A booking with status {booking.get_status_display()} cannot be cancelled."
        )

    policy = calculate_cancellation_policy(booking)
    refund_due = policy["refund_amount"]
    previous_status = booking.status

    booking.status = Booking.Status.CANCELLED
    booking.cancelled_at = timezone.now()
    booking.cancellation_reason = reason or "Cancelled by staff"
    booking.save(update_fields=["status", "cancelled_at", "cancellation_reason", "updated_at"])

    log_action(
        actor=by_user,
        action="BOOKING_CANCELLED",
        instance=booking,
        metadata={
            "reference": booking.booking_reference,
            "by": "staff",
            "previous_status": previous_status,
            "new_status": booking.status,
            "calculated_refund_due": str(refund_due),
            "calculated_cancellation_fee": str(policy["cancellation_fee"]),
            "cancellation_request": getattr(cancellation_request, "cancellation_reference", ""),
        },
        request=request,
        summary=f"Booking {booking.booking_reference} cancelled (refund due for review: {refund_due})",
    )
    notify_staff(
        type="BOOKING_CANCELLED",
        title=f"Booking {booking.booking_reference} cancelled",
        message=(
            "Cancelled by staff."
            + (f" Calculated refund due for review: {booking.currency} {refund_due}." if refund_due > 0 else "")
        ),
        link=staff_booking_link(booking),
    )
    if booking.guest.user_id:
        notify_users(
            [booking.guest.user],
            type="BOOKING_CANCELLED",
            title=f"Booking {booking.booking_reference} cancelled",
            message="Your booking has been cancelled. Refund status is tracked separately.",
            link=guest_booking_link(booking),
        )
    if send_guest_email and booking.guest.email:
        from apps.core.email_design import render_notice_email
        from apps.core.formatting import format_date

        hotel = HotelSettings.get_settings()
        text_body, html_body = render_notice_email(
            category="Booking update",
            title="Your booking has been cancelled",
            greeting=f"Hello {booking.guest.first_name},",
            paragraphs=[
                f"Booking {booking.booking_reference} at {hotel.hotel_name} has been cancelled.",
                "Refunds, if applicable, are reviewed and processed separately. "
                "You will receive a separate update only when a refund is submitted or confirmed.",
            ],
            details=[
                {"label": "Booking reference", "value": booking.booking_reference},
                {"label": "Room", "value": f"{booking.number_of_rooms} × {booking.room_type.name}"},
                {"label": "Check-in", "value": format_date(booking.check_in)},
                {"label": "Check-out", "value": format_date(booking.check_out)},
                {"label": "Status", "value": "Cancelled"},
            ],
            footnote=(
                f"If you have any questions about this cancellation, please contact "
                f"{hotel.phone or hotel.email}."
            ),
            preheader=f"Booking {booking.booking_reference} has been cancelled.",
        )
        queue_email(
            kind="CANCELLATION",
            booking_reference=booking.booking_reference,
            subject=f"Booking cancelled: {booking.booking_reference} — {hotel.hotel_name}",
            message=text_body,
            html_message=html_body,
            recipients=[booking.guest.email],
        )
    logger.info("Booking cancelled: %s (staff=%s, calculated_refund=%s)", booking.booking_reference, staff, refund_due)
    return booking


# ---------------------------------------------------------------------------
# Room guests (the people staying in the OTHER rooms of a multi-room booking)
# ---------------------------------------------------------------------------
# What the desk is allowed to change, and when. A room list is still part of
# the reservation while the guest is expected or in house; once the stay is
# closed (checked out, cancelled, expired) it is history and stays as recorded.
ROOM_GUEST_EDITABLE_STATUSES = (
    Booking.Status.PENDING,
    Booking.Status.CONFIRMED,
    Booking.Status.CHECKED_IN,
)


def normalise_occupant_email(email) -> str:
    return str(email or "").strip().lower()


def room_guest_validation_error(message: str) -> None:
    """Raise a field-shaped 400 the dashboard can render on the room list."""
    from rest_framework.exceptions import ValidationError

    raise ValidationError({"room_guests": [message]})


def _validate_room_guests(*, booking, rooms_payload):
    """Normalise and validate a complete room-guest replacement payload.

    ``rooms_payload`` is ``[{"assignment_id": int, "guests": [{email, ...}]}]``.
    Returns the same shape with normalised emails. Everything is checked
    BEFORE a single row is touched so a rejected edit cannot half-apply.
    """
    assignments = {a.pk: a for a in booking.room_assignments.select_related("room")}
    if not assignments:
        room_guest_validation_error("This booking has no rooms assigned yet.")

    contact_email = normalise_occupant_email(getattr(booking.guest, "email", ""))
    seen_emails = set()
    normalised = []
    for entry in rooms_payload or []:
        assignment_id = entry.get("assignment_id")
        assignment = assignments.get(assignment_id)
        if assignment is None:
            room_guest_validation_error(
                f"Room assignment {assignment_id!r} does not belong to this booking."
            )
        guests = []
        for raw in entry.get("guests") or []:
            email = normalise_occupant_email(raw.get("email"))
            if not email:
                room_guest_validation_error("Every room guest needs an email address.")
            if "@" not in email or email.startswith("@") or email.endswith("@"):
                room_guest_validation_error(f"{raw.get('email')!r} is not a valid email address.")
            if email == contact_email:
                room_guest_validation_error(
                    f"{email} is the booking contact already — the contact does not need a room guest entry."
                )
            if email in seen_emails:
                room_guest_validation_error(
                    f"{email} is listed twice. Each guest can only be in one room of this booking."
                )
            seen_emails.add(email)
            guests.append(
                {
                    "email": email,
                    "full_name": str(raw.get("full_name") or "").strip()[:150],
                    "phone": str(raw.get("phone") or "").strip()[:20],
                    "is_lead_occupant": bool(raw.get("is_lead_occupant")),
                    "notes": str(raw.get("notes") or "").strip()[:255],
                }
            )
        if len([g for g in guests if g["is_lead_occupant"]]) > 1:
            room_guest_validation_error(
                f"Room {assignment.room.room_number} has more than one lead guest."
            )
        normalised.append({"assignment": assignment, "guests": guests})
    return normalised


def _map_room_guests_to_assignments(room_guests, assignments):
    """Turn a flat room-guest list into the per-room payload.

    Explicit ``room_index`` wins. Entries without one fill the lowest free
    room from index 1 upwards (the booking contact is the first room), and
    only fall back to index 0 when every later room is already spoken for —
    which is what a guest who is not staying at all ends up submitting for a
    fully-guested multi-room booking.
    """
    rooms = len(assignments)
    by_index = {}
    unplaced = []
    for entry in room_guests or []:
        index = entry.get("room_index")
        if index is None:
            unplaced.append(entry)
        else:
            by_index.setdefault(index, []).append(entry)
    for entry in unplaced:
        candidates = [i for i in range(1, rooms) if i not in by_index]
        if not candidates:
            candidates = [i for i in range(rooms) if i not in by_index]
        if not candidates:
            # Defensive: more guests than rooms; the extra rows are refused
            # by the serializers long before this point.
            break
        by_index[candidates[0]] = [entry]
    return [
        {
            "assignment_id": assignments[index].pk,
            "guests": [
                {
                    "email": entry.get("email"),
                    "full_name": entry.get("full_name", ""),
                    "phone": entry.get("phone", ""),
                    "is_lead_occupant": bool(entry.get("is_lead_occupant")),
                }
                for entry in entries
            ],
        }
        for index, entries in sorted(by_index.items())
        if 0 <= index < rooms
    ]


def attach_room_guests(*, booking, rooms_payload, actor=None, request=None):
    """Create the room-guest list for a brand-new booking (called at creation).

    Same validation as the staff edit path; failures roll the whole booking
    back, which is correct — a booking is never created with half a room list.
    """
    if not rooms_payload:
        return []
    normalised = _validate_room_guests(booking=booking, rooms_payload=rooms_payload)
    created = []
    for entry in normalised:
        for guest in entry["guests"]:
            created.append(RoomOccupant.objects.create(booking_room=entry["assignment"], **guest))
    if created:
        log_action(
            actor=actor,
            action="ROOM_GUESTS_RECORDED",
            instance=booking,
            metadata={
                "reference": booking.booking_reference,
                "guests": [
                    {
                        "email": guest.email,
                        "room": guest.booking_room.room.room_number,
                    }
                    for guest in created
                ],
            },
            request=request,
            summary=f"Room guests recorded for {booking.booking_reference}",
        )
    return created


@transaction.atomic
def set_room_guests(booking: Booking, *, rooms_payload, staff_user, request=None):
    """Replace the room-guest list of an existing booking.

    Replace-in-full (delete the rows that are gone, update the ones that
    stayed, insert the new ones) inside one transaction: the desk edits the
    whole list in one dialog, so a partial apply would be a lie about who is
    expected. Rows are matched by email within the same room, which keeps a
    guest's ``portal_invited_at`` when only their name is corrected.
    """
    booking.refresh_from_db()
    if booking.status not in ROOM_GUEST_EDITABLE_STATUSES:
        raise BookingStateError(
            f"Room guests cannot be changed once a booking is {booking.get_status_display().lower()}."
        )

    normalised = _validate_room_guests(booking=booking, rooms_payload=rooms_payload)
    before = {
        (occupant.booking_room_id, occupant.email): occupant
        for occupant in RoomOccupant.objects.filter(booking_room__booking=booking)
    }
    kept_keys = set()
    for entry in normalised:
        assignment = entry["assignment"]
        for guest in entry["guests"]:
            key = (assignment.pk, guest["email"])
            kept_keys.add(key)
            occupant = before.get(key)
            if occupant is None:
                RoomOccupant.objects.create(booking_room=assignment, **guest)
                continue
            changed = []
            for field in ("full_name", "phone", "notes"):
                if getattr(occupant, field) != guest[field]:
                    setattr(occupant, field, guest[field])
                    changed.append(field)
            if occupant.is_lead_occupant != guest["is_lead_occupant"]:
                occupant.is_lead_occupant = guest["is_lead_occupant"]
                changed.append("is_lead_occupant")
            if changed:
                occupant.save(update_fields=[*changed, "email"])

    removed_ids = [occ.pk for key, occ in before.items() if key not in kept_keys]
    if removed_ids:
        RoomOccupant.objects.filter(pk__in=removed_ids).delete()

    log_action(
        actor=staff_user,
        action="ROOM_GUESTS_UPDATED",
        instance=booking,
        metadata={
            "reference": booking.booking_reference,
            "guests": [
                {"email": guest["email"], "room": entry["assignment"].room.room_number}
                for entry in normalised
                for guest in entry["guests"]
            ],
            "removed": len(removed_ids),
        },
        request=request,
        summary=f"Room guest list updated for {booking.booking_reference}",
    )
    return list(RoomOccupant.objects.filter(booking_room__booking=booking).select_related("booking_room__room"))


# ---------------------------------------------------------------------------
# Front-desk operations
# ---------------------------------------------------------------------------
def can_check_in_today(booking, *, today=None, settings_obj=None):
    """Whether the front desk may check this booking in right now.

    Returns ``(allowed, reason)``. The rules, in the order staff see them:

    * only CONFIRMED bookings (CHECKED_IN is treated as an idempotent yes);
    * never before the booked check-in date when the hotel restricts early
      arrivals (HotelSettings.restrict_check_in_to_booked_date, default on);
    * LATE ARRIVALS ARE ALLOWED: a guest who missed the first night may still
      check in on any later day of the booked range;
    * never once the booked check-out date has passed.
    """
    settings_obj = settings_obj or HotelSettings.get_settings()
    today = today or hotel_today()

    if booking.status == Booking.Status.CHECKED_IN:
        return True, ""
    if booking.status != Booking.Status.CONFIRMED:
        return False, "Only CONFIRMED bookings can be checked in."
    if today > booking.check_out:
        return False, (
            f"This booking's stay ended on {booking.check_out}; it can no longer "
            "be checked in."
        )
    if today < booking.check_in and settings_obj.restrict_check_in_to_booked_date:
        return False, f"Check-in is scheduled for {booking.check_in}."
    return True, ""


def _validate_rooms_usable(assignments):
    """Refuse the whole hand-over if any room is out of service."""
    for assignment in assignments:
        room = assignment.room
        if room.status in (Room.Status.MAINTENANCE, Room.Status.OUT_OF_SERVICE):
            raise RoomUnavailableError(
                f"Room {room.room_number} is {room.get_status_display().lower()} and cannot be used."
            )


def _mark_room_checked_in(*, assignment, staff_user, at):
    """Record ONE room's arrival and occupy its physical room.

    Returns True when this call is the one that recorded it (so audit and
    notification code never fires twice for an idempotent retry).
    """
    if assignment.checked_in_at is not None:
        return False
    assignment.checked_in_at = at
    assignment.checked_in_by = staff_user
    assignment.save(update_fields=["checked_in_at", "checked_in_by", "updated_at"])
    room = assignment.room
    if room.status != Room.Status.OCCUPIED:
        room.status = Room.Status.OCCUPIED
        room.save(update_fields=["status", "updated_at"])
    return True


def _schedule_room_guest_invitations(booking, assignments):
    """Email the people in the rooms that were just handed over (after commit).

    The booking contact already receives the stay invitation; the occupants of
    the other rooms need their own note because their email, not the
    booker's, is their portal identity. Imported lazily: the portal app
    depends on bookings, never the other way round.
    """
    from apps.portal.invitations import schedule_room_guest_invitations

    schedule_room_guest_invitations(
        booking=booking,
        assignment_ids=[assignment.pk for assignment in assignments],
    )


@transaction.atomic
def check_in_booking(booking: Booking, *, staff_user, request=None):
    """Hand over EVERY room of the booking at once (the usual front-desk flow)."""
    booking = refresh_expired_pending(booking)
    if booking.status == Booking.Status.CHECKED_IN and not booking.room_assignments.filter(
        checked_in_at__isnull=True
    ).exists():
        return booking  # every room is already in house — idempotent retry
    allowed, reason = can_check_in_today(booking)
    if not allowed:
        raise BookingStateError(reason)

    assignments = list(booking.room_assignments.select_related("room").select_for_update())
    if len(assignments) < booking.number_of_rooms:
        # Fallback safeguard (should not happen): allocate the missing rooms now.
        missing = booking.number_of_rooms - len(assignments)
        free = list(
            availability.available_rooms_queryset(
                room_type=booking.room_type,
                check_in=booking.check_in,
                check_out=booking.check_out,
                for_update=True,
                exclude_booking_id=booking.pk,
            )[:missing]
        )
        if len(free) < missing:
            raise RoomUnavailableError("Not enough rooms available to complete check-in.")
        BookingRoom.objects.bulk_create(
            [BookingRoom(booking=booking, room=r, check_in=booking.check_in, check_out=booking.check_out) for r in free]
        )
        assignments = list(booking.room_assignments.select_related("room"))

    _validate_rooms_usable(assignments)

    now = timezone.now()
    newly_checked_in = [
        assignment for assignment in assignments
        if _mark_room_checked_in(assignment=assignment, staff_user=staff_user, at=now)
    ]

    booking.status = Booking.Status.CHECKED_IN
    booking.checked_in_at = now
    booking.save(update_fields=["status", "checked_in_at", "updated_at"])

    # Reservation state remains authoritative for compatibility, while the
    # additive Stay preserves the operational occupancy history needed by
    # folios, nightly revenue, housekeeping, and room moves.
    from apps.stays.services import ensure_stay_for_check_in

    ensure_stay_for_check_in(booking=booking, assignments=assignments, actor=staff_user)
    _schedule_room_guest_invitations(booking, newly_checked_in)

    log_action(
        actor=staff_user, action="CHECK_IN", instance=booking,
        metadata={"reference": booking.booking_reference,
                  "rooms": [a.room.room_number for a in assignments]},
        request=request,
        summary=f"Guest checked in: {booking.booking_reference}",
    )
    notify_staff(
        type="CHECK_IN",
        title=f"Checked in: {booking.booking_reference}",
        message=f"{booking.guest.full_name} checked in ({booking.room_type.name}).",
        link=staff_booking_link(booking),
    )
    logger.info("Check-in: %s by staff %s", booking.booking_reference, staff_user.id)
    return booking


@transaction.atomic
def check_in_booking_room(booking: Booking, *, assignment_id: int, staff_user, request=None):
    """Hand over ONE room of a multi-room booking.

    Guests rarely arrive together. Checking the whole reservation in when only
    the first party is at the desk used to mark every room occupied and every
    guest in house, which made "did they all actually check in?" unanswerable.
    This records the arrival against the room that is actually being given
    out; the booking becomes CHECKED_IN (and its stay/folio open) with the
    FIRST room, and any remaining rooms follow as their guests arrive.
    """
    booking = refresh_expired_pending(booking)
    assignment = (
        booking.room_assignments.select_related("room").select_for_update()
        .filter(pk=assignment_id).first()
    )
    if assignment is None:
        from rest_framework.exceptions import NotFound

        raise NotFound("Room assignment not found on this booking.")

    if booking.status == Booking.Status.CHECKED_IN:
        # Already in house (fully or partially): only the booking-level date
        # rules no longer apply — the guest is here.
        allowed, reason = True, ""
    else:
        allowed, reason = can_check_in_today(booking)
    if not allowed:
        raise BookingStateError(reason)

    if assignment.checked_in_at is not None:
        return booking, assignment, False  # idempotent retry

    if booking.status not in (Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN):
        raise BookingStateError(
            "Only confirmed or already in-house bookings can check a room in."
        )
    _validate_rooms_usable([assignment])

    now = timezone.now()
    first_room_of_stay = booking.status != Booking.Status.CHECKED_IN
    _mark_room_checked_in(assignment=assignment, staff_user=staff_user, at=now)
    if first_room_of_stay:
        booking.status = Booking.Status.CHECKED_IN
        booking.checked_in_at = now
        booking.save(update_fields=["status", "checked_in_at", "updated_at"])

    from apps.stays.services import ensure_stay_for_check_in

    ensure_stay_for_check_in(booking=booking, assignments=[assignment], actor=staff_user)
    _schedule_room_guest_invitations(booking, [assignment])

    remaining = booking.room_assignments.filter(checked_in_at__isnull=True).count()
    log_action(
        actor=staff_user, action="CHECK_IN_ROOM", instance=booking,
        metadata={
            "reference": booking.booking_reference,
            "room": assignment.room.room_number,
            "rooms_awaiting_arrival": remaining,
        },
        request=request,
        summary=f"Room {assignment.room.room_number} checked in on {booking.booking_reference}",
    )
    notify_staff(
        type="CHECK_IN",
        title=f"Room {assignment.room.room_number} checked in: {booking.booking_reference}",
        message=(
            f"{booking.guest.full_name}: room {assignment.room.room_number} is in house"
            + (f"; {remaining} room(s) still awaiting arrival." if remaining else ".")
        ),
        link=staff_booking_link(booking),
    )
    logger.info(
        "Room check-in: %s room %s by staff %s", booking.booking_reference,
        assignment.room.room_number, staff_user.id,
    )
    return booking, assignment, True


def _release_rooms_for_checkout(booking):
    """Release every assigned room back to inventory and flag housekeeping.

    A room that was never handed over is NOT treated as a departed stay: it is
    recorded as ``not_arrived_at`` and its cleanliness is left alone. Marking
    an untouched room DIRTY told housekeeping to clean a bed nobody slept in,
    and made a three-room booking look fully occupied on the occupancy report.
    """
    assignments = list(booking.room_assignments.select_related("room").select_for_update())
    now = timezone.now()
    for assignment in assignments:
        room = assignment.room
        if assignment.checked_in_at is None:
            if assignment.not_arrived_at is None:
                assignment.not_arrived_at = now
                assignment.save(update_fields=["not_arrived_at", "updated_at"])
            if room.status == Room.Status.OCCUPIED:  # defensive: never leave a phantom occupancy
                room.status = Room.Status.AVAILABLE
                room.save(update_fields=["status", "updated_at"])
            continue
        room.status = Room.Status.AVAILABLE
        room.housekeeping_status = Room.HousekeepingStatus.DIRTY
        room.save(update_fields=["status", "housekeeping_status", "updated_at"])
    return assignments


def _perform_checkout(booking: Booking, *, actor=None, automatic=False,
                      allow_balance_due=False, request=None):
    """Single authoritative checkout routine shared by the manual staff action
    and the automatic (scheduled) checkout task. Legacy booking balance
    projections remain intact; the additive Stay bridge posts only any elapsed,
    idempotent nightly accommodation revenue before operational closure."""
    if booking.status == Booking.Status.CHECKED_OUT:
        return booking  # idempotent retry
    if booking.status != Booking.Status.CHECKED_IN:
        raise BookingStateError("Only checked-in bookings can be checked out.")
    if booking.amount_due > 0 and not allow_balance_due:
        raise OutstandingBalanceError(
            f"Outstanding balance of {booking.currency} {booking.amount_due} must be settled before checkout."
        )

    assignments = _release_rooms_for_checkout(booking)

    booking.status = Booking.Status.CHECKED_OUT
    booking.checked_out_at = timezone.now()
    booking.save(update_fields=["status", "checked_out_at", "updated_at"])

    # Bridge any pre-existing in-house booking lazily, then append immutable
    # Stay/room-release evidence in the same checkout transaction.
    from apps.stays.services import close_stay_for_checkout

    close_stay_for_checkout(
        booking=booking,
        assignments=assignments,
        actor=actor,
        automatic=automatic,
    )

    action = "AUTO_CHECK_OUT" if automatic else "CHECK_OUT"
    summary = (
        f"Guest automatically checked out: {booking.booking_reference}"
        if automatic else f"Guest checked out: {booking.booking_reference}"
    )
    log_action(
        actor=actor, action=action, instance=booking,
        metadata={"reference": booking.booking_reference,
                  "rooms": [a.room.room_number for a in assignments],
                  "balance_outstanding": str(booking.amount_due),
                  "automatic": automatic},
        request=request,
        summary=summary,
    )
    rooms_label = ", ".join(a.room.room_number for a in assignments) or booking.room_type.name
    if automatic:
        balance_note = (
            f" Outstanding balance: {booking.currency} {booking.amount_due}."
            if booking.amount_due > 0 else ""
        )
        notify_staff(
            type="CHECKOUT_AUTO",
            title=f"Auto checkout: {booking.booking_reference}",
            message=(
                f"{booking.guest.full_name} (room {rooms_label}) was automatically "
                f"checked out at {timezone.localtime(booking.checked_out_at):%H:%M}."
                + balance_note
            ),
            link=staff_booking_link(booking),
        )
    else:
        notify_staff(
            type="CHECK_OUT",
            title=f"Checked out: {booking.booking_reference}",
            message=f"{booking.guest.full_name} checked out (room {rooms_label}).",
            link=staff_booking_link(booking),
        )
    logger.info(
        "Check-out%s: %s by %s", " (auto)" if automatic else "",
        booking.booking_reference, actor.id if actor else "system",
    )
    # Post-stay review invitation — queued after the checkout transaction
    # commits; a delivery problem can never affect the checkout itself.
    from apps.reviews.services import send_review_invitation

    send_review_invitation(booking)
    return booking


@transaction.atomic
def check_out_booking(booking: Booking, *, staff_user, allow_balance_due=False, request=None):
    # Serialize checkout with verified portal order creation before locking
    # room assignments. Automatic checkout already takes this booking lock.
    # Re-read under the lock so a waiting checkout does not act on stale state.
    booking = Booking.objects.select_for_update().get(pk=booking.pk)
    return _perform_checkout(
        booking, actor=staff_user, automatic=False,
        allow_balance_due=allow_balance_due, request=request,
    )


# ---------------------------------------------------------------------------
# Automatic checkout + 30-minute warning (Celery; hotel timezone aware)
# ---------------------------------------------------------------------------
def _scheduled_checkout_datetime(booking, settings_obj):
    """checkout date + configured checkout time in the hotel's timezone."""
    return combine_hotel_datetime(booking.check_out, settings_obj.check_out_time)


def auto_checkout_due_bookings(now=None):
    """Check out every in-house booking whose scheduled checkout time has
    passed. Idempotent and safe against concurrent workers: each booking is
    re-locked and re-checked inside its own transaction. Balances are
    preserved (allow_balance_due=True) — no financial record is altered."""
    now = now or timezone.now()
    settings_obj = HotelSettings.get_settings()
    candidate_ids = list(
        Booking.objects.filter(
            status=Booking.Status.CHECKED_IN,
            check_out__lte=timezone.localdate(now),
        ).values_list("pk", flat=True)
    )
    processed = 0
    for pk in candidate_ids:
        with transaction.atomic():
            booking = (
                Booking.objects.select_for_update()
                .select_related("guest", "room_type")
                .get(pk=pk)
            )
            if booking.status != Booking.Status.CHECKED_IN:
                continue  # another worker already handled it
            if now < _scheduled_checkout_datetime(booking, settings_obj):
                continue  # not due yet — never check out early
            _perform_checkout(booking, actor=None, automatic=True, allow_balance_due=True)
            processed += 1
    return processed


def send_checkout_due_soon_notifications(now=None, warning_minutes=CHECKOUT_WARNING_MINUTES):
    """Notify staff once per stay, ~30 minutes before scheduled checkout.

    Deduplication: a CHECKOUT_DUE_SOON notification whose link targets this
    booking and that was created after check-in means the warning was already
    sent — frequent Celery runs never re-notify the same stay."""
    from apps.notifications.models import Notification

    now = now or timezone.now()
    settings_obj = HotelSettings.get_settings()
    window_end = now + timedelta(minutes=warning_minutes)
    sent = 0
    candidates = (
        Booking.objects.filter(
            status=Booking.Status.CHECKED_IN,
            check_out__lte=timezone.localdate(window_end),
        )
        .select_related("guest", "room_type")
        .prefetch_related("room_assignments__room")
    )
    for booking in candidates:
        due_at = _scheduled_checkout_datetime(booking, settings_obj)
        if not (now <= due_at <= window_end):
            continue  # not inside the warning window (past-due handled by auto checkout)
        link = staff_booking_link(booking)
        already = Notification.objects.filter(
            type="CHECKOUT_DUE_SOON", link=link,
            created_at__gte=booking.checked_in_at or booking.created_at,
        ).exists()
        if already:
            continue
        rooms_label = ", ".join(
            a.room.room_number for a in booking.room_assignments.all()
        ) or booking.room_type.name
        notify_staff(
            type="CHECKOUT_DUE_SOON",
            title=f"Checkout due soon: {booking.booking_reference}",
            message=(
                f"{booking.guest.full_name} (room {rooms_label}) is scheduled to check out "
                f"at {timezone.localtime(due_at):%H:%M} today. Prepare for checkout, "
                f"contact the guest, or extend the stay."
            ),
            link=link,
        )
        sent += 1
    return sent


@transaction.atomic
def mark_no_show(booking: Booking, *, staff_user, request=None):
    if booking.status != Booking.Status.CONFIRMED:
        raise BookingStateError("Only CONFIRMED bookings can be marked as no-show.")
    if hotel_today() <= booking.check_in:
        raise BookingStateError("A booking can only be marked no-show after its check-in date.")
    booking.status = Booking.Status.NO_SHOW
    booking.save(update_fields=["status", "updated_at"])
    for assignment in booking.room_assignments.select_related("room"):
        pass  # assignment rows stop blocking automatically (status is NO_SHOW)
    log_action(
        actor=staff_user, action="NO_SHOW", instance=booking,
        metadata={"reference": booking.booking_reference}, request=request,
        summary=f"Booking {booking.booking_reference} marked as no-show",
    )
    logger.info("No-show: %s", booking.booking_reference)
    return booking


@transaction.atomic
def confirm_manual_booking(booking: Booking, *, staff_user, request=None):
    """Staff confirms a booking without an online payment (pay at hotel)."""
    booking = refresh_expired_pending(booking)
    if booking.status == Booking.Status.CONFIRMED:
        return booking
    if booking.status != Booking.Status.PENDING:
        raise BookingStateError("Only PENDING bookings can be confirmed.")
    booking.status = Booking.Status.CONFIRMED
    booking.expires_at = None
    booking.save(update_fields=["status", "expires_at", "updated_at"])
    log_action(
        actor=staff_user, action="BOOKING_CONFIRMED", instance=booking,
        metadata={"reference": booking.booking_reference, "method": "manual (staff)"},
        request=request,
        summary=f"Booking {booking.booking_reference} confirmed by staff",
    )
    if booking.guest.user_id:
        notify_users([booking.guest.user], type="BOOKING_CONFIRMED",
                     title=f"Booking {booking.booking_reference} confirmed",
                     message="Your booking has been confirmed by the hotel.",
                     link=guest_booking_link(booking))
    _send_confirmation_email(booking)
    logger.info("Manual confirmation: %s by staff %s", booking.booking_reference, staff_user.id)
    return booking


@transaction.atomic
def assign_room(assignment: BookingRoom, *, new_room: Room, staff_user, request=None, reason=""):
    """Re-point one assignment at a different physical room (validated).

    Serializes on the room-type row (same lock as create_booking) so two staff
    members assigning the same room at nearly the same time cannot both pass
    the overlap re-check below."""
    # Lock the booking and re-read the assignment; the view's objects may be stale.
    booking = Booking.objects.select_for_update().get(pk=assignment.booking_id)
    assignment = BookingRoom.objects.select_for_update().select_related("room").get(pk=assignment.pk, booking=booking)
    if booking.status not in (Booking.Status.PENDING, Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN):
        raise BookingStateError("Rooms cannot be changed for a closed booking.")
    if booking.status == Booking.Status.PENDING and (not booking.expires_at or booking.expires_at <= timezone.now()):
        raise BookingStateError("This pending booking no longer holds a room.")
    RoomType.objects.select_for_update().get(pk=booking.room_type_id)
    new_room = Room.objects.select_for_update().get(pk=new_room.pk)
    if new_room.room_type_id != booking.room_type_id:
        raise BookingStateError("The room must match the booking's room type.")
    if new_room.pk == assignment.room_id:
        return assignment
    if booking.room_assignments.exclude(pk=assignment.pk).filter(room=new_room).exists():
        raise RoomUnavailableError("This room is already assigned to another room in this booking.")
    if new_room.status == Room.Status.OCCUPIED:
        raise RoomUnavailableError(f"Room {new_room.room_number} is occupied.")
    # ONE readiness rule (apps.bookings.services.availability): active, not in
    # an operational outage, and housekeeping has released it as CLEAN. A room
    # that is dirty or awaiting inspection must not receive a guest, even when
    # staff drive the change directly through the API.
    readiness_reason = availability.unready_room_reason(new_room)
    if readiness_reason:
        raise RoomUnavailableError(readiness_reason)
    conflicts = availability.blocked_room_ids(
        room_type_id=booking.room_type_id,
        check_in=assignment.check_in,
        check_out=assignment.check_out,
        exclude_booking_id=booking.pk,
    )
    if new_room.pk in set(conflicts):
        raise RoomUnavailableError(
            f"Room {new_room.room_number} is already reserved for overlapping dates."
        )
    old_room = Room.objects.select_for_update().get(pk=assignment.room_id)
    old_number = old_room.room_number
    assignment.room = new_room
    assignment.save(update_fields=["room", "updated_at"])
    # Keep durable future night rows pointed at the new physical room.  This
    # is a no-op for a booking that has never needed snapshots.
    from .room_pricing_service import sync_same_type_assignment
    sync_same_type_assignment(assignment, new_room=new_room, actor=staff_user)
    if assignment.checked_in_at is not None and booking.status == Booking.Status.CHECKED_IN:
        new_room.status = Room.Status.OCCUPIED
        new_room.save(update_fields=["status", "updated_at"])
        # Preserve physical occupancy history rather than rewriting the old row.
        from apps.stays.models import Stay, StayEvent, StayRoom
        stay = Stay.objects.select_for_update().filter(booking=booking, status=Stay.Status.IN_HOUSE).first()
        if stay is not None:
            moved_at = timezone.now()
            StayRoom.objects.filter(stay=stay, booking_room=assignment, released_at__isnull=True).update(
                released_at=moved_at, actual_check_out_at=moved_at, updated_at=moved_at,
            )
            StayRoom.objects.create(stay=stay, booking_room=assignment, room=new_room,
                                    assigned_at=moved_at, actual_check_in_at=moved_at,
                                    assigned_by=staff_user, assignment_reason=reason[:255])
            StayEvent.objects.create(stay=stay, type=StayEvent.Type.ROOM_ASSIGNED, actor=staff_user,
                                     occurred_at=moved_at, details={"previous_room": old_number,
                                     "room_number": new_room.room_number, "reason": reason,
                                     "booking_room_id": assignment.pk})
        # Only release if no other checked-in stay still points at the old room.
        still_occupied = BookingRoom.objects.filter(
            room=old_room, checked_in_at__isnull=False, booking__status=Booking.Status.CHECKED_IN,
        ).exists() or StayRoom.objects.filter(
            room=old_room, released_at__isnull=True, stay__status=Stay.Status.IN_HOUSE,
        ).exists()
        if not still_occupied:
            if old_room.status == Room.Status.OCCUPIED:
                old_room.status = Room.Status.AVAILABLE
            old_room.housekeeping_status = Room.HousekeepingStatus.DIRTY
            old_room.save(update_fields=["status", "housekeeping_status", "updated_at"])
    log_action(
        actor=staff_user, action="ROOM_ASSIGNED", instance=booking,
        changes={"room": [old_number, new_room.room_number]},
        metadata={"reference": booking.booking_reference, "reason": reason},
        request=request,
        summary=f"Booking {booking.booking_reference}: room {old_number} → {new_room.room_number}",
    )
    logger.info("Assignment changed on %s: %s -> %s", booking.booking_reference, old_number, new_room.room_number)
    return assignment


def _release_assignment_nights_for_delete(booking, assignments):
    """Remove unposted night snapshots before deleting assignment rows.

    ``BookingRoomNight.booking_room`` is PROTECTed so financial history cannot
    be cascaded away.  A whole-stay edit/reschedule is allowed to remove
    assignments only while none of their nights has been posted; posted nights
    must go through the controlled finance adjustment path.
    """
    from .room_pricing_service import BookingRoomNight

    assignment_ids = [row.pk for row in assignments]
    if not assignment_ids:
        return
    if BookingRoomNight.objects.filter(
        booking=booking, booking_room_id__in=assignment_ids,
        posted_transaction__isnull=False,
    ).exists():
        raise BookingStateError(
            "This stay has posted accommodation nights, so its rooms cannot be "
            "re-assigned by a whole-stay edit. Use a controlled finance adjustment."
        )
    BookingRoomNight.objects.filter(
        booking=booking, booking_room_id__in=assignment_ids,
    ).delete()


@transaction.atomic
def modify_booking(booking: Booking, *, staff_user, data: dict, request=None):
    """Staff edit. Changing dates/rooms re-runs availability + repricing
    inside the room-type lock so integrity is preserved."""
    booking = refresh_expired_pending(booking)
    if booking.status not in (Booking.Status.PENDING, Booking.Status.CONFIRMED):
        raise BookingStateError(
            f"A {booking.get_status_display().lower()} booking cannot be modified."
        )

    changes = {}
    room_type = RoomType.objects.select_for_update().get(pk=booking.room_type_id)

    # Simple text fields first.
    for field_name in ("special_requests", "internal_notes"):
        if field_name in data and data[field_name] is not None:
            old = getattr(booking, field_name)
            if old != data[field_name]:
                setattr(booking, field_name, data[field_name])
                changes[field_name] = [old or "", data[field_name]]

    stays = {"check_in", "check_out", "number_of_rooms", "adults", "children"}
    if stays & data.keys():
        new_check_in = data.get("check_in", booking.check_in)
        new_check_out = data.get("check_out", booking.check_out)
        new_rooms = int(data.get("number_of_rooms", booking.number_of_rooms))
        new_adults = int(data.get("adults", booking.adults))
        new_children = int(data.get("children", booking.children))

        quote = calculate_quote(
            room_type=room_type, check_in=new_check_in, check_out=new_check_out,
            rooms=new_rooms, adults=new_adults, children=new_children, for_staff=True,
        )
        current_room_ids = list(
            booking.room_assignments.values_list("room_id", flat=True)
        )
        dates_changed = (new_check_in, new_check_out) != (booking.check_in, booking.check_out)
        if dates_changed and current_room_ids:
            # Kept rooms must be free of OTHER bookings for the NEW dates.
            conflicts = set(
                availability.blocked_room_ids(
                    room_type_id=booking.room_type_id,
                    check_in=new_check_in,
                    check_out=new_check_out,
                    exclude_booking_id=booking.pk,
                )
            )
            clashing = conflicts & set(current_room_ids)
            if clashing:
                numbers = ", ".join(
                    Room.objects.filter(pk__in=clashing).values_list("room_number", flat=True)
                )
                raise RoomUnavailableError(
                    f"Room(s) {numbers} are already reserved by another booking for the new dates."
                )
        if new_rooms <= len(current_room_ids):
            keep_ids = current_room_ids[:new_rooms]
            # Freed rooms (when shrinking) must still be free of OTHER bookings.
            removed = list(booking.room_assignments.exclude(room_id__in=keep_ids))
            _release_assignment_nights_for_delete(booking, removed)
            booking.room_assignments.filter(pk__in=[row.pk for row in removed]).delete()
            new_room_ids = keep_ids
        else:
            extra_needed = new_rooms - len(current_room_ids)
            free = list(
                availability.available_rooms_queryset(
                    room_type=room_type, check_in=new_check_in, check_out=new_check_out,
                    for_update=True, exclude_booking_id=booking.pk,
                ).exclude(pk__in=current_room_ids)[:extra_needed]
            )
            if len(free) < extra_needed:
                raise RoomUnavailableError(
                    "Not enough rooms of this type are available for the new stay."
                )
            BookingRoom.objects.bulk_create(
                [BookingRoom(booking=booking, room=r, check_in=new_check_in, check_out=new_check_out) for r in free]
            )
            new_room_ids = current_room_ids + [r.pk for r in free]
        booking.room_assignments.filter(room_id__in=new_room_ids).update(
            check_in=new_check_in, check_out=new_check_out
        )

        snapshot = {
            "check_in": (booking.check_in, new_check_in),
            "check_out": (booking.check_out, new_check_out),
            "number_of_rooms": (booking.number_of_rooms, new_rooms),
            "adults": (booking.adults, new_adults),
            "children": (booking.children, new_children),
            "total_amount": (booking.total_amount, quote.total),
        }
        for key, (old, new) in snapshot.items():
            if str(old) != str(new):
                changes[key] = [str(old), str(new)]

        booking.check_in, booking.check_out = new_check_in, new_check_out
        booking.number_of_rooms, booking.adults, booking.children = new_rooms, new_adults, new_children
        booking.price_per_night = quote.price_per_night
        booking.subtotal = quote.subtotal
        booking.discount_amount = quote.discount
        booking.extra_guest_fee_amount = quote.extra_guest_fee
        booking.tax_amount = quote.tax
        booking.fee_amount = quote.service_fee
        booking.total_amount = quote.total
        booking.required_payment = quote.required_payment
        booking.offer = quote.offer
        booking.payment_status = (
            Booking.PaymentStatus.PAID
            if booking.amount_paid >= booking.total_amount
            else (Booking.PaymentStatus.PARTIALLY_PAID if booking.amount_paid > 0 else Booking.PaymentStatus.UNPAID)
        )

    booking.save()
    from .room_pricing_service import rebuild_current_nights
    rebuild_current_nights(
        booking, actor=staff_user, source="MODIFIED",
        source_reference=f"modify:{booking.booking_reference}",
    )
    if changes:
        log_action(
            actor=staff_user, action="BOOKING_MODIFIED", instance=booking, changes=changes,
            metadata={"reference": booking.booking_reference}, request=request,
            summary=f"Booking {booking.booking_reference} modified by staff",
        )
        notify_staff(
            type="BOOKING_MODIFIED",
            title=f"Booking {booking.booking_reference} modified",
            message="; ".join(f"{k}: {v[0]} → {v[1]}" for k, v in changes.items()),
            link=staff_booking_link(booking),
        )
    logger.info("Booking modified: %s changes=%s", booking.booking_reference, list(changes))
    return booking


# ---------------------------------------------------------------------------
# Occupancy calendar (staff)
# ---------------------------------------------------------------------------
# Bookings that never became a stay. Excluded from any "how many bookings does
# this guest have" figure shown to staff.
UNCOUNTED_BOOKING_STATUSES = (
    Booking.Status.CANCELLED,
    Booking.Status.EXPIRED,
)

# Statuses that represent REAL occupancy of a physical room. Cancelled, expired
# and no-show bookings never occupy a room; PENDING holds are excluded too —
# an unpaid hold is inventory pressure, not an occupied room. This mirrors the
# availability engine's BLOCKING_STATUSES minus the transient pending hold.
OCCUPANCY_STATUSES = (
    Booking.Status.CONFIRMED,
    Booking.Status.CHECKED_IN,
    Booking.Status.CHECKED_OUT,
)


def occupancy_calendar(*, year, month, include_pending=False):
    """Room-night occupancy for one month, grouped by date.

    Returns ``{"days": {"YYYY-MM-DD": [entry, ...]}, ...}`` where every entry is
    ONE physical room assigned to one booking — so a 5-room booking contributes
    five entries to every night of its stay.

    The data comes from the authoritative ``BookingRoom`` assignment rows (not
    payments, not the booking header), so multi-room bookings are represented
    exactly as they were assigned.

    Efficiency: ONE query with select_related over the whole month, then an
    in-memory fan-out across each assignment's nights. No per-day queries and
    no N+1 on room/guest/booking.
    """
    from calendar import monthrange
    from datetime import date as _date

    year, month = int(year), int(month)
    first_day = _date(year, month, 1)
    last_day = _date(year, month, monthrange(year, month)[1])
    # A stay occupies [check_in, check_out) — the checkout day is NOT occupied.
    day_after_last = last_day + timedelta(days=1)

    statuses = list(OCCUPANCY_STATUSES)
    if include_pending:
        statuses.append(Booking.Status.PENDING)

    assignments = (
        BookingRoom.objects.filter(
            booking__status__in=statuses,
            check_in__lt=day_after_last,
            check_out__gt=first_day,
        )
        .select_related("room", "room__room_type", "booking", "booking__guest")
        .order_by("room__room_number")
    )

    days: dict[str, list] = {}
    now = timezone.now()
    for assignment in assignments:
        booking = assignment.booking
        # An expired, unpaid hold must never look like occupancy.
        if (
            booking.status == Booking.Status.PENDING
            and booking.expires_at is not None
            and booking.expires_at <= now
        ):
            continue
        entry = {
            "booking_id": booking.pk,
            "booking_reference": booking.booking_reference,
            "room_number": assignment.room.room_number,
            "room_type_name": assignment.room.room_type.name,
            "guest_name": booking.guest.full_name,
            "status": booking.status,
            "check_in": assignment.check_in.isoformat(),
            "check_out": assignment.check_out.isoformat(),
        }
        night = max(assignment.check_in, first_day)
        stay_end = min(assignment.check_out, day_after_last)
        while night < stay_end:
            days.setdefault(night.isoformat(), []).append(entry)
            night += timedelta(days=1)

    for key in days:
        days[key].sort(key=lambda e: e["room_number"])

    return {
        "year": year,
        "month": month,
        "start_date": first_day.isoformat(),
        "end_date": last_day.isoformat(),
        "days": days,
    }


# ---------------------------------------------------------------------------
# Missed / no-show bookings
# ---------------------------------------------------------------------------
def missed_bookings_queryset(*, now=None, settings_obj=None):
    """Bookings the guest booked but never arrived for.

    A booking qualifies only when the backend can establish ALL of:

    * it is still CONFIRMED (paid/held) or already flagged NO_SHOW — a
      CHECKED_IN, CHECKED_OUT, CANCELLED or EXPIRED booking never qualifies;
    * the arrival deadline has passed. That deadline is the hotel's check-out
      time on the check-in date: the guest had the whole arrival day, and only
      once the stay's first day is over is a no-show established.

    A legitimately checked-in guest can never appear here because CHECKED_IN /
    CHECKED_OUT are excluded outright.
    """
    settings_obj = settings_obj or HotelSettings.get_settings()
    now = now or timezone.now()
    today = hotel_today()

    qs = (
        Booking.objects.select_related("guest", "room_type")
        .prefetch_related(
            Prefetch("room_assignments",
                     queryset=BookingRoom.objects.select_related("room"))
        )
        .filter(status__in=(Booking.Status.CONFIRMED, Booking.Status.NO_SHOW))
    )

    # Deadline: end of the check-in day (hotel check-out time on that date).
    deadline_passed = Q(check_in__lt=today)
    if now.time() >= settings_obj.check_out_time:
        deadline_passed |= Q(check_in=today)
    return qs.filter(deadline_passed).filter(checked_in_at__isnull=True).order_by("check_in")


def late_arrival_bookings_queryset(*, today=None):
    """Confirmed multi-night bookings that can STILL be checked in late.

    The guest missed the first night but the stay is not over, so the front
    desk must be able to welcome them. Qualifying bookings have:

    * a check-in date that has passed;
    * a check-out date that has not (arrival is still inside the booked range);
    * status CONFIRMED (never cancelled/expired/no-show/checked-out);
    * no check-in recorded yet;
    * more than one night.

    This deliberately overlaps ``missed_bookings_queryset``: the same booking
    is both "did not arrive on time" and "can still be rescued", and the two
    desk tables answer different questions.
    """
    today = today or hotel_today()
    return (
        Booking.objects.select_related("guest", "room_type")
        .prefetch_related(
            Prefetch("room_assignments",
                     queryset=BookingRoom.objects.select_related("room"))
        )
        .filter(
            status=Booking.Status.CONFIRMED,
            checked_in_at__isnull=True,
            check_in__lt=today,
            check_out__gte=today,
        )
        .exclude(check_out=F("check_in") + timedelta(days=1))
        .order_by("check_in")
    )


@transaction.atomic
def reschedule_booking(booking: Booking, *, check_in, check_out, staff_user, request=None):
    """Move a no-show/confirmed booking to new dates, re-checking availability.

    Preserves the SAME booking (and therefore its payment history): nothing new
    is created. Physical rooms are re-assigned through the authoritative
    availability engine, so overbooking is impossible and multi-room bookings
    keep their full room count.

    Money is never silently changed: the stay is re-priced and the difference is
    reported to the caller, but ``amount_paid`` and every historical payment row
    are left untouched.
    """
    booking = (
        Booking.objects.select_for_update()
        .select_related("guest", "room_type")
        .get(pk=booking.pk)
    )
    if booking.status not in (Booking.Status.CONFIRMED, Booking.Status.NO_SHOW):
        raise BookingStateError(
            f"A booking with status {booking.get_status_display()} cannot be rescheduled."
        )

    settings_obj = HotelSettings.get_settings()
    # Staff rules: a reschedule may legitimately start today.
    nights = pricing.validate_stay_dates(
        check_in, check_out, for_staff=True, settings_obj=settings_obj
    )
    if check_in == booking.check_in and check_out == booking.check_out:
        raise InvalidDatesError("The new dates are the same as the current booking dates.")

    previous = {
        "check_in": booking.check_in,
        "check_out": booking.check_out,
        "status": booking.status,
        "total_amount": booking.total_amount,
        "discount_amount": booking.discount_amount,
        "rooms": [a.room.room_number for a in booking.room_assignments.select_related("room")],
    }
    previous_due = booking.amount_due
    rooms_needed = booking.number_of_rooms

    # Lock the room type, then re-check inventory for the NEW window while
    # ignoring this booking's own current assignments.
    RoomType.objects.select_for_update().get(pk=booking.room_type_id)
    available_rooms = availability.available_rooms_queryset(
        room_type=booking.room_type,
        check_in=check_in,
        check_out=check_out,
        for_update=True,
        exclude_booking_id=booking.pk,
    )
    # Staff bookings can contain a specifically promised room. Older records do
    # not record whether it was chosen manually, so retain all existing staff
    # assignments rather than silently replacing one on a date change.
    staff_booking = booking.source in (Booking.Source.WALK_IN, Booking.Source.PHONE)
    assignments = list(booking.room_assignments.select_related("room").select_for_update()) if staff_booking else []
    if staff_booking and len(assignments) != rooms_needed:
        raise RoomUnavailableError("This booking has incomplete room assignments. Assign the rooms explicitly before changing dates.")
    if staff_booking:
        available_by_id = {room.pk: room for room in available_rooms}
        unavailable = [
            a.room.room_number for a in assignments
            if a.room_id not in available_by_id
        ]
        if unavailable:
            raise RoomUnavailableError(
                "The assigned room(s) " + ", ".join(unavailable) +
                " are unavailable for the new dates. Choose different dates or change the room explicitly."
            )
        free_rooms = [available_by_id[a.room_id] for a in assignments]
    else:
        free_rooms = list(available_rooms[:rooms_needed])
    if len(free_rooms) < rooms_needed:
        raise RoomUnavailableError(
            f"Only {len(free_rooms)} room(s) of this type are available for the new dates; "
            f"{rooms_needed} are required."
        )

    # Re-price the stay on the backend. The guest discount/offer decision runs
    # through the SAME authoritative pricing path as a new booking.
    quote = pricing.calculate_quote(
        room_type=booking.room_type, check_in=check_in, check_out=check_out,
        rooms=rooms_needed, adults=booking.adults, children=booking.children,
        settings_obj=settings_obj, for_staff=True, guest=booking.guest,
    )
    # A reschedule must not withdraw a discount the guest was already granted.
    # ``calculate_quote`` only grants what the guest/offer qualifies for TODAY,
    # so a personal discount that has since been deactivated or expired (or a
    # fixed amount recorded on the booking) disappeared and the guest was
    # re-billed at full rate. The terms already granted travel with the
    # booking; only the arithmetic on the new stay is recalculated, once.
    carried_discount = pricing.carried_discount_for_booking(booking)
    if carried_discount is not None:
        quote = pricing.apply_carried_discount(quote, carried_discount)

    if staff_booking:
        booking.room_assignments.update(check_in=check_in, check_out=check_out)
    else:
        removed = list(booking.room_assignments.all())
        _release_assignment_nights_for_delete(booking, removed)
        booking.room_assignments.all().delete()
        BookingRoom.objects.bulk_create([
            BookingRoom(booking=booking, room=room, check_in=check_in, check_out=check_out)
            for room in free_rooms
        ])

    booking.check_in = check_in
    booking.check_out = check_out
    booking.price_per_night = quote.price_per_night
    booking.subtotal = quote.subtotal
    booking.discount_amount = quote.discount
    booking.extra_guest_fee_amount = quote.extra_guest_fee
    booking.tax_amount = quote.tax
    booking.fee_amount = quote.service_fee
    booking.total_amount = quote.total
    # A rescheduled no-show becomes a live reservation again.
    booking.status = Booking.Status.CONFIRMED
    booking.save(update_fields=[
        "check_in", "check_out", "price_per_night", "subtotal", "discount_amount",
        "extra_guest_fee_amount", "tax_amount", "fee_amount", "total_amount",
        "status", "updated_at",
    ])
    booking.refresh_from_db()
    from .room_pricing_service import rebuild_current_nights
    rebuild_current_nights(
        booking, actor=staff_user, source="RESCHEDULE",
        source_reference=f"reschedule:{booking.booking_reference}",
    )

    balance_due = booking.amount_due
    overpaid = max(
        Decimal(booking.amount_paid or 0) - Decimal(booking.total_amount or 0),
        Decimal("0.00"),
    )

    log_action(
        actor=staff_user,
        action="BOOKING_RESCHEDULED",
        instance=booking,
        changes={
            "check_in": [str(previous["check_in"]), str(booking.check_in)],
            "check_out": [str(previous["check_out"]), str(booking.check_out)],
            "status": [previous["status"], booking.status],
            "total_amount": [str(previous["total_amount"]), str(booking.total_amount)],
            "discount_amount": [str(previous["discount_amount"]), str(booking.discount_amount)],
            "amount_due": [str(previous_due), str(booking.amount_due)],
        },
        metadata={
            "reference": booking.booking_reference,
            # Evidence of the discount that was carried across the date change:
            # where the terms came from, who approved them and what they are
            # worth on the NEW stay. The original grant is never rewritten.
            "discount_preserved": (
                carried_discount.to_evidence() if carried_discount is not None else {}
            ),
            "discount_applied": str(booking.discount_amount),
            "previous_rooms": previous["rooms"],
            "new_rooms": [r.room_number for r in free_rooms],
            "balance_due": str(balance_due),
            "overpaid_amount": str(overpaid),
        },
        request=request,
        summary=(
            f"Booking {booking.booking_reference} rescheduled "
            f"{previous['check_in']}→{previous['check_out']} to {check_in}→{check_out}"
        ),
    )
    notify_staff(
        type="BOOKING_UPDATED",
        title=f"Booking {booking.booking_reference} rescheduled",
        message=(
            f"{booking.guest.full_name} moved to {check_in} → {check_out} "
            f"({nights} night(s)), rooms "
            f"{', '.join(r.room_number for r in free_rooms)}."
        ),
        link=staff_booking_link(booking),
    )
    if booking.guest.user_id:
        notify_users(
            [booking.guest.user], type="BOOKING_UPDATED",
            title=f"Booking {booking.booking_reference} rescheduled",
            message=f"Your stay has been moved to {check_in} → {check_out}.",
            link=guest_booking_link(booking),
        )

    booking.reschedule_result = {
        "previous_discount_amount": str(previous["discount_amount"]),
        "discount_amount": str(booking.discount_amount),
        "discount_preserved": (
            carried_discount.to_evidence() if carried_discount is not None else None
        ),
        "previous_check_in": previous["check_in"].isoformat(),
        "previous_check_out": previous["check_out"].isoformat(),
        "previous_rooms": previous["rooms"],
        "new_rooms": [r.room_number for r in free_rooms],
        "balance_due": str(balance_due),
        "overpaid_amount": str(overpaid),
    }
    logger.info(
        "Booking rescheduled: %s %s→%s by staff %s",
        booking.booking_reference, check_in, check_out, staff_user.id,
    )
    return booking
