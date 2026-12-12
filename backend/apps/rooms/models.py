# apps/rooms/models.py
"""Room types (bookable products) and physical rooms (inventory).

IMPORTANT DISTINCTION (see spec §12): a Room's operational `status`
(available / occupied / maintenance...) is NOT booking availability. Date-range
availability for a room type is derived by the availability engine from
physical inventory + overlapping reservations.
"""
from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.text import slugify

from apps.core.models import TimeStampedModel
from apps.core.validators import validate_image_upload


class Amenity(TimeStampedModel):
    """Database-driven room amenities (Wi-Fi, AC, TV...)."""

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=120, unique=True, blank=True)
    icon = models.CharField(max_length=50, blank=True, default="")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "Amenities"

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)


class RoomType(TimeStampedModel):
    class SmokingPolicy(models.TextChoices):
        NON_SMOKING = "NON_SMOKING", "Non-smoking"
        SMOKING_ALLOWED = "SMOKING_ALLOWED", "Smoking allowed"

    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=140, unique=True, blank=True)
    description = models.TextField(blank=True, default="")
    short_description = models.CharField(max_length=255, blank=True, default="")
    base_price = models.DecimalField(max_digits=12, decimal_places=2,
                                     validators=[MinValueValidator(Decimal("0.00"))],
                                     help_text="Price per night in hotel currency (NGN).")
    max_guests = models.PositiveSmallIntegerField(default=2)
    bed_type = models.CharField(max_length=80, blank=True, default="")
    bed_count = models.PositiveSmallIntegerField(default=1)
    room_size = models.CharField(max_length=60, blank=True, default="", help_text='e.g. "25 m²"')
    view = models.CharField(max_length=80, blank=True, default="")
    smoking_policy = models.CharField(max_length=20, choices=SmokingPolicy.choices,
                                      default=SmokingPolicy.NON_SMOKING)
    children_allowed = models.BooleanField(default=True)
    extra_guest_allowed = models.BooleanField(default=False)
    extra_guest_fee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"),
                                          validators=[MinValueValidator(Decimal("0.00"))],
                                          help_text="Per extra guest, per night.")
    amenities = models.ManyToManyField(Amenity, blank=True, related_name="room_types")
    is_featured = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True, db_index=True)
    display_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["display_order", "name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.name) or "room"
            slug, i = base, 1
            while RoomType.objects.exclude(pk=self.pk).filter(slug=slug).exists():
                i += 1
                slug = f"{base}-{i}"
            self.slug = slug
        super().save(*args, **kwargs)


class RoomTypeImage(TimeStampedModel):
    room_type = models.ForeignKey(RoomType, on_delete=models.CASCADE, related_name="images")
    image = models.ImageField(upload_to="room-types/%Y/%m/", validators=[validate_image_upload])
    alt_text = models.CharField(max_length=200, blank=True, default="")
    caption = models.CharField(max_length=200, blank=True, default="")
    display_order = models.PositiveIntegerField(default=0)
    is_primary = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["display_order", "id"]

    def __str__(self):
        return f"Image for {self.room_type_id} (#{self.pk})"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.is_primary:
            # Only one primary image per room type.
            RoomTypeImage.objects.filter(room_type=self.room_type, is_primary=True).exclude(
                pk=self.pk
            ).update(is_primary=False)


class RoomImage(TimeStampedModel):
    """Images of a specific physical room, distinct from room-type marketing images."""
    room = models.ForeignKey("Room", on_delete=models.CASCADE, related_name="images")
    image = models.ImageField(upload_to="rooms/%Y/%m/", validators=[validate_image_upload])
    alt_text = models.CharField(max_length=200, blank=True, default="")
    caption = models.CharField(max_length=200, blank=True, default="")
    display_order = models.PositiveIntegerField(default=0)
    is_primary = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["display_order", "id"]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.is_primary:
            RoomImage.objects.filter(room=self.room, is_primary=True).exclude(pk=self.pk).update(is_primary=False)


class Room(TimeStampedModel):
    class Status(models.TextChoices):
        AVAILABLE = "AVAILABLE", "Available"
        OCCUPIED = "OCCUPIED", "Occupied"
        RESERVED = "RESERVED", "Reserved"
        MAINTENANCE = "MAINTENANCE", "Under maintenance"
        OUT_OF_SERVICE = "OUT_OF_SERVICE", "Out of service"

    class HousekeepingStatus(models.TextChoices):
        CLEAN = "CLEAN", "Clean"
        DIRTY = "DIRTY", "Dirty"
        CLEANING = "CLEANING", "Being cleaned"

    room_number = models.CharField(max_length=10, unique=True)
    room_type = models.ForeignKey(RoomType, on_delete=models.PROTECT, related_name="rooms")
    floor = models.SmallIntegerField(default=0)
    status = models.CharField(max_length=20, choices=Status.choices,
                              default=Status.AVAILABLE, db_index=True)
    housekeeping_status = models.CharField(max_length=20, choices=HousekeepingStatus.choices,
                                           default=HousekeepingStatus.CLEAN)
    notes = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["room_number"]
        indexes = [models.Index(fields=["room_type", "status"])]

    def __str__(self):
        return f"Room {self.room_number} ({self.room_type.name})"


class RoomInspectionReport(TimeStampedModel):
    """Append-only observation submitted by the dedicated inspection role."""
    class InspectionStatus(models.TextChoices):
        CLEAR = "CLEAR", "No issue observed"
        ISSUE = "ISSUE", "Issue observed"
        UNABLE = "UNABLE", "Unable to inspect"

    class FollowUpStatus(models.TextChoices):
        OPEN = "OPEN", "Open"
        INVESTIGATING = "INVESTIGATING", "Investigating"
        RESOLVED = "RESOLVED", "Resolved"
        DISMISSED = "DISMISSED", "Dismissed"

    room = models.ForeignKey(Room, on_delete=models.PROTECT, related_name="inspection_reports")
    reporter = models.ForeignKey("accounts.User", on_delete=models.PROTECT, related_name="room_inspection_reports")
    inspected_at = models.DateTimeField(default=timezone.now, db_index=True)
    inspection_status = models.CharField(max_length=12, choices=InspectionStatus.choices, default=InspectionStatus.CLEAR, db_index=True)
    observations = models.TextField(blank=True, default="")
    suspected_occupancy_discrepancy = models.BooleanField(default=False, db_index=True)
    follow_up_status = models.CharField(max_length=16, choices=FollowUpStatus.choices, default=FollowUpStatus.OPEN, db_index=True)
    idempotency_key = models.CharField(max_length=80)

    class Meta:
        ordering = ["-inspected_at", "-pk"]
        constraints = [models.UniqueConstraint(fields=["reporter", "idempotency_key"], name="unique_inspection_report_idempotency")]
        indexes = [models.Index(fields=["room", "follow_up_status", "-inspected_at"], name="rooms_inspect_follow_idx")]

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        if self.pk:
            original = type(self).objects.filter(pk=self.pk).values("follow_up_status").first()
            if original and original["follow_up_status"] != self.follow_up_status:
                update_fields = set(kwargs.get("update_fields") or ())
                if update_fields != {"follow_up_status", "updated_at"}:
                    raise ValidationError("Only the authorized follow-up workflow may update this report.")
            elif original:
                raise ValidationError("Inspection report evidence is append-only.")
        self.observations = str(self.observations or "").strip()[:2000]
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Inspection reports cannot be deleted.")
