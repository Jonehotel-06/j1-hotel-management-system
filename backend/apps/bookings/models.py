# apps/bookings/models.py
"""Guests, reservations and per-room assignments.

Design notes
------------
* ``Booking`` is the reservation header (dates, guests, money, status).
* ``BookingRoom`` rows physically block inventory: every active assignment
  reserves ONE concrete room for [check_in, check_out). Double-booking is
  impossible because rows are created inside a transaction after locking the
  room type and re-checking overlaps.
* Monetary fields are Decimals; totals are snapshots calculated server-side at
  creation (a frontend-supplied total is never trusted).
"""
from decimal import Decimal
import hashlib
import secrets

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q

from apps.core.models import TimeStampedModel
from apps.offers.models import Offer
from apps.rooms.models import Room, RoomType


class Guest(TimeStampedModel):
    """A person who stays at the hotel.

    May be linked to a registered account (``user``) or created standalone by
    staff for walk-in/phone reservations.
    """

    class IdentificationType(models.TextChoices):
        NATIONAL_ID = "NATIONAL_ID", "National ID"
        NIN = "NIN", "NIN Slip"
        DRIVERS_LICENSE = "DRIVERS_LICENSE", "Driver's License"
        PASSPORT = "PASSPORT", "International Passport"
        VOTERS_CARD = "VOTERS_CARD", "Voter's Card"
        OTHER = "OTHER", "Other"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="guest_profile",
    )
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)
    email = models.EmailField(db_index=True)
    phone = models.CharField(max_length=20)
    address = models.CharField(max_length=255, blank=True, default="")
    city = models.CharField(max_length=100, blank=True, default="")
    state = models.CharField(max_length=100, blank=True, default="")
    country = models.CharField(max_length=100, blank=True, default="Nigeria")
    identification_type = models.CharField(max_length=30, choices=IdentificationType.choices,
                                           blank=True, default="")
    # Kept only when the hotel's identification policy requires it.
    identification_number = models.CharField(max_length=64, blank=True, default="")
    special_requests = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.full_name} <{self.email}>"

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()


