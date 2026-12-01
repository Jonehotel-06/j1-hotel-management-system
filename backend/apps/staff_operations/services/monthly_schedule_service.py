"""Monthly scheduling + schedule-linked attendance status.

All rules here are server-side. The service reuses the existing
``create_shift_assignment`` / ``cancel_shift_assignment`` commands so overlap
prevention, approved-leave conflicts and idempotency behave exactly as they
do for single shifts.
"""
from __future__ import annotations

import calendar
import math
import secrets
from datetime import date, datetime, time, timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.capabilities import has_capability
from apps.accounts.models import User
from apps.audit.services import log_action
from apps.core.utils import hotel_today

from ..models import (
    AttendanceRecord, LeaveRequest, MonthlySchedule, MonthlyScheduleEntry, MonthlyScheduleStaff, StaffProfile,
    PublicHoliday, ShiftAssignment, ShiftPattern, ShiftTemplate,
)
from .staff_operations_service import cancel_shift_assignment, create_shift_assignment


def _reference(prefix: str) -> str:
    return f"{prefix}-{timezone.now():%Y%m%d}-{secrets.token_hex(6).upper()}"


def month_bounds(year: int, month: int) -> tuple[date, date]:
    last = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last)


def _require_shift_manage(actor: User) -> None:
    if not has_capability(actor, "shift.manage"):
        raise PermissionDenied("This user cannot manage staff schedules.")


