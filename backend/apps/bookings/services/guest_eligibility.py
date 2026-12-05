# apps/bookings/services/guest_eligibility.py
"""ONE authoritative rule for "may this guest be charged to a room / folio?".

Issue 4 of the December repair: Mini Mart, POS and Room Service were offering
guests who were not actually staying in the hotel — future reservations, unpaid
pending holds, cancelled/no-show bookings and guests who had already checked
out. Charging any of those to a "room" produced a receivable against a stay
that does not exist operationally.

The rule is derived from OPERATIONAL state, not from a single status column:

    ELIGIBLE  ⇔  there is a Stay that is
                   * status == IN_HOUSE                       (really checked in)
                 and the Stay's Booking is not
                   * CANCELLED / NO_SHOW / EXPIRED / CHECKED_OUT
                 and the guest still physically occupies a room:
                   * either the stay has NO StayRoom rows at all (a legacy
                     in-house row written before room-level occupancy records
                     existed — the booking's own room assignment is the
                     evidence), or
                   * at least one StayRoom is neither released nor individually
                     checked out (every room released means the guest left).
                 and the expected departure has not already passed
                   (a stale in-house row whose departure date went by is not a
                    live occupancy for a NEW charge — see ``stale_grace_days``).

Every picker (``/reception/guests/``, ``/pos/room-service-stays/``) and every
write path (Mini Mart room charge, POS room-service order) goes through this
module, so a hand-crafted request cannot bypass the list by posting a guest id
or a stay id directly. The lookups are bounded, index-friendly and share the
same predicate, which is also what the regression tests pin.
"""
from __future__ import annotations

from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from apps.bookings.models import Booking
from apps.core.utils import hotel_today
from apps.stays.models import Stay, StayRoom

#: Booking states that can never back a live room charge.
INELIGIBLE_BOOKING_STATUSES = (
    Booking.Status.CANCELLED,
    Booking.Status.NO_SHOW,
    Booking.Status.EXPIRED,
    Booking.Status.CHECKED_OUT,
)

#: How long an in-house stay may run past its expected departure before it stops
#: being eligible for NEW charges. Reception frequently completes a checkout a
#: few minutes (or a night-catch-up) late; refusing immediately would block a
#: legitimate late departure, while never expiring it lets a stale row that the
#: night audit has not yet swept accept charges for a guest who has left.
STALE_GRACE_DAYS = 1


def stale_cutoff_date():
    """The earliest ``expected_departure`` still treated as live occupancy."""
    return hotel_today() - timedelta(days=STALE_GRACE_DAYS)


def eligible_stays(*, search: str = ""):
    """QuerySet of stays that may be charged to a room right now.

    Ordered by expected departure then pk so pickers are stable. ``search``
    narrows on guest name/e-mail/phone, stay reference, booking reference and
    occupied room number (one bounded query thanks to ``prefetch_related`` in
    the caller).
    """
    active_rooms = StayRoom.objects.filter(
        released_at__isnull=True,
        actual_check_out_at__isnull=True,
    )
    queryset = (
        Stay.objects.filter(status=Stay.Status.IN_HOUSE)
        .exclude(booking__status__in=INELIGIBLE_BOOKING_STATUSES)
        .filter(expected_departure__gte=stale_cutoff_date())
        # A stay whose rooms have ALL been released is over, whatever the
        # status column still says. A stay with no occupancy rows at all is a
        # legacy in-house row and stays eligible (see the module docstring).
        .filter(
            Q(stay_rooms__isnull=True)
            | Q(stay_rooms__released_at__isnull=True, stay_rooms__actual_check_out_at__isnull=True)
        )
        .distinct()
    )
    term = " ".join(str(search or "").split())[:120]
    if term:
        for part in term.split():
            queryset = queryset.filter(
                Q(guest__first_name__icontains=part)
                | Q(guest__last_name__icontains=part)
                | Q(guest__email__icontains=part)
                | Q(guest__phone__icontains=part)
                | Q(reference__icontains=part)
                | Q(booking__booking_reference__icontains=part)
                | Q(stay_rooms__room__room_number__icontains=part)
            ).distinct()
    return queryset.select_related("booking", "guest").prefetch_related(
        "stay_rooms__room"
    ).order_by("expected_departure", "pk")


