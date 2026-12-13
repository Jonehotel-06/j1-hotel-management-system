# apps/bookings/views_admin.py
"""Staff booking & guest management endpoints (/api/admin/...)."""
import hashlib
import json
import logging
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Count, Max, Prefetch, Q
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import generics, status
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import (
    BookingAccess,
    BookingManageAccess,
    BookingReadAccess,
    HasCapability,
    IsManagerOrAdmin,
    IsStaffRole,
)
from apps.core.responses import success_response
from apps.core.utils import money
from apps.core.serializers import EmptySerializer
from apps.core.emails import send_email_safe
from apps.rooms.models import Room

from .models import Booking, BookingExtension, BookingRoom, Guest
from .serializers_admin import (
    AdminBookingCreateSerializer,
    AdminRoomGuestsSerializer,
    AdminBookingDetailSerializer,
    AdminBookingListSerializer,
    AdminBookingModifySerializer,
    AdminGuestDetailSerializer,
    AdminGuestListSerializer,
    AdminGuestUpdateSerializer,
    AssignRoomSerializer,
    CrossTypeRoomChangeSerializer,
    BookingExtensionConfirmSerializer,
    BookingExtensionQuoteSerializer,
    BookingExtensionSerializer,
    LateArrivalBookingSerializer,
    MissedBookingSerializer,
    RecordActionSerializer,
    RescheduleBookingSerializer,
    SettleGuestBalanceSerializer,
)
from .serializers import ReceiptSerializer
from .services import availability, booking_service, extension_service
from .services.receipt_email import render_receipt_email

logger = logging.getLogger("apps")


def _with_room_arrival_counts(queryset):
    """Count arrived / still-expected rooms per booking in the SAME query.

    ``distinct=True`` keeps the counts exact on the views that join payments or
    room occupants for search, where a plain Count would multiply rows.
    """
    return queryset.annotate(
        rooms_checked_in_count=Count(
            "room_assignments",
            filter=Q(room_assignments__checked_in_at__isnull=False),
            distinct=True,
        ),
        rooms_awaiting_count=Count(
            "room_assignments",
            filter=Q(
                room_assignments__checked_in_at__isnull=True,
                room_assignments__not_arrived_at__isnull=True,
            ),
            distinct=True,
        ),
    )


def _admin_booking_queryset():
    return _with_room_arrival_counts(
        Booking.objects.select_related("guest", "room_type", "offer")
        .prefetch_related(
            Prefetch(
                "room_assignments",
                queryset=BookingRoom.objects.select_related("room").prefetch_related("occupants"),
                to_attr="_assignments",
            )
        )
        .order_by("-created_at")
    )


def apply_booking_search(queryset, search):
    """Operational "find it from any scrap of information" search.

    Staff should not need to know which column holds the value, so one term is
    matched against every identifier a receptionist would realistically type:
    booking reference, guest name (single token OR full name across first +
    last), email, phone, physical room number, room type, and the references of
    any payment/receipt recorded against the booking.

    Matching is case-insensitive and partial. Multi-word input is ANDed across
    the guest's name parts so "john doe" finds John Doe without also matching
    every guest whose surname is Doe.
    """
    if not search:
        return queryset
    term = str(search).strip()
    if not term:
        return queryset

    base = (
        Q(booking_reference__icontains=term)
        | Q(guest__first_name__icontains=term)
        | Q(guest__last_name__icontains=term)
        | Q(guest__email__icontains=term)
        | Q(guest__phone__icontains=term)
        # The desk often knows only the email of the person in room 3.
        | Q(room_assignments__occupants__email__icontains=term)
        | Q(room_assignments__occupants__full_name__icontains=term)
        | Q(room_type__name__icontains=term)
        | Q(room_type__slug__icontains=term)
        | Q(room_assignments__room__room_number__icontains=term)
        | Q(payments__reference__icontains=term)
        | Q(payments__transaction_id__icontains=term)
    )
    tokens = [t for t in term.split() if t]
    if len(tokens) > 1:
        # "amina yusuf" → every token must appear somewhere in the guest's
        # name. ORed with the whole-string match so a free-text value such as
        # an address is never lost when the term happens to contain a space.
        name_q = Q()
        for token in tokens:
            name_q &= (Q(guest__first_name__icontains=token) | Q(guest__last_name__icontains=token))
        queryset = queryset.filter(base | name_q)
    else:
        queryset = queryset.filter(base)

    # The payment/assignment joins can match a booking more than once.
    return queryset.distinct()


@extend_schema(tags=["Admin · Bookings"])
class AdminBookingListCreateView(generics.ListCreateAPIView):
    permission_classes = [BookingAccess]

    def get_serializer_class(self):
        return AdminBookingCreateSerializer if self.request.method == "POST" else AdminBookingListSerializer

    def get_queryset(self):
        # Fallback sweep (throttled to once a minute via the cache): keeps the
        # staff console truthful about expired unpaid holds even when the
        # Celery beat/worker pair is not running. Celery remains the primary
        # expiration driver; this is a cheap no-op between intervals.
        booking_service.maybe_expire_stale_pending_bookings()
        qs = _admin_booking_queryset()
        params = self.request.query_params
        if status_param := params.get("status"):
            # Accept comma-separated statuses for operational screens (for
            # example CONFIRMED,CHECKED_IN) without loading all bookings.
            statuses = [value.strip().upper() for value in status_param.split(",") if value.strip()]
            qs = qs.filter(status__in=statuses) if len(statuses) > 1 else qs.filter(status=statuses[0])
        if payment_status := params.get("payment_status"):
            qs = qs.filter(payment_status=payment_status.upper())
        if source := params.get("source"):
            qs = qs.filter(source=source.upper())
        if room_type := params.get("room_type"):
            qs = qs.filter(Q(room_type__slug=room_type) | Q(room_type__pk=room_type if str(room_type).isdigit() else -1))
        if date_from := params.get("date_from"):
            qs = qs.filter(check_in__gte=date_from)
        if date_to := params.get("date_to"):
            qs = qs.filter(check_in__lte=date_to)
        if check_in_on := params.get("check_in"):
            qs = qs.filter(check_in=check_in_on)
        if check_out_on := params.get("check_out"):
            qs = qs.filter(check_out=check_out_on)
        qs = apply_booking_search(qs, params.get("search"))
        ordering = params.get("ordering", "-created_at")
        allowed = {"created_at", "-created_at", "check_in", "-check_in", "check_out", "-check_out", "total_amount", "-total_amount"}
        if ordering in allowed:
            qs = qs.order_by(ordering)
        return qs

    def list(self, request, *args, **kwargs):
        """List bookings, resolving guest folio charges for the page in one query."""
        from apps.finance.services.folio_service import booking_folio_charge_map

        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        rows = list(page) if page is not None else list(queryset)
        context = self.get_serializer_context()
        context["folio_charge_map"] = booking_folio_charge_map(
            booking_ids=[booking.pk for booking in rows]
        )
        serializer = self.get_serializer(rows, many=True, context=context)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        booking = booking_service.create_booking(
            room_type_value=data["room_type"],
            check_in=data["check_in"],
            check_out=data["check_out"],
            rooms=data["rooms"],
            adults=data["adults"],
            children=data["children"],
            offer_code=data.get("offer_code") or None,
            special_requests=data.get("special_requests", ""),
            internal_notes=data.get("internal_notes", ""),
            user=None,
            guest_data=data.get("guest") or {},
            guest_id=data.get("guest_id"),
            source=data["source"],
            require_payment=data["status"] == Booking.Status.PENDING,
            actor=request.user,
            request=request,
            room_id=data.get("room_id"),
            room_guests=data.get("room_guests") or None,
        )
        logger.info("Staff %s created manual booking %s", request.user.id, booking.booking_reference)
        substitution = getattr(booking, "room_substitution", None)
        hydrated = _get_admin_booking(booking.booking_reference) or booking
        payload = AdminBookingDetailSerializer(
            hydrated, context=_booking_detail_context(request, hydrated)
        ).data
        if substitution:
            payload["room_substitution"] = substitution
        return success_response(
            payload,
            message="Booking created.",
            status=status.HTTP_201_CREATED,
        )