def _norm_dept(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        from apps.accounts.departments import _normalize_department_code
        return _normalize_department_code(raw) or raw.upper()
    except Exception:
        return raw.upper()


DEFAULT_SHIFT_PATTERNS = (
    ("P52", "Standard 5 Days On / 2 Days Off", 5, 2),
    ("P61", "6 Days On / 1 Day Off", 6, 1),
    ("P31", "3 Days On / 1 Day Off", 3, 1),
    ("P21", "2 Days On / 1 Day Off", 2, 1),
    ("P42", "4 Days On / 2 Days Off", 4, 2),
)


def ensure_default_shift_patterns_and_templates() -> list[ShiftPattern]:
    """Ensure baseline shift patterns and a default day shift template exist if none are configured."""
    default_tpl = ShiftTemplate.objects.filter(is_active=True).order_by("start_time").first()
    if default_tpl is None:
        default_tpl, _ = ShiftTemplate.objects.get_or_create(
            code="STD-DAY",
            defaults={
                "name": "Standard Day Shift",
                "department": "",
                "start_time": time(8, 0),
                "end_time": time(17, 0),
                "unpaid_break_minutes": 60,
                "is_active": True,
            },
        )
    if not ShiftPattern.objects.filter(is_active=True).exists():
        for code, name, work_days, rest_days in DEFAULT_SHIFT_PATTERNS:
            ShiftPattern.objects.get_or_create(
                code=code,
                defaults={
                    "name": name,
                    "department": "",
                    "mode": ShiftPattern.Mode.SIMPLE,
                    "work_days": work_days,
                    "rest_days": rest_days,
                    "default_template": default_tpl,
                    "is_active": True,
                },
            )
    return list(ShiftPattern.objects.filter(is_active=True).select_related("default_template"))


def _staff_for_schedule(schedule: MonthlySchedule):
    """Active operational staff in scope for a schedule (optionally one department)."""
    qs = (
        User.objects.filter(is_active=True)
        .exclude(role=User.Role.GUEST)
        .exclude(role=User.Role.ADMIN)
        .exclude(staff_profile__employment_status__in=[StaffProfile.EmploymentStatus.INACTIVE, StaffProfile.EmploymentStatus.SUSPENDED])
        .filter(Q(staff_profile__employment_end_date__isnull=True) | Q(staff_profile__employment_end_date__gt=hotel_today()))
        .select_related("staff_profile")
    )
    if schedule.department:
        # Department is resolved from the staff profile / role, never trusted blindly.
        from apps.accounts.departments import department_for_user

        target_dept = _norm_dept(schedule.department)
        staff = [
            u for u in qs.order_by("last_name", "first_name", "pk")
            if _norm_dept(department_for_user(u)) == target_dept
        ]
        return staff
    return list(qs.order_by("last_name", "first_name", "pk"))


def _department_of(staff: User) -> str:
    try:
        from apps.accounts.departments import department_for_user
        return department_for_user(staff) or _norm_dept(getattr(staff, "department", ""))
    except Exception:
        return ""


def _approved_leave_dates(staff: User, start: date, end: date) -> set[date]:
    days: set[date] = set()
    for req in LeaveRequest.objects.filter(
        staff=staff, status=LeaveRequest.Status.APPROVED,
        start_date__lte=end, end_date__gte=start,
    ):
        cur = max(req.start_date, start)
        stop = min(req.end_date, end)
        while cur <= stop:
            days.add(cur)
            cur += timedelta(days=1)
    return days


def _holiday_dates(start: date, end: date) -> dict[date, str]:
    return {
        h.date: h.name
        for h in PublicHoliday.objects.filter(is_active=True, date__gte=start, date__lte=end)
    }


def _pattern_for(staff: User, department: str, patterns: list[ShiftPattern]) -> ShiftPattern | None:
    """Pattern precedence: the individual staff member wins, then the
    department, then the hotel-wide default. Staff are never forced into one
    shared cycle."""
    # 1. The staff member's own assigned pattern (set on the staff profile).
    try:
        own_id = staff.staff_profile.shift_pattern_id
    except Exception:  # no profile / no column yet — fall through
        own_id = None
    if own_id:
        for pat in patterns:
            if pat.pk == own_id:
                return pat
        own_pat = ShiftPattern.objects.select_related("default_template").filter(pk=own_id, is_active=True).first()
        if own_pat is not None:
            return own_pat
    # 2. A department-specific pattern.
    norm_dept = _norm_dept(department)
    for pat in patterns:
        if pat.department and _norm_dept(pat.department) == norm_dept:
            return pat
    # 3. The hotel-wide (departmentless) pattern.
    for pat in patterns:
        if not pat.department:
            return pat
    return None


def _template_for(pattern: ShiftPattern | None, department: str) -> ShiftTemplate | None:
    if pattern is not None and pattern.default_template_id:
        tpl = pattern.default_template
        if tpl.is_active:
            return tpl
    norm_dept = _norm_dept(department)
    active_templates = list(ShiftTemplate.objects.filter(is_active=True).order_by("start_time"))
    for tpl in active_templates:
        if tpl.department and _norm_dept(tpl.department) == norm_dept:
            return tpl
    for tpl in active_templates:
        if not tpl.department:
            return tpl
    if active_templates:
        return active_templates[0]
    default_tpl, _ = ShiftTemplate.objects.get_or_create(
        code="STD-DAY",
        defaults={
            "name": "Standard Day Shift",
            "department": "",
            "start_time": time(8, 0),
            "end_time": time(17, 0),
            "unpaid_break_minutes": 60,
            "is_active": True,
        },
    )
    return default_tpl


@transaction.atomic
def generate_monthly_schedule(
    *, schedule: MonthlySchedule, actor: User, patterns: list[ShiftPattern] | None = None,
    staff_ids: list[int] | None = None, overwrite_manual: bool = False,
    pattern_id: int | None = None, template_id: int | None = None,
) -> dict:
    """(Re)generate entries for every day of the schedule month.

    Manual overrides are preserved unless ``overwrite_manual`` is True.
    Returns a small summary for the UI.
    """
    _require_shift_manage(actor)
    schedule = MonthlySchedule.objects.select_for_update().get(pk=schedule.pk)
    if schedule.status != MonthlySchedule.Status.DRAFT:
        raise ValidationError("Only draft schedules can be regenerated; edit published days individually.")
    start, end = month_bounds(schedule.year, schedule.month)
    if patterns is None:
        patterns = list(ShiftPattern.objects.filter(is_active=True).select_related("default_template"))
        if not patterns:
            patterns = ensure_default_shift_patterns_and_templates()
    staff_list = _staff_for_schedule(schedule)
    roster = {}
    if schedule.explicit_staff:
        roster = {r.staff_id: r for r in MonthlyScheduleStaff.objects.filter(schedule=schedule).select_related("pattern", "template")}
        if not roster:
            raise ValidationError("Add staff to this monthly schedule before generating it.")
        staff_list = [u for u in staff_list if u.pk in roster]
        if set(roster) != {u.pk for u in staff_list}:
            raise ValidationError("Some assigned staff are no longer eligible. Review the roster before generating.")
    if staff_ids is not None:
        wanted = set(int(x) for x in staff_ids)
        available = {u.pk for u in staff_list}
        if not wanted or not wanted.issubset(available):
            raise ValidationError({"staff_ids": "Select eligible staff assigned to this schedule."})
        staff_list = [u for u in staff_list if u.pk in wanted]
    holidays = _holiday_dates(start, end)
    created = updated = skipped_manual = 0

    # Explicit choices from the manager override the pattern defaults; they are
    # validation-checked here because the browser's word is never trusted.
    forced_pattern = None
    if pattern_id:
        forced_pattern = ShiftPattern.objects.filter(pk=pattern_id, is_active=True).first()
        if forced_pattern is None:
            raise ValidationError({"pattern_id": "Choose an active shift pattern."})
    forced_template = None
    if template_id:
        forced_template = ShiftTemplate.objects.filter(pk=template_id, is_active=True).first()
        if forced_template is None:
            raise ValidationError({"template_id": "Choose an active shift template."})

    for staff in staff_list:
        dept = _department_of(staff)
        member = roster.get(staff.pk)
        if member and ((member.pattern_id and not member.pattern.is_active) or (member.template_id and not member.template.is_active)):
            raise ValidationError("An assigned staff override is inactive. Update the roster before generating.")
        pattern = forced_pattern or (member.pattern if member and member.pattern_id else None) or _pattern_for(staff, dept, patterns)
        template = forced_template or (member.template if member and member.template_id else None) or _template_for(pattern, dept)
        leave_days = _approved_leave_dates(staff, start, end)
        # Pattern phase is anchored to the 1st of the month so regeneration is stable.
        for offset in range((end - start).days + 1):
            day = start + timedelta(days=offset)
            existing = MonthlyScheduleEntry.objects.filter(schedule=schedule, staff=staff, date=day).first()
            if existing is not None and existing.is_manual_override and not overwrite_manual:
                skipped_manual += 1
                continue
            if day in holidays:
                day_type = MonthlyScheduleEntry.DayType.HOLIDAY
            elif day in leave_days:
                day_type = MonthlyScheduleEntry.DayType.LEAVE
            elif pattern is not None and not pattern.is_work_day(offset):
                day_type = MonthlyScheduleEntry.DayType.OFF
            else:
                day_type = MonthlyScheduleEntry.DayType.WORK
            start_t = template.start_time if (template and day_type == MonthlyScheduleEntry.DayType.WORK) else None
            end_t = template.end_time if (template and day_type == MonthlyScheduleEntry.DayType.WORK) else None
            values = {
                "day_type": day_type,
                "template": template if day_type == MonthlyScheduleEntry.DayType.WORK else None,
                "pattern": pattern,
                "start_time": start_t,
                "end_time": end_t,
                "department": dept,
            }
            if existing is None:
                MonthlyScheduleEntry.objects.create(schedule=schedule, staff=staff, date=day, **values)
                created += 1
            else:
                for key, value in values.items():
                    setattr(existing, key, value)
                if overwrite_manual:
                    existing.is_manual_override = False
                existing.save(update_fields=[*values.keys(), "is_manual_override", "updated_at"])
                updated += 1
    log_action(actor=actor, action="MONTHLY_SCHEDULE_GENERATED", instance=schedule,
               metadata={"reference": schedule.reference, "created": created, "updated": updated,
                         "skipped_manual": skipped_manual, "overwrite_manual": bool(overwrite_manual)})
    return {"created": created, "updated": updated, "skipped_manual": skipped_manual}


@transaction.atomic
def update_schedule_entry(*, entry: MonthlyScheduleEntry, actor: User, day_type: str | None = None,
                          template_id: int | None = None, start_time: time | None = None,
                          end_time: time | None = None, notes: str | None = None) -> MonthlyScheduleEntry:
    """Manual day edit. Marks the entry as a manual override and, when the
    schedule is already published, keeps the materialised shift in sync."""
    _require_shift_manage(actor)
    entry = MonthlyScheduleEntry.objects.select_for_update().select_related("schedule", "staff").get(pk=entry.pk)
    schedule = entry.schedule
    if schedule.status == MonthlySchedule.Status.ARCHIVED:
        raise ValidationError("An archived schedule cannot be edited.")
    if day_type is not None:
        if day_type not in MonthlyScheduleEntry.DayType.values:
            raise ValidationError({"day_type": "Invalid day type."})
        entry.day_type = day_type
    if template_id is not None:
        tpl = ShiftTemplate.objects.filter(pk=template_id).first()
        if tpl is None:
            raise ValidationError({"template_id": "Shift template not found."})
        if not tpl.is_active:
            raise ValidationError({"template_id": "An inactive shift template cannot be assigned."})
        entry.template = tpl
        if start_time is None:
            start_time = tpl.start_time
        if end_time is None:
            end_time = tpl.end_time
    if start_time is not None:
        entry.start_time = start_time
    if end_time is not None:
        entry.end_time = end_time
    if notes is not None:
        entry.notes = notes[:2000]
    entry.is_manual_override = True
    entry.save()
    log_action(actor=actor, action="MONTHLY_SCHEDULE_ENTRY_UPDATED", instance=schedule,
               metadata={"reference": schedule.reference, "staff_id": entry.staff_id,
                         "date": entry.date.isoformat(), "day_type": entry.day_type})
    if schedule.status == MonthlySchedule.Status.PUBLISHED:
        _sync_published_entry(entry=entry, actor=actor)
    return entry


def _entry_datetimes(entry: MonthlyScheduleEntry) -> tuple[datetime, datetime] | None:
    if entry.day_type != MonthlyScheduleEntry.DayType.WORK:
        return None
    start_t = entry.start_time or (entry.template.start_time if entry.template else None)
    end_t = entry.end_time or (entry.template.end_time if entry.template else None)
    if start_t is None or end_t is None:
        return None
    tz = timezone.get_current_timezone()
    start_dt = timezone.make_aware(datetime.combine(entry.date, start_t), tz)
    end_dt = timezone.make_aware(datetime.combine(entry.date, end_t), tz)
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)  # overnight shift
    return start_dt, end_dt