class Booking(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending payment"
        CONFIRMED = "CONFIRMED", "Confirmed"
        CHECKED_IN = "CHECKED_IN", "Checked in"
        CHECKED_OUT = "CHECKED_OUT", "Checked out"
        CANCELLED = "CANCELLED", "Cancelled"
        EXPIRED = "EXPIRED", "Expired (unpaid)"
        NO_SHOW = "NO_SHOW", "No show"

    class PaymentStatus(models.TextChoices):
        UNPAID = "UNPAID", "Unpaid"
        PARTIALLY_PAID = "PARTIALLY_PAID", "Partially paid"
        PAID = "PAID", "Paid"
        PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED", "Partially refunded"
        REFUNDED = "REFUNDED", "Refunded"
        FAILED = "FAILED", "Payment failed"

    class Source(models.TextChoices):
        WEBSITE = "WEBSITE", "Website"
        WALK_IN = "WALK_IN", "Walk-in"
        PHONE = "PHONE", "Phone"

    booking_reference = models.CharField(max_length=40, unique=True, db_index=True)
    guest = models.ForeignKey(Guest, on_delete=models.PROTECT, related_name="bookings")
    room_type = models.ForeignKey(RoomType, on_delete=models.PROTECT, related_name="bookings")
    check_in = models.DateField(db_index=True)
    check_out = models.DateField(db_index=True)
    number_of_rooms = models.PositiveSmallIntegerField(default=1,
                                                       validators=[MinValueValidator(1)])
    adults = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1)])
    children = models.PositiveSmallIntegerField(default=0)

    # --- Pricing snapshot (all calculated server-side at creation) ----------
    currency = models.CharField(max_length=3, default="NGN")
    price_per_night = models.DecimalField(max_digits=12, decimal_places=2)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2)
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    extra_guest_fee_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    fee_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    total_amount = models.DecimalField(max_digits=12, decimal_places=2)
    # Amount needed online to confirm the booking (deposit rules come from settings).
    required_payment = models.DecimalField(max_digits=12, decimal_places=2)
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    refund_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))

    offer = models.ForeignKey(Offer, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="bookings")

    status = models.CharField(max_length=20, choices=Status.choices,
                              default=Status.PENDING, db_index=True)
    payment_status = models.CharField(max_length=20, choices=PaymentStatus.choices,
                                      default=PaymentStatus.UNPAID, db_index=True)
    source = models.CharField(max_length=20, choices=Source.choices, default=Source.WEBSITE)

    special_requests = models.TextField(blank=True, default="")
    internal_notes = models.TextField(blank=True, default="")
    cancellation_reason = models.TextField(blank=True, default="")

    expires_at = models.DateTimeField(null=True, blank=True,
                                      help_text="While PENDING, inventory is held until this time.")
    guest_access_token_hash = models.CharField(max_length=128, blank=True, default="", db_index=True,
                                              help_text="Hash of the unguessable token used for guest self-service access.")
    guest_access_expires_at = models.DateTimeField(null=True, blank=True)
    # Client-generated key that makes POST /api/bookings/ idempotent: if the
    # browser loses the 201 response (timeout, network drop) and the user
    # presses Retry, the SAME key returns the ORIGINAL booking instead of
    # creating a duplicate reservation. Null for bookings created without one
    # (staff manual bookings, older clients).
    idempotency_key = models.CharField(max_length=64, null=True, blank=True, unique=True,
                                       db_index=True,
                                       help_text="Client-supplied idempotency key for safe retries of booking creation.")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    checked_in_at = models.DateTimeField(null=True, blank=True)
    checked_out_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="bookings_created")

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["room_type", "check_in", "check_out"]),
            models.Index(fields=["status", "check_in"]),
            models.Index(fields=["-created_at"]),
            # Revenue reports reconcile legacy booking-level refund totals by
            # cancellation timestamp using a half-open range predicate.
            models.Index(fields=["cancelled_at"]),
        ]

    def __str__(self):
        return f"Booking {self.booking_reference} ({self.get_status_display()})"

    @staticmethod
    def hash_guest_access_token(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def issue_guest_access_token(self):
        """Return a one-time generated bearer token; only its hash is stored."""
        from datetime import timedelta
        from django.utils import timezone

        token = secrets.token_urlsafe(32)
        self.guest_access_token_hash = self.hash_guest_access_token(token)
        self.guest_access_expires_at = timezone.now() + timedelta(days=90)
        self.save(update_fields=["guest_access_token_hash", "guest_access_expires_at", "updated_at"])
        return token

    def guest_token_matches(self, token):
        from django.utils import timezone

        if not (
            token
            and self.guest_access_token_hash
            and self.guest_access_expires_at
            and self.guest_access_expires_at > timezone.now()
        ):
            return False
        raw = str(token).strip()
        if not raw:
            return False
        if secrets.compare_digest(self.guest_access_token_hash, self.hash_guest_access_token(raw)):
            return True
        from .access_links import read_access_link_token

        return read_access_link_token(raw, self.booking_reference)

    # --- Convenience properties ---------------------------------------------
    @property
    def nights(self):
        return (self.check_out - self.check_in).days if self.check_in and self.check_out else 0

    @property
    def number_of_guests(self):
        return self.adults + self.children

    @property
    def amount_due(self):
        due = (self.total_amount or Decimal("0.00")) - (self.amount_paid or Decimal("0.00"))
        return max(due, Decimal("0.00"))

    @property
    def is_expired_pending(self):
        from django.utils import timezone

        return (
            self.status == self.Status.PENDING
            and self.expires_at is not None
            and self.expires_at <= timezone.now()
        )


class BookingRoom(models.Model):
    """One reservation ↔ one physical room for [check_in, check_out).

    Two assignments for the same room overlap iff
    ``a.check_in < b.check_out and b.check_in < a.check_out`` — a checkout day
    and a new check-in on that same date do NOT block each other.

    ``checked_in_at`` is PER ROOM, not per booking. A guest who reserves three
    rooms routinely arrives with one of them while the other guests are still
    travelling; recording the arrival room by room is what makes "did everyone
    actually check in?" answerable afterwards. It is NULL until that specific
    room is handed over at the desk.
    """

    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="room_assignments")
    room = models.ForeignKey(Room, on_delete=models.PROTECT, related_name="reservations")
    check_in = models.DateField(db_index=True)
    check_out = models.DateField(db_index=True)
    checked_in_at = models.DateTimeField(null=True, blank=True, db_index=True,
                                         help_text="When THIS room was handed over at the desk.")
    checked_in_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="booking_rooms_checked_in",
    )
    # Set at checkout for a room nobody ever occupied, so the booking closes
    # with an honest record instead of silently looking fully occupied.
    not_arrived_at = models.DateTimeField(null=True, blank=True, db_index=True)
    arrival_note = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["check_in", "room__room_number"]
        indexes = [
            models.Index(fields=["room", "check_in", "check_out"]),
            models.Index(fields=["booking", "room"]),
        ]

    def __str__(self):
        return f"{self.booking.booking_reference} → Room {self.room.room_number}"

    @property
    def arrival_status(self) -> str:
        """One of EXPECTED / AWAITING_ARRIVAL / CHECKED_IN / CHECKED_OUT / DID_NOT_ARRIVE.

        Derived from stored timestamps only — never from the booking's single
        status — so a three-room booking with one room in house reports that
        room as CHECKED_IN and the others as AWAITING_ARRIVAL.
        """
        if self.checked_in_at is None:
            return "DID_NOT_ARRIVE" if self.not_arrived_at else (
                "AWAITING_ARRIVAL" if self.booking.status == Booking.Status.CHECKED_IN else "EXPECTED"
            )
        if self.booking.status == Booking.Status.CHECKED_OUT:
            return "CHECKED_OUT"
        return "CHECKED_IN"