def _booking_detail_context(request, booking):
    """Serializer context carrying the guest's batched folio-charge balance."""
    from apps.finance.services.folio_service import booking_folio_charge_map

    return {
        "request": request,
        "folio_charge_map": booking_folio_charge_map(booking_ids=[booking.pk]),
    }


def _get_admin_booking(lookup):
    booking = _admin_booking_queryset().filter(
        Q(booking_reference=lookup) | Q(pk=lookup if str(lookup).isdigit() else -1)
    ).first()
    if booking is None:
        raise NotFound()
    return booking


@extend_schema(tags=["Admin · Bookings"])
class AdminBookingDetailView(APIView):
    permission_classes = [BookingAccess]
    serializer_class = AdminBookingDetailSerializer  # for schema introspection

    def get(self, request, lookup):
        booking = _get_admin_booking(lookup)
        return success_response(
            AdminBookingDetailSerializer(booking, context=_booking_detail_context(request, booking)).data
        )

    def patch(self, request, lookup):
        booking = _get_admin_booking(lookup)
        serializer = AdminBookingModifySerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        booking = booking_service.modify_booking(
            booking, staff_user=request.user, data=serializer.validated_data, request=request
        )
        booking = _get_admin_booking(booking.booking_reference)
        return success_response(
            AdminBookingDetailSerializer(booking, context=_booking_detail_context(request, booking)).data,
            message="Booking updated.",
        )


class _BookingActionView(APIView):
    # confirm / cancel / check-in / check-out / no-show / assign-room.
    # A read grant is not sufficient: these endpoints change a reservation.
    permission_classes = [BookingManageAccess]
    # NOTE: do NOT define an `action` attribute on this class — spectacular
    # introspection reads `view.action` (ViewSet concept) and crashes when it
    # is a non-string leftover like `action = None`.
    serializer_class = RecordActionSerializer

    def post(self, request, lookup):
        booking = _get_admin_booking(lookup)
        serializer = RecordActionSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        return self.perform(booking, request, serializer.validated_data)


@extend_schema(tags=["Admin · Bookings"], summary="Confirm a pending booking (pay at hotel)")
class AdminBookingConfirmView(_BookingActionView):
    def perform(self, booking, request, data):
        booking = booking_service.confirm_manual_booking(booking, staff_user=request.user, request=request)
        return success_response(message="Booking confirmed.",
                                data={"booking_reference": booking.booking_reference, "status": booking.status})


@extend_schema(tags=["Admin · Bookings"], summary="Staff-cancel a booking")
class AdminBookingCancelView(_BookingActionView):
    permission_classes = [IsManagerOrAdmin]
    def perform(self, booking, request, data):
        booking = booking_service.cancel_booking(
            booking, reason=data.get("reason", ""), by_user=request.user, staff=True, request=request
        )
        return success_response(message="Booking cancelled.",
                                data={"booking_reference": booking.booking_reference, "status": booking.status})


@extend_schema(tags=["Admin · Bookings"], summary="Check a guest in")
class AdminBookingCheckInView(_BookingActionView):
    def perform(self, booking, request, data):
        booking = booking_service.check_in_booking(booking, staff_user=request.user, request=request)
        return success_response(
            {
                "booking_reference": booking.booking_reference,
                "status": booking.status,
                "checked_in_at": booking.checked_in_at,
            },
            message="Guest checked in.",
        )


@extend_schema(tags=["Admin · Bookings"], summary="Check a guest out")
class AdminBookingCheckOutView(_BookingActionView):
    def perform(self, booking, request, data):
        booking = booking_service.check_out_booking(
            booking,
            staff_user=request.user,
            allow_balance_due=data.get("allow_balance_due", False),
            request=request,
        )
        # Audit D4: the desk must leave checkout knowing the whole debt, not
        # just the room part — the folio keeps restaurant/bar/other charges.
        from apps.finance.services.folio_service import (
            booking_folio_charge_balance,
            booking_outstanding_balance,
        )

        # BATCH 01 (task 7). `outstanding_balance` is clamped at zero, so a
        # guest who overpaid used to leave looking settled. The credit the
        # hotel owes back is now reported next to it.
        from apps.finance.services.guest_receivables_service import booking_balance_detail

        folio_charge_balance = booking_folio_charge_balance(booking=booking)
        detail = booking_balance_detail(
            booking=booking, folio_charge_balance=folio_charge_balance
        )
        return success_response(
            {
                "booking_reference": booking.booking_reference,
                "status": booking.status,
                "checked_out_at": booking.checked_out_at,
                "amount_due": money(booking.amount_due),
                "amount_paid": money(booking.amount_paid),
                "folio_charges": money(folio_charge_balance),
                "outstanding_balance": money(
                    booking_outstanding_balance(
                        booking=booking, folio_charge_balance=folio_charge_balance
                    )
                ),
                "credit_balance": detail["credit_balance"],
                "signed_balance": detail["signed_balance"],
                "currency": booking.currency,
            },
            message="Guest checked out.",
        )


