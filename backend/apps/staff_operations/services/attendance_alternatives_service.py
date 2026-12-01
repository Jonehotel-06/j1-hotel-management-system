"""Alternative attendance: self (login), GPS, manager-recorded, corrections.

Every path writes through the SAME AttendanceRecord / AttendanceEvent tables
as the fingerprint terminal, so reporting, payroll lateness and audit history
stay unified. Staff can never record for anyone else; manager-recorded
entries are always flagged ``is_manual`` with the recorder named.
"""
from __future__ import annotations

import secrets
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from apps.accounts.capabilities import has_capability
from apps.accounts.models import User
from apps.audit.services import log_action

from ..models import AttendanceCorrection, AttendanceEvent, AttendanceRecord, AttendanceSettings
from .monthly_schedule_service import haversine_meters
from .staff_operations_service import _attendance_event, _open_attendance_record, _reference


def _decimal(value, field: str) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValidationError({field: "Enter a valid number."}) from exc


def verify_gps(*, latitude, longitude, accuracy=None) -> dict:
    """Check a reported position against the configured hotel location.

    Returns ``{"within_radius": bool|None, "distance_meters": float|None}``.
    ``within_radius`` is None when GPS cannot be judged (no hotel location
    configured). GPS is supporting evidence only — it is recorded, never
    treated as proof of physical presence.
    """
    settings_obj = AttendanceSettings.get_settings()
    if settings_obj.hotel_latitude is None or settings_obj.hotel_longitude is None:
        return {"within_radius": None, "distance_meters": None, "configured": False}
    lat = float(_decimal(latitude, "latitude"))
    lon = float(_decimal(longitude, "longitude"))
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValidationError({"latitude": "Latitude must be between -90 and 90; longitude between -180 and 180."})
    distance = haversine_meters(lat, lon, float(settings_obj.hotel_latitude), float(settings_obj.hotel_longitude))
    return {
        "within_radius": distance <= float(settings_obj.gps_radius_meters),
        "distance_meters": round(distance, 1),
        "configured": True,
        "radius_meters": int(settings_obj.gps_radius_meters),
    }


