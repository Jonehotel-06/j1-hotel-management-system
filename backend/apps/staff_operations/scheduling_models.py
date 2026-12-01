"""Flexible shift patterns and monthly staff scheduling.

These models sit ON TOP of the existing ShiftTemplate / ShiftAssignment
records — they never replace them:

* ``ShiftPattern`` — a reusable work/rest cycle (e.g. 5 on / 2 off, or a
  custom WORK/OFF sequence) with an optional default shift template.
* ``MonthlySchedule`` — one manager-owned monthly plan (draft → published).
* ``MonthlyScheduleEntry`` — one staff member on one date: WORK (with a
  template + times), OFF, LEAVE or HOLIDAY. Publishing materialises WORK
  entries as ordinary ``ShiftAssignment`` rows through the existing
  non-overlap service, so attendance, payroll lateness and reporting keep
  working unchanged.
* ``PublicHoliday`` — hotel-wide holidays that auto-mark entries.

Manual edits set ``is_manual_override`` so a later auto-generation never
silently overwrites a manager's deliberate change.
"""
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from apps.core.models import TimeStampedModel


class ShiftPattern(TimeStampedModel):
    """Reusable work/rest cycle. ``mode`` is SIMPLE (N on / M off) or CUSTOM."""

    class Mode(models.TextChoices):
        SIMPLE = "SIMPLE", "Simple (N days on, M days off)"
        CUSTOM = "CUSTOM", "Custom WORK/OFF sequence"

    code = models.CharField(max_length=40, unique=True, db_index=True)
    name = models.CharField(max_length=120)
    department = models.CharField(max_length=120, blank=True, default="", db_index=True,
                                  help_text="Blank = available to every department.")
    mode = models.CharField(max_length=10, choices=Mode.choices, default=Mode.SIMPLE, db_index=True)
    work_days = models.PositiveSmallIntegerField(default=5, validators=[MinValueValidator(1), MaxValueValidator(31)])
    rest_days = models.PositiveSmallIntegerField(default=2, validators=[MinValueValidator(0), MaxValueValidator(31)])
    # CUSTOM only: ordered list of "WORK"/"OFF" tokens, e.g. ["WORK","WORK","OFF"].
    custom_sequence = models.JSONField(default=list, blank=True)
    default_template = models.ForeignKey(
        "ShiftTemplate", null=True, blank=True, on_delete=models.SET_NULL, related_name="shift_patterns"
    )
    start_offset = models.PositiveSmallIntegerField(
        default=0, validators=[MinValueValidator(0), MaxValueValidator(31)],
        help_text="Days into the cycle the pattern starts on (0 = first day is a work day).",
    )
    is_active = models.BooleanField(default=True, db_index=True)
    notes = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["department", "name"]
        indexes = [models.Index(fields=["is_active", "department"])]

    def __str__(self):
        return f"{self.code} · {self.name}"

    def cycle(self) -> list[str]:
        """Return one full cycle as a list of WORK/OFF tokens."""
        if self.mode == self.Mode.CUSTOM and self.custom_sequence:
            return ["WORK" if str(t).upper().startswith("W") else "OFF" for t in self.custom_sequence]
        return ["WORK"] * int(self.work_days or 1) + ["OFF"] * int(self.rest_days or 0)

    def is_work_day(self, day_index: int) -> bool:
        cycle = self.cycle()
        if not cycle:
            return True
        return cycle[(int(day_index) + int(self.start_offset or 0)) % len(cycle)] == "WORK"


class PublicHoliday(TimeStampedModel):
    date = models.DateField(unique=True, db_index=True)
    name = models.CharField(max_length=160)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["date"]

    def __str__(self):
        return f"{self.date} · {self.name}"


class MonthlySchedule(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        PUBLISHED = "PUBLISHED", "Published"
        ARCHIVED = "ARCHIVED", "Archived"

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    title = models.CharField(max_length=160, blank=True, default="")
    year = models.PositiveSmallIntegerField(validators=[MinValueValidator(2000), MaxValueValidator(2100)], db_index=True)
    month = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(12)], db_index=True)
    department = models.CharField(max_length=120, blank=True, default="", db_index=True,
                                  help_text="Blank = whole hotel. Otherwise only this department's staff.")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="monthly_schedules_created")
    published_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="monthly_schedules_published")
    published_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True, default="")
    explicit_staff = models.BooleanField(default=False, help_text="Use the selected roster rather than legacy department-wide generation.")

    class Meta:
        ordering = ["-year", "-month", "-created_at"]
        indexes = [models.Index(fields=["year", "month", "department"])]
        constraints = [
            models.UniqueConstraint(fields=["year", "month", "department"], name="unique_monthly_schedule_per_dept"),
        ]

    def __str__(self):
        return f"{self.reference} · {self.year}-{self.month:02d} · {self.department or 'All departments'} · {self.status}"


class MonthlyScheduleStaff(TimeStampedModel):
    """The selected employees and optional month-specific overrides."""
    schedule = models.ForeignKey(MonthlySchedule, on_delete=models.CASCADE, related_name="staff_roster")
    staff = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="monthly_roster_memberships")
    pattern = models.ForeignKey(ShiftPattern, null=True, blank=True, on_delete=models.PROTECT)
    template = models.ForeignKey("ShiftTemplate", null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["schedule", "staff"], name="unique_monthly_roster_staff")]


class MonthlyScheduleEntry(TimeStampedModel):
    class DayType(models.TextChoices):
        WORK = "WORK", "Working day"
        OFF = "OFF", "Off day"
        LEAVE = "LEAVE", "Leave day"
        HOLIDAY = "HOLIDAY", "Public holiday"

    schedule = models.ForeignKey(MonthlySchedule, on_delete=models.CASCADE, related_name="entries")
    staff = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="schedule_entries")
    date = models.DateField(db_index=True)
    day_type = models.CharField(max_length=10, choices=DayType.choices, default=DayType.WORK, db_index=True)
    template = models.ForeignKey("ShiftTemplate", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="schedule_entries")
    pattern = models.ForeignKey(ShiftPattern, null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="schedule_entries")
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    department = models.CharField(max_length=120, blank=True, default="", db_index=True)
    is_manual_override = models.BooleanField(default=False, db_index=True,
                                             help_text="True when a manager edited this day by hand; auto-generation preserves it.")
    shift_assignment = models.ForeignKey("ShiftAssignment", null=True, blank=True, on_delete=models.SET_NULL,
                                         related_name="schedule_entries")
    notes = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["date", "staff__last_name", "staff__first_name"]
        indexes = [
            models.Index(fields=["schedule", "date"]),
            models.Index(fields=["staff", "date"]),
        ]
        constraints = [
            models.UniqueConstraint(fields=["schedule", "staff", "date"], name="unique_schedule_entry_per_staff_day"),
        ]

    def __str__(self):
        return f"{self.schedule.reference} · {self.staff.full_name} · {self.date} · {self.day_type}"