@extend_schema(tags=["Admin · Bookings"], summary="Folio and gate-clearance summary for a booking")
def _folio_clearance_payload(booking, *, user=None):
    """The check-out desk's single read of the guest's bill and gate clearance.

    Money is STATED, never implied:

      * ``accommodation`` is the stay projection (total / paid / due);
      * ``charges`` / ``credits`` are the immutable folio postings for everything
        the guest consumed on top of the stay (restaurant, bar, room service,
        laundry) together with the discounts, adjustments, reversals and
        payments that settle THEM. Money that settles the accommodation is
        listed separately in ``accommodation_settlements`` and is deliberately
        NOT netted here: the accommodation block above already reports it, and
        netting it twice is what let a fully paid room hide an unpaid laundry
        charge;
      * ``unpaid_requests`` lists request-linked money that is NOT on the folio
        yet (unbilled in-house laundry, a delivered-but-uncharged room-service
        order) together with the action that clears it, so nothing the guest
        consumed can be missing from the figure the desk collects;
      * ``amount_to_settle`` is that figure: the folio's outstanding balance plus
        everything still unbilled;
      * ``gate_pass_allowed`` is False while ANY of it is outstanding or a
        request is still open, so a gate pass can never tell the gate that "all
        bills are cleared" while the guest still owes the hotel money or is
        waiting on a request.

    Capability-gated by the caller: viewing a guest's folio is the existing
    ``folio.view`` privilege, not a general booking grant.
    """
    from decimal import Decimal

    from apps.accounts.capabilities import has_capability
    from apps.finance.models import FinancialTransaction, FolioPosting
    from apps.finance.services.folio_service import (
        booking_folio_charge_balance,
        booking_outstanding_balance,
    )
    from apps.guest_services.models import LaundryOrder, ServiceRequest
    from apps.pos.models import PosOrder

    postings = (
        FolioPosting.objects.filter(folio__booking=booking)
        .exclude(transaction__type=FinancialTransaction.Type.ACCOMMODATION_CHARGE)
        .filter(transaction__status=FinancialTransaction.Status.POSTED)
        .select_related("transaction")
        .order_by("business_date", "created_at", "pk")
    )
    charges: list[dict] = []
    credits: list[dict] = []
    accommodation_settlements: list[dict] = []
    for posting in postings:
        row = {
            "date": posting.business_date.isoformat() if posting.business_date else "",
            "description": posting.description or posting.get_kind_display(),
            "kind": posting.kind,
            "amount": money(posting.amount),
            "source_reference": posting.source_reference or "",
            "transaction_reference": posting.transaction.reference if posting.transaction_id else "",
        }
        if posting.settles == FolioPosting.Settles.ACCOMMODATION:
            # Money that settles the room. It is shown (the desk must be able to
            # see where the guest's payment went) but it is NOT part of the
            # folio-charge balance: that money is already counted as
            # accommodation paid above.
            accommodation_settlements.append({**row, "settles": posting.settles})
            continue
        (charges if posting.effect == FolioPosting.Effect.DEBIT else credits).append(row)

    folio_balance = booking_folio_charge_balance(booking=booking)
    outstanding = booking_outstanding_balance(booking=booking, folio_charge_balance=folio_balance)
    try:
        stay = booking.stay
    except Exception:  # noqa: BLE001 - a booking without a stay has no folio liabilities
        stay = None

    unbilled_laundry: list[dict] = []
    unpaid_requests: list[dict] = []
    open_requests: list[dict] = []
    if stay is not None:
        for order in (
            LaundryOrder.objects.filter(stay=stay, financial_transaction__isnull=True)
            .exclude(status=LaundryOrder.Status.CANCELLED)
            .order_by("created_at")
        ):
            row = {
                "reference": order.reference,
                "kind": "LAUNDRY",
                "description": f"Laundry {order.reference}",
                "status": order.status,
                "amount": money(order.total_amount),
            }
            unbilled_laundry.append(
                {"reference": order.reference, "status": order.status,
                 "total_amount": money(order.total_amount)}
            )
            unpaid_requests.append({**row, "billed": False, "action": "BILL_AND_SETTLE"})
        # Delivered food/drink charged to the room is billed to the folio when it
        # is delivered. If an order somehow has no charge transaction it is still
        # a liability — state it rather than let the desk hand over a bill that
        # is short of what the guest consumed.
        from apps.pos.services.order_classification import exclude_minimart_orders

        for order in (
            # A Mini Mart sale is settled by the Mini Mart module: a walk-in
            # sale carries its own tender (or none is owed), and a folio-charged
            # sale posts its receivable through the same charge path room
            # service uses. It must never be re-billed from a checkout
            # clearance list, and it must never read as a Room Service request.
            exclude_minimart_orders(
                PosOrder.objects.filter(stay=stay, charge_transaction__isnull=True)
            )
            .exclude(status__in=[PosOrder.Status.CANCELLED, PosOrder.Status.VOIDED,
                                 PosOrder.Status.DRAFT])
            .order_by("created_at")
        ):
            if ((order.metadata or {}).get("portal_stock_rules") is not None
                    and order.status != PosOrder.Status.DELIVERED):
                # A guest menu request is not a debt until delivery. It stays
                # visible in open_requests and still blocks gate clearance.
                continue
            unpaid_requests.append(
                {
                    "reference": order.reference,
                    "kind": "ROOM_SERVICE",
                    "description": f"{order.get_mode_display()} {order.reference}",
                    "status": order.status,
                    "amount": money(order.total_amount),
                    "billed": False,
                    "action": "BILL_AND_SETTLE",
                }
            )
        open_requests = [
            {"reference": req.reference, "category": req.category, "status": req.status,
             "summary": req.summary}
            for req in ServiceRequest.objects.filter(stay=stay)
            .exclude(status__in=[
                ServiceRequest.Status.RESOLVED,
                ServiceRequest.Status.CLOSED,
                ServiceRequest.Status.CANCELLED,
            ])
            .order_by("created_at")
        ]

    unbilled_total = sum((Decimal(row["amount"]) for row in unpaid_requests), Decimal("0.00"))
    amount_to_settle = (Decimal(outstanding) + unbilled_total).quantize(Decimal("0.01"))

    blockers: list[dict] = []
    if Decimal(outstanding) > Decimal("0.00"):
        blockers.append({
            "code": "OUTSTANDING_BALANCE",
            "label": "Money owed on the folio",
            "amount": money(outstanding),
        })
    if unbilled_total > Decimal("0.00"):
        blockers.append({
            "code": "UNPAID_REQUESTS",
            "label": "Requests not yet paid for (not on the folio)",
            "amount": money(unbilled_total),
        })
    if open_requests:
        blockers.append({
            "code": "OPEN_REQUESTS",
            "label": "Guest requests still open",
            "count": len(open_requests),
        })

    payable = booking.status in ("PENDING", "CONFIRMED", "CHECKED_IN")
    can_settle = bool(
        user is not None
        and getattr(user, "is_authenticated", False)
        and has_capability(user, "booking.manage")
        and has_capability(user, "payment.capture")
        and payable
        and amount_to_settle > Decimal("0.00")
    )
    settle_blocked_reason = ""
    if not can_settle:
        if not payable:
            settle_blocked_reason = f"A booking with status {booking.get_status_display()} cannot take a desk payment."
        elif amount_to_settle <= Decimal("0.00"):
            settle_blocked_reason = "Nothing is outstanding on this bill."
        else:
            settle_blocked_reason = "Recording money at the desk requires the booking-management and payment-capture permissions."

    return {
        "booking_reference": booking.booking_reference,
        "guest_name": booking.guest.full_name if booking.guest_id else "",
        "room_numbers": [
            assignment.room.room_number
            for assignment in booking.room_assignments.all()
            if assignment.room_id
        ],
        "status": booking.status,
        "check_in": booking.check_in.isoformat() if booking.check_in else "",
        "check_out": booking.check_out.isoformat() if booking.check_out else "",
        "currency": booking.currency,
        "accommodation": {
            "total_amount": money(booking.total_amount),
            "amount_paid": money(booking.amount_paid),
            "amount_due": money(booking.amount_due),
        },
        "charges": charges,
        "credits": credits,
        "charges_total": money(sum((Decimal(row["amount"]) for row in charges), Decimal("0.00"))),
        "credits_total": money(sum((Decimal(row["amount"]) for row in credits), Decimal("0.00"))),
        # Money that SETTLES the accommodation, kept out of the folio-charge
        # balance above and reported here instead, so the desk can still see
        # where the guest's room payment went.
        "accommodation_settlements": accommodation_settlements,
        "accommodation_settlements_total": money(
            sum((Decimal(row["amount"]) for row in accommodation_settlements), Decimal("0.00"))
        ),
        "folio_balance": money(folio_balance),
        "outstanding_balance": money(outstanding),
        "cleared": outstanding == Decimal("0.00"),
        "unbilled_laundry": unbilled_laundry,
        "open_requests": open_requests,
        # --- the bill the desk must collect, and what blocks the gate ---------
        "unpaid_requests": unpaid_requests,
        "unpaid_requests_total": money(unbilled_total),
        "amount_to_settle": money(amount_to_settle),
        "gate_pass_allowed": not blockers,
        "gate_pass_blockers": blockers,
        "can_settle": can_settle,
        "settle_blocked_reason": settle_blocked_reason,
    }


