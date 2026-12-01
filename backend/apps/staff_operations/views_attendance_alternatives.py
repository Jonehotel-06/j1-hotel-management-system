"""Alternative-attendance API: settings, manual records, corrections, dashboard."""
from __future__ import annotations

from datetime import date

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.views import APIView

from apps.accounts.capabilities import has_capability
from apps.accounts.models import User
from apps.audit.services import log_action
from apps.core.pagination import StandardPagination
from apps.core.permissions import HasCapability
from apps.core.responses import success_response

from .models import AttendanceCorrection, AttendanceRecord, AttendanceSettings
from .serializers import (
    AttendanceCorrectionCreateSerializer, AttendanceCorrectionSerializer,
    AttendanceRecordDetailSerializer, AttendanceSettingsSerializer, ManualAttendanceSerializer,
)
from .services import attendance_alternatives_service as alt
from .services.monthly_schedule_service import attendance_status_for_day


def _page(view, request, queryset, serializer):
    paginator = StandardPagination()
    page = paginator.paginate_queryset(queryset, request, view=view)
    return paginator.get_paginated_response(serializer(page, many=True, context={"request": request}).data)


@extend_schema(tags=["Admin · Staff operations"], summary="Read or update centralised attendance settings (admin only)")
class AttendanceSettingsView(APIView):
    permission_classes = [HasCapability]
    required_capability = "attendance.clock"

    def get(self, request):
        settings_obj = AttendanceSettings.get_settings()
        return success_response(AttendanceSettingsSerializer(settings_obj).data)

    def patch(self, request):
        if request.user.role != User.Role.ADMIN:
            raise PermissionDenied("Only an administrator can change attendance settings.")
        settings_obj = AttendanceSettings.get_settings()
        serializer = AttendanceSettingsSerializer(settings_obj, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        settings_obj = serializer.save(updated_by=request.user)
        log_action(actor=request.user, action="ATTENDANCE_SETTINGS_UPDATED", instance=settings_obj, request=request,
                   metadata={"settings": {k: str(v) for k, v in serializer.validated_data.items()}})
        return success_response(AttendanceSettingsSerializer(settings_obj).data, message="Attendance settings saved.")


@extend_schema(tags=["Admin · Staff operations"], summary="Manager/supervisor records attendance on behalf of staff")
class ManualAttendanceView(APIView):
    permission_classes = [HasCapability]
    required_capability = "attendance.manage"

    def post(self, request):
        serializer = ManualAttendanceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        staff = User.objects.filter(pk=data["staff_id"]).first()
        if staff is None:
            raise NotFound("Staff member not found.")
        try:
            record, created = alt.record_manual_attendance(
                staff=staff, actor=request.user, action=data["action"],
                occurred_at=data["occurred_at"], reason=data["reason"],
                idempotency_key=data.get("idempotency_key", ""),
            )
        except DjangoValidationError as exc:
            raise ValidationError(exc.message_dict if hasattr(exc, "error_dict") else {"detail": exc.messages})
        record = AttendanceRecord.objects.select_related("staff", "shift").filter(pk=record.pk).first()
        return success_response(
            AttendanceRecordDetailSerializer(record).data,
            message="Manual attendance recorded." if created else "Existing manual attendance returned.",
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema(tags=["Admin · Staff operations"], summary="List corrections for an attendance record")
class AttendanceCorrectionListView(APIView):
    permission_classes = [HasCapability]
    required_capability = "attendance.manage"

    def get(self, request, reference):
        record = AttendanceRecord.objects.filter(reference=reference).first()
        if record is None:
            raise NotFound("Attendance record not found.")
        queryset = AttendanceCorrection.objects.filter(record=record).order_by("-created_at")
        return _page(self, request, queryset, AttendanceCorrectionSerializer)


@extend_schema(tags=["Admin · Staff operations"], summary="Correct an attendance record (audited, original preserved)")
class AttendanceCorrectionCreateView(APIView):
    permission_classes = [HasCapability]
    required_capability = "attendance.manage"

    def post(self, request, reference):
        record = AttendanceRecord.objects.filter(reference=reference).first()
        if record is None:
            raise NotFound("Attendance record not found.")
        serializer = AttendanceCorrectionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            correction = alt.correct_attendance(
                record=record, actor=request.user, reason=data["reason"],
                clock_in_at=data.get("clock_in_at"), clock_out_at=data.get("clock_out_at"),
                business_date=data.get("business_date"),
            )
        except DjangoValidationError as exc:
            raise ValidationError(exc.message_dict if hasattr(exc, "error_dict") else {"detail": exc.messages})
        return success_response(AttendanceCorrectionSerializer(correction).data,
                                message="Attendance correction applied and recorded.", status=status.HTTP_201_CREATED)


@extend_schema(tags=["Admin · Staff operations"], summary="Schedule-linked attendance dashboard (present/late/absent/off/leave)")
class AttendanceDashboardView(APIView):
    permission_classes = [HasCapability]
    required_capability = "attendance.manage"

    def get(self, request):
        settings_obj = AttendanceSettings.get_settings()
        grace = int(settings_obj.grace_period_minutes or 0)
        day_param = request.query_params.get("date") or request.query_params.get("business_date")
        try:
            day = date.fromisoformat(day_param) if day_param else None
        except ValueError:
            raise ValidationError({"date": "Use YYYY-MM-DD."})
        month_param = request.query_params.get("month")  # YYYY-MM
        department = str(request.query_params.get("department") or "").strip()
        staff_id = request.query_params.get("staff_id")
        status_filter = str(request.query_params.get("attendance_status") or "").strip().upper()
        method_filter = str(request.query_params.get("verification_method") or "").strip().upper()

        # Staff scope
        staff_qs = User.objects.filter(is_active=True).exclude(role=User.Role.GUEST).exclude(role=User.Role.ADMIN)
        if staff_id:
            staff_qs = staff_qs.filter(pk=staff_id)
        staff_list = list(staff_qs.order_by("last_name", "first_name", "pk"))
        if department:
            from apps.accounts.departments import _normalize_department_code, department_for_user
            norm_dept = _normalize_department_code(department) or department.upper()
            staff_list = [u for u in staff_list if (_normalize_department_code(department_for_user(u)) or department_for_user(u).upper()) == norm_dept]

        # Days to report
        if day is not None:
            days = [day]
        elif month_param:
            try:
                year, month = (int(x) for x in month_param.split("-"))
                import calendar as _cal
                days = [date(year, month, d) for d in range(1, _cal.monthrange(year, month)[1] + 1)]
            except (ValueError, TypeError):
                raise ValidationError({"month": "Use YYYY-MM."})
        else:
            from apps.core.utils import hotel_today
            days = [hotel_today()]

        # Pre-fetch records/shifts for the window to avoid N+1 on large months.
        start, end = min(days), max(days)
        records_by_key: dict[tuple[int, date], AttendanceRecord] = {}
        for rec in AttendanceRecord.objects.filter(
            staff__in=[u.pk for u in staff_list], business_date__gte=start, business_date__lte=end,
        ).select_related("staff", "shift"):
            records_by_key.setdefault((rec.staff_id, rec.business_date), rec)
        if method_filter:
            records_by_key = {k: v for k, v in records_by_key.items() if (v.verification_method or "").upper() == method_filter}

        rows = []
        for staff in staff_list:
            for one_day in days:
                info = attendance_status_for_day(staff=staff, day=one_day, grace_minutes=grace)
                if status_filter and info["status"] != status_filter:
                    continue
                record = records_by_key.get((staff.pk, one_day))
                rows.append({
                    "staff_id": staff.pk,
                    "staff_name": staff.full_name,
                    "staff_email": staff.email,
                    "department": str(staff.department or ""),
                    "date": one_day.isoformat(),
                    "attendance_status": info["status"],
                    "attendance_label": info["label"],
                    "scheduled_start_at": info.get("scheduled_start_at"),
                    "late_minutes": info.get("late_minutes"),
                    "record_reference": info.get("record_reference") or (record.reference if record else None),
                    "clock_in_at": record.clock_in_at.isoformat() if record and record.clock_in_at else None,
                    "clock_out_at": record.clock_out_at.isoformat() if record and record.clock_out_at else None,
                    "worked_minutes": record.worked_minutes if record else None,
                    "verification_method": record.verification_method if record else "",
                    "is_manual": bool(record.is_manual) if record else False,
                })
        # Light pagination by slicing (dashboard is a report, not a huge list API).
        try:
            page_size = min(max(int(request.query_params.get("page_size") or 200), 1), 1000)
            page = max(int(request.query_params.get("page") or 1), 1)
        except ValueError:
            page_size, page = 200, 1
        total = len(rows)
        sliced = rows[(page - 1) * page_size: page * page_size]
        from apps.core.responses import success_response as _sr
        return _sr({"results": sliced, "count": total, "page": page, "page_size": page_size,
                    "grace_period_minutes": grace})