@transaction.atomic
def record_manual_attendance(
    *, staff: User, actor: User, action: str, occurred_at: datetime, reason: str,
    idempotency_key: str = "", shift_reference: str = "",
) -> tuple[AttendanceRecord, bool]:
    """Manager/supervisor records attendance on behalf of a staff member.

    Requires ``attendance.manage`` + the manager-record method enabled.
    The record is flagged manual, the recorder is named, and the reason is
    mandatory — this path can never be used silently.
    """
    settings_obj = AttendanceSettings.get_settings()
    if not settings_obj.enable_manager_record:
        raise PermissionDenied("Manager-recorded attendance is disabled in Attendance settings.")
    if not has_capability(actor, "attendance.manage"):
        raise PermissionDenied("Recording attendance for another staff member requires attendance management rights.")
    if actor.pk == staff.pk:
        raise ValidationError("Use your own clock-in controls for your own attendance; this form is for recording on behalf of another staff member.")
    cleaned_reason = str(reason or "").strip()
    if len(cleaned_reason) < 10:
        raise ValidationError({"reason": "Give a reason of at least 10 characters for manual attendance."})
    action = str(action or "").upper()
    if action not in (AttendanceEvent.Type.CLOCK_IN, AttendanceEvent.Type.CLOCK_OUT):
        raise ValidationError({"action": "Manual attendance supports CLOCK_IN and CLOCK_OUT only."})
    if not timezone.is_aware(occurred_at):
        raise ValidationError({"occurred_at": "Attendance time must include a timezone."})
    if not staff.is_active or not staff.is_staff_member:
        raise ValidationError("An active operational staff account is required.")

    # Idempotency: same key returns the existing record.
    key = str(idempotency_key or "").strip()
    if key:
        from .staff_operations_service import scoped_key

        scoped = scoped_key(prefix="attendance-manual", scope=f"staff:{staff.pk}:{action}", raw_key=key)
        prior = AttendanceEvent.objects.select_for_update().filter(source_key=scoped).first()
        if prior is not None:
            return prior.record, False
    else:
        scoped = f"attendance-manual:{staff.pk}:{secrets.token_hex(8)}"

    current = _open_attendance_record(staff=staff)
    if action == AttendanceEvent.Type.CLOCK_IN:
        if current is not None:
            raise ValidationError("This staff member already has an open attendance record. Clock them out first.")
        record = AttendanceRecord.objects.create(
            reference=_reference("ATT"), staff=staff, business_date=occurred_at.date(),
            status=AttendanceRecord.Status.ON_DUTY, clock_in_at=occurred_at,
            last_event_at=occurred_at, verification_method="MANUAL", recorded_by=actor, is_manual=True,
        )
        _attendance_event(record=record, event_type=action, source_key=scoped, actor=actor, occurred_at=occurred_at,
                          metadata={"manual": True, "reason": cleaned_reason[:500], "recorded_by": actor.email})
        created = True
    else:  # CLOCK_OUT
        if current is None:
            raise ValidationError("There is no open attendance record to clock out.")
        if current.status == AttendanceRecord.Status.ON_BREAK:
            raise ValidationError("End the active break before clocking out.")
        elapsed = max(0, int((occurred_at - current.clock_in_at).total_seconds() // 60))
        current.status = AttendanceRecord.Status.COMPLETED
        current.clock_out_at = occurred_at
        current.worked_minutes = max(0, elapsed - current.accumulated_break_minutes)
        current.last_event_at = occurred_at
        current.verification_method = current.verification_method or "MANUAL"
        current.recorded_by = actor
        current.is_manual = True
        current.save(update_fields=["status", "clock_out_at", "worked_minutes", "last_event_at",
                                    "verification_method", "recorded_by", "is_manual", "updated_at"])
        _attendance_event(record=current, event_type=action, source_key=scoped, actor=actor, occurred_at=occurred_at,
                          metadata={"manual": True, "reason": cleaned_reason[:500], "recorded_by": actor.email})
        record, created = current, True

    log_action(actor=actor, action="ATTENDANCE_MANUAL_RECORDED", instance=record,
               metadata={"staff_id": staff.pk, "action": action, "reason": cleaned_reason[:200],
                         "occurred_at": occurred_at.isoformat(), "reference": record.reference})
    return record, created


@transaction.atomic
def correct_attendance(
    *, record: AttendanceRecord, actor: User, reason: str,
    clock_in_at: datetime | None = None, clock_out_at: datetime | None = None,
    business_date=None,
) -> AttendanceCorrection:
    """Apply an audited correction. Original values are preserved in
    ``before``; the corrected values in ``after``; staff cannot call this."""
    if not has_capability(actor, "attendance.manage"):
        raise PermissionDenied("Correcting attendance requires attendance management rights.")
    cleaned_reason = str(reason or "").strip()
    if len(cleaned_reason) < 10:
        raise ValidationError({"reason": "Give a reason of at least 10 characters for an attendance correction."})
    record = AttendanceRecord.objects.select_for_update().get(pk=record.pk)
    before = {
        "clock_in_at": record.clock_in_at.isoformat() if record.clock_in_at else None,
        "clock_out_at": record.clock_out_at.isoformat() if record.clock_out_at else None,
        "business_date": record.business_date.isoformat() if record.business_date else None,
        "status": record.status,
    }
    if clock_in_at is not None:
        if not timezone.is_aware(clock_in_at):
            raise ValidationError({"clock_in_at": "Clock-in time must include a timezone."})
        record.clock_in_at = clock_in_at
    if clock_out_at is not None:
        if not timezone.is_aware(clock_out_at):
            raise ValidationError({"clock_out_at": "Clock-out time must include a timezone."})
        record.clock_out_at = clock_out_at
    if business_date is not None:
        record.business_date = business_date
    if record.clock_out_at is not None and record.clock_in_at is not None:
        if record.clock_out_at < record.clock_in_at:
            raise ValidationError("Clock-out cannot be before clock-in.")
        elapsed = max(0, int((record.clock_out_at - record.clock_in_at).total_seconds() // 60))
        record.worked_minutes = max(0, elapsed - record.accumulated_break_minutes)
        record.status = AttendanceRecord.Status.COMPLETED
    elif record.clock_out_at is None and record.status == AttendanceRecord.Status.COMPLETED:
        record.status = AttendanceRecord.Status.ON_DUTY
    record.verification_method = "CORRECTION"
    record.recorded_by = actor
    record.is_manual = True
    record.save()
    after = {
        "clock_in_at": record.clock_in_at.isoformat() if record.clock_in_at else None,
        "clock_out_at": record.clock_out_at.isoformat() if record.clock_out_at else None,
        "business_date": record.business_date.isoformat() if record.business_date else None,
        "status": record.status,
    }
    correction = AttendanceCorrection.objects.create(
        reference=_reference("COR"), record=record, staff=record.staff, corrected_by=actor,
        reason=cleaned_reason[:2000], before=before, after=after,
    )
    log_action(actor=actor, action="ATTENDANCE_CORRECTED", instance=record,
               metadata={"reference": record.reference, "correction_reference": correction.reference,
                         "reason": cleaned_reason[:200], "before": before, "after": after})
    return correction