class BookingExtension(TimeStampedModel):
    """One "the guest is staying longer" event on an existing booking.

    Why this exists instead of editing ``Booking.check_out``: an extension is
    MONEY. It changes what the guest owes and it must be paid for, so it needs
    the same durability and auditability as the original reservation:

    * the ORIGINAL checkout date is never erased — ``previous_check_out`` keeps
      it (and the booking's very first checkout date is recoverable as the
      earliest extension's ``previous_check_out``);
    * the amount, what was actually paid, the tender and the staff member are
      recorded as facts, not recomputed from today's configuration;
    * the payment is the SAME ``payments.Payment`` row the rest of the hotel
      uses, so accounting, receipts and financial reports see it.

    An extension never creates a second booking: the stay stays one
    reservation, one folio, one guest.
    """

    class Status(models.TextChoices):
        CONFIRMED = "CONFIRMED", "Confirmed"
        VOID = "VOID", "Void"

    booking = models.ForeignKey(
        Booking, on_delete=models.PROTECT, related_name="extensions",
    )
    # Client-supplied retry key, server-scoped per booking. Nullable for every
    # historical extension; a repeated Confirm with the same key returns the
    # original payment/history row instead of charging the guest twice.
    source_key = models.CharField(max_length=180, unique=True, null=True, blank=True, db_index=True)
    # --- Dates -------------------------------------------------------------
    previous_check_out = models.DateField(
        help_text="The booking's checkout date BEFORE this extension.",
    )
    new_check_out = models.DateField(db_index=True)
    additional_nights = models.PositiveSmallIntegerField()
    # --- Money (all snapshotted, never recomputed) -------------------------
    nightly_rate = models.DecimalField(
        max_digits=12, decimal_places=2,
        help_text="Nightly rate the extension was charged at (the rate already agreed on the booking).",
    )
    #: Server-derived per-night evidence: date, nightly rate, rooms and amount.
    #: The browser's display rows are never stored as financial authority.
    breakdown = models.JSONField(default=list, blank=True)
    extension_amount = models.DecimalField(max_digits=12, decimal_places=2)
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    currency = models.CharField(max_length=3, default="NGN")
    # --- Payment evidence --------------------------------------------------
    payment = models.ForeignKey(
        "payments.Payment", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="booking_extensions",
    )
    payment_method = models.CharField(max_length=20, blank=True, default="")
    payment_reference = models.CharField(max_length=60, blank=True, default="", db_index=True)
    processed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="booking_extensions_processed",
    )
    notes = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=20, choices=Status.choices,
                              default=Status.CONFIRMED, db_index=True)
    # --- Extension on credit (issue 5) -------------------------------------
    # An approved extension that was NOT paid for at the desk. ``amount_paid``
    # stays 0.00 (there is no payment and no fake one is created); the extra
    # nights are a receivable on the guest's folio, evidenced by this ledger
    # entry, and are collected later through the folio settlement workflow.
    on_credit = models.BooleanField(
        default=False, db_index=True,
        help_text="Extension billed to the guest's folio on credit; payment is collected later.",
    )
    charge_transaction = models.ForeignKey(
        "finance.FinancialTransaction", null=True, blank=True, on_delete=models.PROTECT,
        related_name="extension_charges",
        help_text="The folio receivable posted for an extension on credit.",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["booking", "-created_at"]),
            models.Index(fields=["new_check_out", "status"]),
        ]
        constraints = [
            # A stay cannot be confirmed twice to the SAME new checkout date.
            # This is what makes a double-clicked "Confirm extension" button
            # (or two terminals extending the same stay) charge the guest once.
            models.UniqueConstraint(
                fields=["booking", "new_check_out"],
                condition=models.Q(status="CONFIRMED"),
                name="unique_confirmed_extension_checkout",
            ),
            models.CheckConstraint(
                condition=models.Q(new_check_out__gt=models.F("previous_check_out")),
                name="extension_moves_checkout_forward",
            ),
        ]

    def __str__(self):
        return (
            f"{self.booking.booking_reference} · {self.previous_check_out} → "
            f"{self.new_check_out} (+{self.additional_nights}n)"
        )

    @property
    def outstanding_balance(self):
        """What is still owed for this extension (never negative)."""
        due = (self.extension_amount or Decimal("0.00")) - (self.amount_paid or Decimal("0.00"))
        return max(due, Decimal("0.00"))

    @property
    def is_fully_paid(self):
        return (self.amount_paid or Decimal("0.00")) >= (self.extension_amount or Decimal("0.00"))


