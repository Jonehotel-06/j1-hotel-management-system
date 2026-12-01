"""Centralised attendance configuration and correction audit trail.

``AttendanceSettings`` is a singleton (pk=1) row an administrator edits from
the Workforce → Attendance settings tab. Every method is independently
switchable so the hotel can run self / GPS / manager-recorded attendance
while the DigitalPersona fingerprint reader is being repaired — the
fingerprint code paths are untouched.

``AttendanceCorrection`` preserves the original record, the corrected values,
who corrected them, when, and why. Staff can never edit attendance history;
corrections are append-only evidence.
"""
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from apps.core.models import TimeStampedModel


class AttendanceSettings(TimeStampedModel):
    """Singleton attendance configuration (pk is forced to 1 on save)."""

    enable_fingerprint = models.BooleanField(default=True, help_text="Fingerprint terminal attendance (existing reader).")
    enable_face = models.BooleanField(default=False, help_text="Facial verification (descriptor matching; see README limitation).")
    enable_self_attendance = models.BooleanField(
        default=False,
        help_text="Authenticated staff may clock in/out from their own device (bypasses the Receptionist Desktop rule).",
    )
    enable_gps = models.BooleanField(default=False, help_text="GPS location check on self-attendance.")
    enforce_gps_radius = models.BooleanField(
        default=False,
        help_text="When on, self-attendance outside the radius is refused. When off, the distance is recorded but not enforced.",
    )
    enable_manager_record = models.BooleanField(default=True, help_text="Managers/supervisors may record attendance on behalf of staff.")
    hotel_latitude = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    hotel_longitude = models.DecimalField(max_digits=10, decimal_places=7, null=True, blank=True)
    gps_radius_meters = models.PositiveIntegerField(default=500, validators=[MinValueValidator(10), MaxValueValidator(100000)])
    grace_period_minutes = models.PositiveSmallIntegerField(
        default=10, validators=[MinValueValidator(0), MaxValueValidator(720)],
        help_text="Clock-ins within this many minutes of the scheduled start count as on time (classification only; payroll deductions stay governed by the lateness policy).",
    )
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="attendance_settings_updates")

    class Meta:
        verbose_name = "Attendance settings"
        verbose_name_plural = "Attendance settings"

    def __str__(self):
        return "Attendance settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_settings(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class AttendanceCorrection(TimeStampedModel):
    """Append-only correction evidence. The original record is never rewritten
    silently: the before/after snapshots live here and in the audit log."""

    class Status(models.TextChoices):
        APPLIED = "APPLIED", "Applied"
        REJECTED = "REJECTED", "Rejected"

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    record = models.ForeignKey("AttendanceRecord", on_delete=models.PROTECT, related_name="corrections")
    staff = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="attendance_corrections")
    corrected_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="attendance_corrections_made")
    reason = models.TextField()
    before = models.JSONField(default=dict, blank=True)
    after = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.APPLIED, db_index=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["record", "created_at"])]

    def __str__(self):
        return f"{self.reference} · {self.staff.full_name} · {self.status}"