@extend_schema(tags=["Admin · Bookings"], summary="Check-out folio and gate clearance for a booking")
@extend_schema(
    tags=["Admin · Bookings"],
    summary="Record the guests staying in each room of a multi-room booking",
)
class AdminBookingRoomGuestsView(APIView):
    """GET/PUT the per-room guest list.

    The booking contact is the guest of the reservation; this endpoint records
    the people in the other rooms so each of them can sign in to the guest
    portal with their own address and raise their own service requests. It is
    also the record the desk uses to answer "who was supposed to be in Room 3?".
    """

    permission_classes = [BookingManageAccess]
    serializer_class = AdminRoomGuestsSerializer

    def get(self, request, lookup):
        booking = _get_admin_booking(lookup)
        return success_response(
            AdminBookingDetailSerializer(booking, context=_booking_detail_context(request, booking)).data
        )

    def put(self, request, lookup):
        booking = _get_admin_booking(lookup)
        serializer = AdminRoomGuestsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        booking_service.set_room_guests(
            booking,
            rooms_payload=serializer.validated_data["rooms"],
            staff_user=request.user,
            request=request,
        )
        booking = _get_admin_booking(booking.booking_reference)
        return success_response(
            AdminBookingDetailSerializer(booking, context=_booking_detail_context(request, booking)).data,
            message="Room guests updated.",
        )


@extend_schema(
    tags=["Admin · Bookings"],
    summary="Check in ONE room of a multi-room booking",
)
class AdminBookingRoomCheckInView(APIView):
    """Record the arrival of a single room.

    The whole-booking check-in remains the fast path for a party that arrives
    together; this is for the case the desk actually faces — room 1 is here,
    rooms 2 and 3 are still travelling.
    """

    permission_classes = [BookingManageAccess]
    serializer_class = EmptySerializer

    def post(self, request, lookup, assignment_id):
        booking = _get_admin_booking(lookup)
        booking, assignment, changed = booking_service.check_in_booking_room(
            booking, assignment_id=assignment_id, staff_user=request.user, request=request
        )
        booking = _get_admin_booking(booking.booking_reference)
        return success_response(
            AdminBookingDetailSerializer(booking, context=_booking_detail_context(request, booking)).data,
            message=(
                f"Room {assignment.room.room_number} checked in."
                if changed
                else f"Room {assignment.room.room_number} was already checked in."
            ),
        )


class AdminBookingFolioClearanceView(APIView):
    """Checkout-desk clearance read: what the guest consumed, what was paid,
    whether anything is still owed, and what has not been billed yet — the
    evidence a gate pass is printed from.

    Itemisation comes from the immutable folio postings. Accommodation
    postings are excluded because they are the nightly split of the booking's
    own total (counting them again would double the room), and so is money that
    SETTLES the accommodation: it is already reported as accommodation paid, and
    netting it against unrelated purchases is what produced a negative folio
    balance that hid an unpaid laundry bill. Totals reuse the audit-D4 helpers
    so this read can never disagree with the bookings list or the checkout
    response. Capability-gated: viewing a guest's folio is
    the existing ``folio.view`` privilege, not a general booking grant.
    """

    permission_classes = [HasCapability]
    required_capability = "folio.view"

    def get(self, request, lookup):
        return success_response(_folio_clearance_payload(_get_admin_booking(lookup), user=request.user))


@extend_schema(tags=["Admin · Bookings"], summary="Record the money received for a guest's whole bill")
class AdminBookingSettleBalanceView(APIView):
    """Take payment at the desk for EVERYTHING the guest owes, and show it on the folio.

    Money that a guest owed for their own requests (restaurant, bar, room
    service, laundry) had no way in once the room itself was paid, so the folio
    stayed outstanding and the gate pass stayed blocked. This endpoint settles
    the combined bill in one transaction and answers with the refreshed folio
    read, so the dialog and the gate-pass decision come from the same
    transaction that took the money.

    The ``Payment`` row records the acting staff member: the money is attributed
    to the person who received and recorded it, and cash still requires that
    cashier's own open drawer. Capability-gated on booking management +
    payment capture (the same pair as /api/admin/payments/record/).
    """

    permission_classes = [HasCapability]
    required_capabilities = ("booking.manage", "payment.capture")
    serializer_class = SettleGuestBalanceSerializer

    def post(self, request, lookup):
        from apps.finance.services.payment_collection_service import settle_outstanding_balance
        from apps.payments.serializers import PaymentSerializer

        serializer = SettleGuestBalanceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        booking = _get_admin_booking(lookup)
        payment, breakdown = settle_outstanding_balance(
            booking=booking,
            actor=request.user,
            amount=data["amount"],
            provider=data["provider"],
            notes=data.get("notes", ""),
            request=request,
            include_unbilled=data.get("include_unbilled", True),
            cash_session_reference=data.get("cash_session_reference", ""),
            idempotency_key=data.get("idempotency_key", ""),
            external_reference=data.get("external_reference", ""),
        )
        booking.refresh_from_db()
        payload = PaymentSerializer(payment).data
        payload["receipt_reference"] = payment.reference
        payload["has_receipt"] = True
        payload["settlement"] = breakdown
        payload["recorded_by"] = getattr(request.user, "email", "")
        payload["folio"] = _folio_clearance_payload(booking, user=request.user)
        # A retry on the same slip returns the payment already held rather than
        # taking the money twice. Tell the desk that plainly - "applied to the
        # folio" on a replay reads as a second collection.
        replayed = bool((breakdown or {}).get("replayed")) or bool(
            getattr(payment, "_jone_replayed", False)
        )
        payload["replayed"] = replayed
        return success_response(
            payload,
            message=(
                "This payment was already recorded - nothing was added twice."
                if replayed else "Payment recorded and applied to the folio."
            ),
            status=status.HTTP_201_CREATED,
        )


@extend_schema(tags=["Admin · Bookings"], summary="Mark a booking as no-show")
class AdminBookingNoShowView(_BookingActionView):
    def perform(self, booking, request, data):
        booking = booking_service.mark_no_show(booking, staff_user=request.user, request=request)
        return success_response(message="Booking marked as no-show.",
                                data={"booking_reference": booking.booking_reference, "status": booking.status})


@extend_schema(tags=["Admin · Bookings"], summary="List suitable replacement rooms for an assignment")
class AdminBookingReplacementRoomsView(APIView):
    permission_classes = [BookingManageAccess]

    def get(self, request, lookup, assignment_id):
        booking = _get_admin_booking(lookup)
        assignment = booking.room_assignments.filter(pk=assignment_id).first()
        if assignment is None:
            raise NotFound("Room assignment not found on this booking.")
        if booking.status not in (Booking.Status.PENDING, Booking.Status.CONFIRMED, Booking.Status.CHECKED_IN):
            from apps.core.exceptions import BookingStateError
            raise BookingStateError("Rooms cannot be changed for a closed booking.")
        if booking.status == Booking.Status.PENDING and (not booking.expires_at or booking.expires_at <= timezone.now()):
            from apps.core.exceptions import BookingStateError
            raise BookingStateError("This pending booking no longer holds a room.")
        # "Same type" is relative to the assignment's CURRENT room, not the
        # booking header: after a cross-type move the header type is the
        # original contract and a same-type assignment guard would reject a
        # room of that type.  Keep the two option groups coherent.
        current_type = assignment.room.room_type
        rooms = availability.available_rooms_queryset(
            room_type=current_type, check_in=assignment.check_in, check_out=assignment.check_out,
            exclude_booking_id=booking.pk, exclude_room_ids=booking.room_assignments.values_list("room_id", flat=True),
        ).exclude(status=Room.Status.OCCUPIED)
        from .services import room_pricing_service
        cross_type = room_pricing_service.cross_type_room_options(booking, assignment)
        return success_response({
            "rooms": [
                {
                    "id": room.pk, "room_number": room.room_number, "floor": room.floor,
                    "room_type_id": current_type.pk, "room_type": current_type.name,
                }
                for room in rooms
            ],
            "cross_type_rooms": cross_type,
            "cross_type_enabled": bool(cross_type),
            "current_room_type_id": assignment.room.room_type_id,
            "current_room_type": assignment.room.room_type.name,
            "booking_room_type_id": booking.room_type_id,
            "check_in": assignment.check_in,
            "check_out": assignment.check_out,
        })