class RoomOccupant(TimeStampedModel):
    """A named guest staying in one reserved room, with their own email.

    Why this is separate from ``Booking.guest``: the booking contact pays and
    manages the reservation, but the people in the other rooms are different
    people. Their email is what lets them (a) sign in to the guest portal with
    their own address and raise/see their own service requests, and (b) gives
    the front desk a per-room record of who was expected and who arrived.

    Emails are stored lowercase so portal lookups and de-duplication are exact.
    """

    booking_room = models.ForeignKey(BookingRoom, on_delete=models.CASCADE, related_name="occupants")
    full_name = models.CharField(max_length=150, blank=True, default="")
    email = models.EmailField(db_index=True)
    phone = models.CharField(max_length=20, blank=True, default="")
    # The occupant who is the contact for THIS room (usually the one who
    # collected the key). Purely descriptive; it grants nothing extra.
    is_lead_occupant = models.BooleanField(default=False)
    notes = models.CharField(max_length=255, blank=True, default="")
    portal_invited_at = models.DateTimeField(null=True, blank=True,
                                             help_text="When the guest-portal sign-in note was emailed.")

    class Meta:
        ordering = ["booking_room_id", "created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["booking_room", "email"], name="room_occupant_unique_email_per_room",
            ),
        ]
        indexes = [models.Index(fields=["email"])]

    def save(self, *args, **kwargs):
        self.email = str(self.email or "").strip().lower()
        self.full_name = str(self.full_name or "").strip()
        self.phone = str(self.phone or "").strip()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.full_name or 'Guest'} <{self.email}> · Room {self.booking_room.room.room_number}"