def _sync_published_entry(*, entry: MonthlyScheduleEntry, actor: User) -> None:
    """Keep the materialised ShiftAssignment in step with a published entry."""
    existing = entry.shift_assignment
    datetimes = _entry_datetimes(entry)
    if existing is not None and existing.status == ShiftAssignment.Status.COMPLETED:
        raise ValidationError("A completed shift cannot be changed through the schedule. Use the authorised correction workflow.")
    if datetimes is None:
        if existing is not None and existing.status == ShiftAssignment.Status.SCHEDULED:
            cancel_shift_assignment(shift=existing, actor=actor, reason=f"Monthly schedule entry changed to {entry.day_type}.")
        entry.shift_assignment = None
        entry.save(update_fields=["shift_assignment", "updated_at"])
        return
    start_dt, end_dt = datetimes
    if existing is not None and existing.status == ShiftAssignment.Status.SCHEDULED:
        if (existing.planned_start_at == start_dt and existing.planned_end_at == end_dt
                and existing.template_id == entry.template_id and existing.department == (entry.department or "")):
            return
        cancel_shift_assignment(shift=existing, actor=actor, reason="Monthly schedule entry rescheduled.")
        entry.shift_assignment = None
    shift, _ = create_shift_assignment(
        staff=entry.staff, actor=actor, planned_start_at=start_dt, planned_end_at=end_dt,
        template=entry.template, department=entry.department or "",
        # Each authorised edit is a new operation. Reusing the original
        # publish key would return the now-cancelled shift without recreating it.
        idempotency_key=f"monthly-edit:{entry.pk}:{secrets.token_hex(16)}",
    )
    shift.monthly_schedule = entry.schedule
    shift.save(update_fields=["monthly_schedule", "updated_at"])
    entry.shift_assignment = shift
    entry.save(update_fields=["shift_assignment", "updated_at"])