@extend_schema(tags=["Admin · Bookings"], summary="Preview a cross-room-type change")
class AdminBookingCrossTypePreviewView(APIView):
    """Price only the moved room for its remaining nights, without writing."""

    permission_classes = [BookingManageAccess]

    def post(self, request, lookup):
        booking = _get_admin_booking(lookup)
        serializer = CrossTypeRoomChangeSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        assignment = booking.room_assignments.select_related("room", "room__room_type").filter(
            pk=payload["assignment_id"]
        ).first()
        if assignment is None:
            raise NotFound("Room assignment not found on this booking.")
        room = Room.objects.select_related("room_type").filter(pk=payload["room_id"]).first()
        if room is None:
            raise NotFound("Room not found.")
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError
        from .services import room_pricing_service
        try:
            preview = room_pricing_service.preview_cross_type_room_change(
                booking=booking, assignment=assignment, new_room=room, actor=request.user,
            )
        except DjangoValidationError as exc:
            detail = getattr(exc, "message_dict", None) or getattr(exc, "messages", None) or str(exc)
            raise DRFValidationError(detail)
        return success_response(preview)


@extend_schema(tags=["Admin · Bookings"], summary="Confirm a cross-room-type change")
class AdminBookingCrossTypeConfirmView(_BookingActionView):
    """Move one room to another type and persist per-room/night prices."""

    def perform(self, booking, request, data):
        serializer = CrossTypeRoomChangeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        assignment = booking.room_assignments.select_related("room", "room__room_type").filter(
            pk=payload["assignment_id"]
        ).first()
        if assignment is None:
            raise NotFound("Room assignment not found on this booking.")
        room = Room.objects.select_related("room_type").filter(pk=payload["room_id"]).first()
        if room is None:
            raise NotFound("Room not found.")
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError
        from .services import room_pricing_service
        try:
            result = room_pricing_service.apply_cross_type_room_change(
                booking=booking,
                assignment=assignment,
                new_room=room,
                staff_user=request.user,
                reason=payload.get("reason", ""),
                request=request,
                idempotency_key=payload.get("idempotency_key") or None,
            )
        except DjangoValidationError as exc:
            # Service-layer idempotency/validation failures are client errors,
            # never a 500.  Preserve field-shaped messages where present.
            detail = getattr(exc, "message_dict", None) or getattr(exc, "messages", None) or str(exc)
            raise DRFValidationError(detail)
        change = result["change"]
        return success_response(
            {
                "assignment_id": change.booking_room_id,
                "room_number": change.to_room.room_number,
                "room_type": change.to_room_type.name,
                "change_reference": change.reference,
                "idempotent": result["idempotent"],
                "preview": result["preview"],
                "nights": result.get("nights", []),
            },
            message=(
                "Room type changed and the remaining nights were repriced."
                if not result["idempotent"] else "This room-type change was already recorded."
            ),
        )


@extend_schema(tags=["Admin · Bookings"], summary="List cross-type room options for an assignment")
class AdminBookingCrossTypeOptionsView(APIView):
    permission_classes = [BookingManageAccess]

    def get(self, request, lookup, assignment_id):
        booking = _get_admin_booking(lookup)
        assignment = booking.room_assignments.select_related("room", "room__room_type").filter(
            pk=assignment_id
        ).first()
        if assignment is None:
            raise NotFound("Room assignment not found on this booking.")
        from .services import room_pricing_service
        return success_response({
            "rooms": room_pricing_service.cross_type_room_options(booking, assignment),
            "check_in": assignment.check_in,
            "check_out": assignment.check_out,
            "current_room_type": assignment.room.room_type.name,
            "current_room_type_id": assignment.room.room_type_id,
            "booking_room_type": booking.room_type.name,
        })


@extend_schema(tags=["Admin · Bookings"], summary="Assign/change a physical room")
class AdminBookingAssignRoomView(_BookingActionView):
    def perform(self, booking, request, data):
        serializer = AssignRoomSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        assignment = booking.room_assignments.select_related("room").filter(pk=payload["assignment_id"]).first()
        if assignment is None:
            raise NotFound("Room assignment not found on this booking.")
        room = Room.objects.filter(pk=payload["room_id"]).first()
        if room is None:
            raise NotFound("Room not found.")
        assignment = booking_service.assign_room(
            assignment, new_room=room, staff_user=request.user, request=request, reason=data.get("reason", "")
        )
        return success_response(
            {"assignment_id": assignment.pk, "room_number": assignment.room.room_number},
            message="Room assigned.",
        )


# ---------------------------------------------------------------------------
# Guests
# ---------------------------------------------------------------------------
@extend_schema(tags=["Admin · Guests"])
class AdminGuestListView(generics.ListAPIView):
    permission_classes = [BookingReadAccess]
    serializer_class = AdminGuestListSerializer

    def get_queryset(self):
        # Booking count excludes cancelled and expired bookings: those never
        # became a stay, so counting them would overstate a guest's history.
        # Annotated in ONE query — no per-row counting in the serializer.
        qs = Guest.objects.annotate(
            bookings_count=Count(
                "bookings",
                filter=~Q(bookings__status__in=booking_service.UNCOUNTED_BOOKING_STATUSES),
                distinct=True,
            ),
            last_booking_at=Max("bookings__created_at"),
        ).order_by("-last_booking_at", "-created_at")
        params = self.request.query_params
        if search := params.get("search"):
            qs = qs.filter(
                Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(email__icontains=search)
                | Q(phone__icontains=search)
            )
        return qs