class BookingRoomNight(TimeStampedModel):
    """Durable per-room, per-night price evidence for one booking assignment.

    Most bookings still use the historical booking-level allocation.  A
    cross-room-type move creates these rows for every room/night so the moved
    room can be repriced without changing another room or an elapsed night.
    Rows are versioned: an unposted night may be superseded by a new revision,
    while the old row remains as evidence.  Posted nights are frozen and point
    at the immutable accommodation transaction that recognised them.
    """

    class Source(models.TextChoices):
        ORIGINAL = "ORIGINAL", "Original booking"
        CROSS_TYPE = "CROSS_TYPE", "Cross-room-type change"
        ROOM_CHANGE = "ROOM_CHANGE", "Same-type room change"
        EXTENSION = "EXTENSION", "Stay extension"
        RESCHEDULE = "RESCHEDULE", "Rescheduled stay"
        MODIFIED = "MODIFIED", "Modified stay"

    booking = models.ForeignKey(Booking, on_delete=models.PROTECT, related_name="room_nights")
    booking_room = models.ForeignKey(BookingRoom, on_delete=models.PROTECT, related_name="night_prices")
    service_date = models.DateField(db_index=True)
    room = models.ForeignKey(Room, on_delete=models.PROTECT, related_name="booking_night_prices")
    room_type = models.ForeignKey(RoomType, on_delete=models.PROTECT, related_name="booking_night_prices")
    revision = models.PositiveIntegerField(default=1)
    is_current = models.BooleanField(default=True, db_index=True)

    base_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    extra_guest_fee = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    net_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    service_fee_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    currency = models.CharField(max_length=3, default="NGN")

    source = models.CharField(max_length=20, choices=Source.choices, default=Source.ORIGINAL)
    source_reference = models.CharField(max_length=80, blank=True, default="", db_index=True)
    posted_transaction = models.ForeignKey(
        "finance.FinancialTransaction", null=True, blank=True, on_delete=models.PROTECT,
        related_name="booking_room_nights",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="booking_room_nights_created",
    )

    class Meta:
        ordering = ["service_date", "booking_room_id", "revision"]
        constraints = [
            models.UniqueConstraint(
                fields=["booking_room", "service_date", "revision"],
                name="unique_booking_room_night_revision",
            ),
            models.CheckConstraint(
                condition=Q(revision__gte=1), name="booking_room_night_positive_revision"
            ),
        ]
        indexes = [
            models.Index(fields=["booking", "service_date", "is_current"]),
            models.Index(fields=["booking_room", "service_date", "is_current"]),
        ]

    def __str__(self):
        return (
            f"{self.booking.booking_reference} · room {self.room_id} · "
            f"{self.service_date} · rev {self.revision}"
        )


class BookingRoomChange(TimeStampedModel):
    """One confirmed cross-room-type move and its server-side price evidence."""

    class Status(models.TextChoices):
        CONFIRMED = "CONFIRMED", "Confirmed"
        CANCELLED = "CANCELLED", "Cancelled"

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    idempotency_key = models.CharField(max_length=120, null=True, blank=True, unique=True)
    booking = models.ForeignKey(Booking, on_delete=models.PROTECT, related_name="room_type_changes")
    booking_room = models.ForeignKey(
        BookingRoom, on_delete=models.PROTECT, related_name="room_type_changes"
    )
    from_room = models.ForeignKey(
        Room, on_delete=models.PROTECT, related_name="room_type_changes_from"
    )
    to_room = models.ForeignKey(
        Room, on_delete=models.PROTECT, related_name="room_type_changes_to"
    )
    from_room_type = models.ForeignKey(
        RoomType, on_delete=models.PROTECT, related_name="room_type_changes_from"
    )
    to_room_type = models.ForeignKey(
        RoomType, on_delete=models.PROTECT, related_name="room_type_changes_to"
    )
    effective_date = models.DateField(db_index=True)
    nights_repriced = models.PositiveIntegerField(default=0)
    old_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    new_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    difference = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    outstanding_balance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    credit_balance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    currency = models.CharField(max_length=3, default="NGN")
    discount_source = models.CharField(max_length=30, blank=True, default="")
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    reason = models.CharField(max_length=255, blank=True, default="")
    metadata = models.JSONField(default=dict, blank=True)
    processed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="booking_room_changes_processed",
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.CONFIRMED, db_index=True
    )

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["booking", "-created_at"]),
            models.Index(fields=["booking_room", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.reference} · {self.booking.booking_reference} · {self.from_room} → {self.to_room}"