@transaction.atomic
def publish_monthly_schedule(*, schedule: MonthlySchedule, actor: User) -> dict:
    """Materialise WORK entries as ShiftAssignments and lock the schedule.

    Conflicts (overlap / approved leave) are reported per entry and the
    materialisation is rolled back, leaving the draft for correction. Existing
    materialised entries are skipped on a successful idempotent retry.
    """
    _require_shift_manage(actor)
    schedule = MonthlySchedule.objects.select_for_update().get(pk=schedule.pk)
    if schedule.status == MonthlySchedule.Status.PUBLISHED:
        return {"created": 0, "skipped": 0, "conflicts": [], "already_published": True}
    if schedule.status == MonthlySchedule.Status.ARCHIVED:
        raise ValidationError("An archived schedule cannot be published.")
    if schedule.explicit_staff:
        roster_ids = set(schedule.staff_roster.values_list("staff_id", flat=True))
        if not roster_ids:
            raise ValidationError("Add staff before publishing the schedule.")
        start, end = month_bounds(schedule.year, schedule.month)
        expected_days = (end - start).days + 1
        from django.db.models import Count
        counts = dict(schedule.entries.filter(staff_id__in=roster_ids).values("staff_id").annotate(total=Count("id")).values_list("staff_id", "total"))
        if any(counts.get(staff_id, 0) != expected_days for staff_id in roster_ids):
            raise ValidationError("Generate the complete schedule for every assigned staff member before publishing.")
    created = skipped = 0
    conflicts: list[dict] = []
    with transaction.atomic():
        entries = MonthlyScheduleEntry.objects.select_related("staff", "template", "shift_assignment").filter(schedule=schedule).order_by("date", "staff_id")
        for entry in entries:
            if entry.day_type != MonthlyScheduleEntry.DayType.WORK:
                continue
            if entry.shift_assignment_id:
                if entry.shift_assignment.status not in (ShiftAssignment.Status.SCHEDULED, ShiftAssignment.Status.COMPLETED):
                    conflicts.append({"entry_id": entry.pk, "staff_id": entry.staff_id, "staff_name": entry.staff.full_name,
                                      "date": entry.date.isoformat(), "error": "The linked shift has been cancelled."})
                else:
                    skipped += 1
                continue
            datetimes = _entry_datetimes(entry)
            if datetimes is None:
                conflicts.append({"entry_id": entry.pk, "staff_id": entry.staff_id, "staff_name": entry.staff.full_name, "date": entry.date.isoformat(),
                                  "error": "Working day has no shift times. Set a template or start/end times."})
                continue
            start_dt, end_dt = datetimes
            try:
                shift, was_created = create_shift_assignment(
                    staff=entry.staff, actor=actor, planned_start_at=start_dt, planned_end_at=end_dt,
                    template=entry.template, department=entry.department or "",
                    idempotency_key=f"monthly:{schedule.reference}:{entry.staff_id}:{entry.date.isoformat()}",
                )
                if (shift.status != ShiftAssignment.Status.SCHEDULED or shift.staff_id != entry.staff_id
                        or shift.planned_start_at != start_dt or shift.planned_end_at != end_dt):
                    conflicts.append({"entry_id": entry.pk, "staff_id": entry.staff_id,
                                      "staff_name": entry.staff.full_name, "date": entry.date.isoformat(),
                                      "error": "An earlier shift with this schedule key no longer matches. Correct the shift before publishing."})
                    continue
                shift.monthly_schedule = schedule
                shift.save(update_fields=["monthly_schedule", "updated_at"])
                entry.shift_assignment = shift
                entry.save(update_fields=["shift_assignment", "updated_at"])
                if was_created:
                    created += 1
                else:
                    skipped += 1
            except ValidationError as exc:
                message = exc.messages[0] if getattr(exc, "messages", None) else str(exc)
                conflicts.append({"entry_id": entry.pk, "staff_id": entry.staff_id, "staff_name": entry.staff.full_name, "date": entry.date.isoformat(), "error": message})
        if conflicts:
            transaction.set_rollback(True)
    if conflicts:
        log_action(actor=actor, action="MONTHLY_SCHEDULE_PUBLISH_BLOCKED", instance=schedule,
                   metadata={"reference": schedule.reference, "conflicts": len(conflicts)})
        return {"created": 0, "skipped": 0, "conflicts": conflicts, "already_published": False, "published": False}
    schedule.status = MonthlySchedule.Status.PUBLISHED
    schedule.published_by = actor
    schedule.published_at = timezone.now()
    schedule.save(update_fields=["status", "published_by", "published_at", "updated_at"])
    log_action(actor=actor, action="MONTHLY_SCHEDULE_PUBLISHED", instance=schedule,
               metadata={"reference": schedule.reference, "created": created, "skipped": skipped,
                         "conflicts": len(conflicts)})
    return {"created": created, "skipped": skipped, "conflicts": conflicts, "already_published": False, "published": True}


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlmb / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def attendance_status_for_day(*, staff: User, day: date, grace_minutes: int) -> dict:
    """Schedule-linked attendance status for one staff member on one date.

    Priority: approved leave → public holiday → scheduled shift (present /
    late / absent / missing check-out) → off duty / unscheduled. Off-duty and
    leave days are never reported as absent.
    """
    # Approved leave?
    on_leave = LeaveRequest.objects.filter(
        staff=staff, status=LeaveRequest.Status.APPROVED, start_date__lte=day, end_date__gte=day,
    ).exists()
    if on_leave:
        return {"status": "ON_LEAVE", "label": "On approved leave", "late_minutes": None}
    holiday = PublicHoliday.objects.filter(is_active=True, date=day).first()
    if holiday is not None:
        return {"status": "HOLIDAY", "label": f"Public holiday — {holiday.name}", "late_minutes": None}

    # Scheduled shift covering this date (local hotel date of planned start)?
    shift = (
        ShiftAssignment.objects.filter(staff=staff, status__in=[ShiftAssignment.Status.SCHEDULED, ShiftAssignment.Status.COMPLETED])
        .filter(planned_start_at__date=day)
        .order_by("planned_start_at")
        .first()
    )
    record = AttendanceRecord.objects.filter(staff=staff, business_date=day).order_by("-clock_in_at").first()
    if shift is None:
        if record is not None:
            return {"status": "UNSCHEDULED_PRESENT", "label": "Present (no scheduled shift)", "late_minutes": None,
                    "record_reference": record.reference}
        # Was the person scheduled off via a monthly entry?
        entry = MonthlyScheduleEntry.objects.filter(staff=staff, date=day, day_type=MonthlyScheduleEntry.DayType.OFF).first()
        if entry is not None:
            return {"status": "OFF_DUTY", "label": "Off duty", "late_minutes": None}
        return {"status": "OFF_DUTY", "label": "Off duty / not scheduled", "late_minutes": None}

    if record is None:
        # Future day: not absent yet.
        if day > hotel_today():
            return {"status": "SCHEDULED", "label": "Scheduled", "late_minutes": None,
                    "scheduled_start_at": shift.planned_start_at.isoformat()}
        return {"status": "ABSENT", "label": "Absent", "late_minutes": None,
                "scheduled_start_at": shift.planned_start_at.isoformat()}

    late_minutes = max(0, int((record.clock_in_at - shift.planned_start_at).total_seconds() // 60))
    is_late = late_minutes > int(grace_minutes or 0)
    if record.clock_out_at is None and record.status in (AttendanceRecord.Status.ON_DUTY, AttendanceRecord.Status.ON_BREAK):
        status = "LATE" if is_late else "PRESENT"
        label = "Late — still on duty" if is_late else "Present — on duty"
    elif record.clock_out_at is None:
        status = "MISSING_CHECKOUT"
        label = "Missing check-out"
    else:
        status = "LATE" if is_late else "PRESENT"
        label = "Late" if is_late else "Present"
    return {"status": status, "label": label, "late_minutes": late_minutes,
            "scheduled_start_at": shift.planned_start_at.isoformat(),
            "record_reference": record.reference}