def eligible_guests(*, search: str = ""):
    """Guest rows (one per in-house stay) for the desk's guest pickers.

    Each row carries the eligible stays of that guest so the existing
    ``reception-services.js`` guest → booking → room cascade keeps working
    unchanged, but only in-house stays are ever offered.
    """
    rows = []
    seen = set()
    for stay in eligible_stays(search=search):
        rooms = sorted(
            {
                occupancy.room.room_number
                for occupancy in stay.stay_rooms.all()
                if occupancy.released_at is None and occupancy.room_id
            }
        )
        key = (stay.guest_id, stay.pk)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "id": stay.guest_id,
                "full_name": stay.guest.full_name,
                "email": getattr(stay.guest, "email", "") or "",
                "phone": getattr(stay.guest, "phone", "") or "",
                "stay_id": stay.pk,
                "stay_reference": stay.reference,
                "bookings": [
                    {
                        "id": stay.booking_id,
                        "reference": stay.booking.booking_reference,
                        "status": stay.booking.status,
                        "check_in": stay.expected_arrival,
                        "check_out": stay.expected_departure,
                        "rooms": rooms,
                    }
                ],
            }
        )
    return rows


def _live_stay_q():
    return (
        Q(status=Stay.Status.IN_HOUSE)
        & ~Q(booking__status__in=INELIGIBLE_BOOKING_STATUSES)
        & Q(expected_departure__gte=stale_cutoff_date())
    )


def is_eligible_stay(stay) -> tuple[bool, str]:
    """``(True, "")`` when this Stay may take a new room charge, else the reason."""
    if stay is None:
        return False, "Select the in-house guest and their current booking."
    if stay.status != Stay.Status.IN_HOUSE:
        # Phrased with "in-house" on purpose: it is the hotel's own term for a
        # checked-in guest, and existing staff-facing messages/tests match it.
        return False, "Only an in-house guest who is currently checked in can be charged to a room."
    if stay.booking_id and stay.booking.status in INELIGIBLE_BOOKING_STATUSES:
        return False, "This booking is no longer active, so the guest cannot be charged to a room."
    if stay.expected_departure and stay.expected_departure < stale_cutoff_date():
        return False, (
            "This stay's expected departure date has passed and it has not been "
            "extended, so it cannot be charged to a room. Complete the checkout or "
            "extend the stay first."
        )
    occupancies = stay.stay_rooms.all()
    if occupancies and not any(
        row.released_at is None and row.actual_check_out_at is None for row in occupancies
    ):
        return False, (
            "Every room on this stay has already been released, so the guest is no "
            "longer in house and cannot be charged to a room."
        )
    return True, ""


def eligible_stay_for_booking(booking):
    """Return the live Stay of a booking, or ``(None, reason)``."""
    if booking is None:
        return None, "Select the in-house guest and their booking."
    stay = Stay.objects.filter(booking=booking).first()
    if stay is None:
        return None, "This guest has not checked in, so there is no folio to charge."
    ok, reason = is_eligible_stay(stay)
    if not ok:
        return None, reason
    return stay, ""


def eligible_stay_ids_queryset():
    """Stay ids that are eligible right now (usable inside an ``__in`` filter)."""
    return (
        Stay.objects.filter(_live_stay_q())
        .filter(
            Q(stay_rooms__isnull=True)
            | Q(stay_rooms__released_at__isnull=True, stay_rooms__actual_check_out_at__isnull=True)
        )
        .values_list("pk", flat=True)
        .distinct()
    )


def now_iso():
    """Small helper so callers stamp picker payloads with a server timestamp."""
    return timezone.now().isoformat()