@extend_schema(tags=["Admin · Guests"])
class AdminGuestDetailView(generics.RetrieveUpdateAPIView):
    permission_classes = [BookingAccess]
    http_method_names = ["get", "patch", "head", "options"]

    def get_serializer_class(self):
        return AdminGuestUpdateSerializer if self.request.method == "PATCH" else AdminGuestDetailSerializer

    def get_queryset(self):
        return (
            Guest.objects.prefetch_related(
                Prefetch(
                    "bookings",
                    queryset=Booking.objects.select_related("room_type").prefetch_related(
                        Prefetch(
                            "room_assignments",
                            queryset=BookingRoom.objects.select_related("room"),
                        )
                    ),
                )
            )
        )

    def retrieve(self, request, *args, **kwargs):
        return success_response(self.get_serializer(self.get_object(), context={"request": request}).data)

    def partial_update(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        from apps.audit.services import log_action

        before = {f: str(getattr(instance, f)) for f in serializer.validated_data}
        instance = serializer.save()
        changes = {
            f: [before[f], str(getattr(instance, f))]
            for f in before
            if before[f] != str(getattr(instance, f))
        }
        if changes:
            log_action(actor=request.user, action="GUEST_UPDATED", instance=instance,
                       changes=changes, request=request)
        return success_response(
            AdminGuestDetailSerializer(instance, context={"request": request}).data,
            message="Guest updated.",
        )

class AdminBookingReceiptView(APIView):
    """Read a booking receipt from the staff payment workspace.

    This is separate from the guest-owned ``/api/bookings/{ref}/receipt/``
    route so finance staff can perform their job without broad booking access.
    """

    permission_classes = [HasCapability]
    required_capability = "payment.read"
    serializer_class = EmptySerializer

    def get(self, request, lookup):
        booking = _get_admin_booking(lookup)
        return success_response(ReceiptSerializer().to_representation(booking))


class AdminBookingSendReceiptView(APIView):
    """Send the confirmed payment receipt (with PDF) to the guest — NOW.

    Delivery is SYNCHRONOUS: the configured email provider request happens
    during this HTTP request, and the response reports the
    REAL outcome. "Sent" is only returned after the provider accepted the
    message; anything else is an honest failure with a safe reason.
    """
    permission_classes = [HasCapability]
    required_capability = "payment.receipt.send"
    serializer_class = EmptySerializer

    def post(self, request, lookup):
        from rest_framework.exceptions import ValidationError
        from apps.core.validators import validate_email_address
        from apps.notifications.models import EmailLog

        booking = _get_admin_booking(lookup)
        recipient = (booking.guest.email or "").strip()
        # Server-side validation: never trust a frontend-supplied recipient;
        # resolve it from the trusted booking record and reject if unusable.
        if not recipient or not validate_email_address(recipient):
            raise ValidationError({"email": ["This guest has no valid email address on file."]})

        # Idempotency & rapid duplicate guard:
        # 1. Block a duplicate while one is already in flight (PENDING/SENDING).
        # 2. Block rapid duplicate clicks/submissions after a successful SENT
        #    delivery unless force/force_resend is explicitly requested. The
        #    window is 30 seconds for a request that carries an idempotency key
        #    (the shipped frontend always does) and 10 minutes for a request
        #    that carries none — an older cached build or a hand-made call
        #    cannot be de-duplicated by key, and that is exactly the client
        #    shape that produced duplicate receipts: a stray click sent a second
        #    one minutes after the first. A guest must never receive two copies
        #    of the same receipt.
        # 3. A previous FAILED attempt never blocks a retry.
        idempotency_key = ""
        force_resend = False
        if isinstance(request.data, dict):
            idempotency_key = str(request.data.get("idempotency_key") or "").strip()[:120]
            force_resend = bool(request.data.get("force") or request.data.get("force_resend"))
        if not idempotency_key and hasattr(request, "headers"):
            idempotency_key = str(
                request.headers.get("Idempotency-Key")
                or request.headers.get("X-Idempotency-Key")
                or ""
            ).strip()[:120]

        EmailLog.resolve_stale(
            EmailLog.objects.filter(booking_reference=booking.booking_reference)
        )
        now = timezone.now()
        # Keyless callers (an older cached build, a manual request) get the wide
        # window; a keyed caller keeps the tight 30-second one so a deliberate
        # resend from the current UI still works normally.
        dedup_cutoff = now - (
            timedelta(minutes=10) if not idempotency_key else timedelta(seconds=30)
        )
        with transaction.atomic():
            Booking.objects.select_for_update().filter(pk=booking.pk).first()
            in_flight_log = (
                EmailLog.objects.filter(
                    booking_reference=booking.booking_reference,
                    kind=EmailLog.Kind.RECEIPT,
                    status__in=[EmailLog.Status.PENDING, EmailLog.Status.SENDING],
                )
                .order_by("-created_at")
                .first()
            )
            recent_sent_log = None
            if in_flight_log is None and not force_resend:
                recent_sent_log = (
                    EmailLog.objects.filter(
                        booking_reference=booking.booking_reference,
                        kind=EmailLog.Kind.RECEIPT,
                        to_email__iexact=recipient,
                        status=EmailLog.Status.SENT,
                        created_at__gte=dedup_cutoff,
                    )
                    .order_by("-created_at")
                    .first()
                )
                if recent_sent_log is None and idempotency_key:
                    idem_cutoff = now - timedelta(minutes=10)
                    recent_sent_log = (
                        EmailLog.objects.filter(
                            booking_reference=booking.booking_reference,
                            kind=EmailLog.Kind.RECEIPT,
                            to_email__iexact=recipient,
                            status=EmailLog.Status.SENT,
                            provider_message_id=f"idem:{idempotency_key}",
                            created_at__gte=idem_cutoff,
                        )
                        .order_by("-created_at")
                        .first()
                    )

        if in_flight_log is not None:
            return success_response(
                {
                    "booking_reference": booking.booking_reference,
                    "recipient": recipient,
                    "email_log_id": in_flight_log.pk,
                    "status": "IN_PROGRESS",
                    "deduplicated": True,
                },
                message="A receipt email for this booking is already being processed.",
            )
        if recent_sent_log is not None:
            payload = {
                "booking_reference": booking.booking_reference,
                "recipient": recipient,
                "email_log_id": recent_sent_log.pk,
                "status": EmailLog.Status.SENT,
                "deduplicated": True,
            }
            if recent_sent_log.provider_message_id:
                payload["provider_message_id"] = recent_sent_log.provider_message_id
            return Response(
                {
                    "success": True,
                    "message": f"Receipt email already sent to {recipient}.",
                    "data": payload,
                },
                status=status.HTTP_200_OK,
            )

        receipt = ReceiptSerializer().to_representation(booking)
        latest_ref = receipt.get("receipt_reference") or receipt["booking_reference"]
        # Presentation lives in the reusable email builder + Django templates:
        # a professional subject, a plain-text fallback, and a styled HTML body
        # (all dynamic values auto-escaped). The itemised PDF is still attached
        # by the delivery service via ``attach_receipt_pdf=True``.
        #
        # Rendering happens BEFORE anything is sent, so a rendering failure
        # (bad data, a template bug, a cross-platform date bug, …) must be
        # recorded as a tracked FAILED receipt and reported truthfully — it must
        # never surface as an untracked 500 and must never be reported as SENT.
        try:
            subject, text_body, html_body = render_receipt_email(receipt)
        except Exception as exc:  # noqa: BLE001 - recorded + surfaced below
            logger.exception(
                "Receipt render failed for booking %s (%s)",
                booking.booking_reference, exc.__class__.__name__,
            )
            failed_log = EmailLog.objects.create(
                to_email=recipient,
                subject=f"Payment Receipt — {booking.booking_reference}",
                kind=EmailLog.Kind.RECEIPT,
                booking_reference=booking.booking_reference,
                payment_reference=latest_ref,
                booking_id=booking.id,
                attach_receipt_pdf=True,
                created_by=request.user if getattr(request.user, "pk", None) else None,
                status=EmailLog.Status.FAILED,
                failure_stage=EmailLog.FailureStage.RENDER,
                error_class=exc.__class__.__name__,
                error_message="The receipt could not be generated. No email was sent.",
                failed_at=timezone.now(),
            )
            return Response(
                {
                    "success": False,
                    "code": "RECEIPT_RENDER_FAILED",
                    "message": "The receipt could not be generated, so no email was sent.",
                    "data": {
                        "booking_reference": booking.booking_reference,
                        "recipient": recipient,
                        "email_log_id": failed_log.pk,
                        "status": EmailLog.Status.FAILED,
                        "failure_stage": EmailLog.FailureStage.RENDER,
                    },
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        log = send_email_safe(
            subject,
            text_body,
            [recipient],
            html_message=html_body,
            kind=EmailLog.Kind.RECEIPT,
            booking_reference=booking.booking_reference,
            payment_reference=latest_ref,
            booking_id=booking.id,
            attach_receipt_pdf=True,
            created_by=request.user,
        )
        if log is not None and idempotency_key and not log.provider_message_id:
            log.provider_message_id = f"idem:{idempotency_key}"[:120]
            log.save(update_fields=["provider_message_id"])

        from apps.audit.services import log_action
        log_action(actor=request.user, action="RECEIPT_EMAIL_SENT", instance=booking,
                   changes={"recipient": ["", recipient]}, request=request)

        # Delivery already happened synchronously inside send_email_safe —
        # surface the REAL provider outcome, never a blanket "queued".
        fresh = EmailLog.objects.filter(pk=log.pk).first() if log else None
        current = fresh.status if fresh else EmailLog.Status.FAILED
        payload = {
            "booking_reference": booking.booking_reference,
            "recipient": recipient,
            "email_log_id": log.pk if log else None,
            "status": current,
        }
        if current == EmailLog.Status.SENT:
            if fresh and fresh.provider_message_id:
                payload["provider_message_id"] = fresh.provider_message_id
            return Response(
                {"success": True,
                 "message": f"Receipt email sent successfully to {recipient}.",
                 "data": payload},
                status=status.HTTP_200_OK,
            )
        payload["error"] = (fresh.error_message if fresh else "") or \
            "Email could not be sent. The email provider rejected the request."
        return Response(
            {"success": False, "code": "EMAIL_DELIVERY_FAILED",
             "message": payload["error"], "data": payload},
            status=status.HTTP_502_BAD_GATEWAY,
        )


@extend_schema(tags=["Admin · Bookings"], summary="Reschedule a booking to new dates")
class AdminBookingRescheduleView(_BookingActionView):
    """Move an existing booking (typically a no-show) to new dates.

    Managers/administrators only: rescheduling re-prices the stay and can move
    money into a balance-due position, so it is not a receptionist action.
    """

    permission_classes = [IsManagerOrAdmin]
    serializer_class = RescheduleBookingSerializer

    def perform(self, booking, request, data):
        serializer = RescheduleBookingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        booking = booking_service.reschedule_booking(
            booking,
            check_in=payload["check_in"],
            check_out=payload["check_out"],
            staff_user=request.user,
            request=request,
        )
        result = getattr(booking, "reschedule_result", {})
        return success_response(
            {
                "booking": AdminBookingDetailSerializer(booking, context={"request": request}).data,
                "reschedule": result,
            },
            message=(
                "Booking rescheduled. A balance is now due."
                if result.get("balance_due") not in (None, "", "0.00")
                else "Booking rescheduled."
            ),
        )


def _extension_source_key(request, booking, data):
    """Build a server-scoped retry key from the header/body key AND payload.

    A reused browser key with changed dates or money is a different operation,
    not a replay. No client-supplied key is trusted as the database key itself.
    """
    raw_key = str(data.get("idempotency_key") or request.headers.get("Idempotency-Key") or "").strip()[:128]
    if not raw_key:
        return None
    signature = json.dumps({
        "new_check_out": str(data.get("new_check_out") or ""),
        "additional_nights": data.get("additional_nights"),
        "nightly_rate": str(data.get("nightly_rate") or ""),
        "amount_paid": str(data.get("amount_paid") or ""),
        "provider": str(data.get("provider") or ""),
        "notes": str(data.get("notes") or ""),
        **({"cash_session_reference": data["cash_session_reference"]} if data.get("cash_session_reference") else {}),
    }, sort_keys=True, default=str)
    digest = hashlib.sha256(
        f"{booking.pk}:{request.user.pk}:{raw_key}:{signature}".encode("utf-8")
    ).hexdigest()
    return f"extension:{digest}"


@extend_schema(tags=["Admin · Bookings"], summary="Preview the cost of extending a stay")
class AdminBookingExtensionQuoteView(APIView):
    """Price an extension and check the room WITHOUT changing anything.

    The dashboard calls this while the desk is still typing, so the extra
    nights and the amount payable are on screen before any money is taken.
    Every figure comes from the server; the response also says whether the
    guest's own room is actually free for the added nights and names the
    conflicting room when it is not.
    """

    permission_classes = [BookingManageAccess]
    serializer_class = BookingExtensionQuoteSerializer

    def post(self, request, lookup):
        booking = _get_admin_booking(lookup)
        serializer = BookingExtensionQuoteSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        quote = extension_service.quote_extension(
            booking=booking,
            new_check_out=data.get("new_check_out"),
            additional_nights=data.get("additional_nights"),
            nightly_rate=data.get("nightly_rate"),
        )
        allowed, reason = extension_service.can_extend(booking)
        quote["can_extend"] = allowed
        quote["can_extend_reason"] = "" if allowed else reason
        return success_response(quote)


@extend_schema(tags=["Admin · Bookings"], summary="Extend a stay and record its payment")
class AdminBookingExtensionConfirmView(APIView):
    """Extend the stay, take the money, and keep the history.

    Write permission mirrors the front-desk payment endpoint
    (``booking.manage`` AND ``payment.capture``): a stay extension changes what
    the guest owes and collects money for it, so it is not a read grant.

    The whole operation is one transaction — if the payment cannot be recorded,
    or the room is not free for the added nights, nothing is written and no
    partial extension survives.
    """

    permission_classes = [HasCapability]
    required_capabilities = ("booking.manage", "payment.capture")
    serializer_class = BookingExtensionConfirmSerializer

    #: Issue 5 — extending a stay ON CREDIT collects no money, so it does not
    #: need ``payment.capture``. It is still a financial action (it creates a
    #: receivable), so it keeps the booking-management grant and never widens
    #: to a role that cannot manage reservations.
    CREDIT_CAPABILITIES = ("booking.manage",)

    def get_permissions(self):
        if str((self.request.data or {}).get("on_credit") or "").strip().lower() in {"1", "true", "yes", "on"}:
            self.required_capabilities = self.CREDIT_CAPABILITIES
        return super().get_permissions()

    def post(self, request, lookup):
        booking = _get_admin_booking(lookup)
        serializer = BookingExtensionConfirmSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        on_credit = bool(data.get("on_credit"))
        result = extension_service.extend_booking(
            booking=booking,
            staff_user=request.user,
            new_check_out=data.get("new_check_out"),
            additional_nights=data.get("additional_nights"),
            amount_paid=None if on_credit else data.get("amount_paid"),
            provider=data.get("provider") or "CASH",
            notes=data.get("notes", ""),
            request=request,
            nightly_rate=data.get("nightly_rate"),
            source_key=_extension_source_key(request, booking, data),
            cash_session_reference=data.get("cash_session_reference", ""),
            on_credit=on_credit,
        )
        extension = result["extension"] if isinstance(result, dict) else result
        booking = _get_admin_booking(booking.booking_reference)
        payload = {
            "extension": BookingExtensionSerializer(extension).data,
            "idempotent": bool(isinstance(result, dict) and result.get("idempotent")),
            "booking": AdminBookingDetailSerializer(
                booking, context=_booking_detail_context(request, booking)
            ).data,
        }
        message = (
            f"Stay extended by {extension.additional_nights} night(s) to "
            f"{extension.new_check_out}."
        )
        if getattr(extension, "on_credit", False):
            message += (
                f" {money(extension.extension_amount)} was charged to the guest's "
                "folio on credit — no payment was recorded. Collect it through the "
                "guest's bill when the guest pays."
            )
        elif extension.outstanding_balance > 0:
            message += (
                f" {money(extension.outstanding_balance)} of the extension is still "
                "outstanding on the booking."
            )
        return success_response(payload, message=message)


@extend_schema(tags=["Admin · Bookings"], summary="Extension history of a stay")
class AdminBookingExtensionHistoryView(generics.ListAPIView):
    """Every extension recorded against one booking, oldest first.

    The response also carries ``original_check_out`` — the checkout date the
    booking was created with — so the desk can always see what changed from the
    guest's original reservation even after several extensions.
    """

    permission_classes = [BookingReadAccess]
    serializer_class = BookingExtensionSerializer
    pagination_class = None

    def get_queryset(self):
        booking = _get_admin_booking(self.kwargs["lookup"])
        return booking.extensions.select_related("processed_by", "payment").order_by(
            "created_at", "pk"
        )

    def list(self, request, *args, **kwargs):
        booking = _get_admin_booking(kwargs.get("lookup") or self.kwargs["lookup"])
        queryset = self.filter_queryset(self.get_queryset())
        original, _rows = extension_service.extension_history(booking)
        allowed, reason = extension_service.can_extend(booking)
        return success_response(
            {
                "booking_reference": booking.booking_reference,
                "original_check_out": original.isoformat() if original else None,
                "current_check_out": booking.check_out.isoformat() if booking.check_out else None,
                "can_extend": allowed,
                "can_extend_reason": "" if allowed else reason,
                "count": queryset.count(),
                "results": self.get_serializer(queryset, many=True).data,
            }
        )


@extend_schema(tags=["Admin · Bookings"], summary="Missed / no-show bookings")
class AdminMissedBookingListView(generics.ListAPIView):
    """Guests who booked but never checked in.

    The state is derived by the backend from booking status + arrival deadline
    (see booking_service.missed_bookings_queryset) — never from a stored flag a
    client could set.
    """

    permission_classes = [BookingReadAccess]
    serializer_class = MissedBookingSerializer

    def get_queryset(self):
        booking_service.maybe_expire_stale_pending_bookings()
        qs = _with_room_arrival_counts(booking_service.missed_bookings_queryset())
        params = self.request.query_params
        if status_param := params.get("status"):
            qs = qs.filter(status=status_param.upper())
        if date_from := params.get("date_from"):
            qs = qs.filter(check_in__gte=date_from)
        if date_to := params.get("date_to"):
            qs = qs.filter(check_in__lte=date_to)
        return apply_booking_search(qs, params.get("search"))


class AdminLateArrivalBookingListView(generics.ListAPIView):
    """Confirmed guests who missed their first night but may still check in.

    Derived by the backend (booking_service.late_arrival_bookings_queryset):
    the check-in date has passed, the check-out date has not, the booking was
    never checked in and it is longer than one night.
    """

    permission_classes = [BookingReadAccess]
    serializer_class = LateArrivalBookingSerializer

    def get_queryset(self):
        booking_service.maybe_expire_stale_pending_bookings()
        qs = _with_room_arrival_counts(booking_service.late_arrival_bookings_queryset())
        params = self.request.query_params
        if date_from := params.get("date_from"):
            qs = qs.filter(check_in__gte=date_from)
        if date_to := params.get("date_to"):
            qs = qs.filter(check_in__lte=date_to)
        return apply_booking_search(qs, params.get("search"))


@extend_schema(tags=["Admin · Bookings"], summary="Current occupancy and room-status summary")
class AdminOccupancySummaryView(APIView):
    """Manager-facing snapshot; reservations are never counted as occupied."""
    permission_classes = [BookingReadAccess]

    def get(self, request):
        from apps.core.utils import hotel_today
        from apps.rooms.models import Room
        from apps.stays.models import Stay, StayRoom
        from .models import BookingRoom, Booking

        today = hotel_today()
        occupied_ids = set(StayRoom.objects.filter(
            released_at__isnull=True, actual_check_in_at__isnull=False,
            actual_check_out_at__isnull=True, stay__status=Stay.Status.IN_HOUSE,
        ).values_list("room_id", flat=True).distinct())
        rooms = list(Room.objects.filter(is_active=True).order_by("room_number").values("id", "room_number", "status"))
        occupied = [row for row in rooms if row["id"] in occupied_ids]
        active_reservation_ids = set(BookingRoom.objects.filter(
            check_in__lte=today, check_out__gt=today, checked_in_at__isnull=True,
            not_arrived_at__isnull=True,
            booking__status__in=(Booking.Status.PENDING, Booking.Status.CONFIRMED),
        ).values_list("room_id", flat=True).distinct()) - occupied_ids
        reserved = [row for row in rooms if row["id"] in active_reservation_ids or
                    (row["status"] == Room.Status.RESERVED and row["id"] not in occupied_ids)]
        reserved_ids = {row["id"] for row in reserved}
        available = [row for row in rooms if row["status"] == Room.Status.AVAILABLE
                     and row["id"] not in occupied_ids and row["id"] not in reserved_ids]
        maintenance = [row for row in rooms if row["status"] in (Room.Status.MAINTENANCE, Room.Status.OUT_OF_SERVICE)]
        total = len(rooms)
        occupancy_percent = round((len(occupied) * 100.0 / total), 2) if total else 0.0
        return success_response({
            "business_date": today.isoformat(), "total_active_rooms": total,
            "occupied_room_count": len(occupied), "occupied_rooms": [r["room_number"] for r in occupied],
            "available_room_count": len(available), "available_rooms": [r["room_number"] for r in available],
            "reservation_room_count": len(reserved), "reservation_rooms": [r["room_number"] for r in reserved],
            "maintenance_room_count": len(maintenance), "maintenance_rooms": [r["room_number"] for r in maintenance],
            "occupancy_percentage": occupancy_percent,
            "basis": "Distinct active StayRoom assignments determine occupied rooms; active reservations are listed separately and are not treated as occupied.",
        })


@extend_schema(tags=["Admin · Bookings"], summary="Monthly occupancy calendar")
class AdminOccupancyCalendarView(APIView):
    """Room-by-date occupancy for one month, built from real room assignments.

    Query: ?year=2026&month=9 (defaults to the current hotel month).
    """

    permission_classes = [BookingReadAccess]
    serializer_class = EmptySerializer

    def get(self, request):
        from apps.core.utils import hotel_today
        from rest_framework.exceptions import ValidationError

        today = hotel_today()
        try:
            year = int(request.query_params.get("year") or today.year)
            month = int(request.query_params.get("month") or today.month)
        except (TypeError, ValueError):
            raise ValidationError({"month": ["Provide a numeric year and month."]})
        if not 1 <= month <= 12:
            raise ValidationError({"month": ["Month must be between 1 and 12."]})
        if not 2000 <= year <= 2100:
            raise ValidationError({"year": ["Year is out of range."]})

        data = booking_service.occupancy_calendar(year=year, month=month)
        return success_response(data, message="Occupancy calendar retrieved.")
