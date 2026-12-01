"""Monthly scheduling API: patterns, monthly plans, calendar, publish, export."""
from __future__ import annotations

import calendar
from datetime import date

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.views import APIView

from apps.accounts.capabilities import has_capability
from apps.accounts.models import User
from apps.audit.services import log_action
from apps.core.pagination import StandardPagination
from apps.core.permissions import HasCapability
from apps.core.responses import success_response

from .models import MonthlySchedule, MonthlyScheduleEntry, PublicHoliday, ShiftPattern
from .serializers import (
    MonthlyScheduleEntrySerializer, MonthlyScheduleEntryUpdateSerializer,
    MonthlyScheduleGenerateSerializer, MonthlyScheduleSerializer,
    PublicHolidaySerializer, ShiftPatternSerializer,
)
from .services import monthly_schedule_service as svc


def _page(view, request, queryset, serializer):
    paginator = StandardPagination()
    page = paginator.paginate_queryset(queryset, request, view=view)
    return paginator.get_paginated_response(serializer(page, many=True, context={"request": request}).data)


def _schedule_or_404(reference):
    schedule = MonthlySchedule.objects.filter(reference=reference).first()
    if schedule is None:
        raise NotFound("Monthly schedule not found.")
    return schedule


def _can_view_schedule(user, schedule) -> bool:
    if has_capability(user, "shift.manage"):
        return True
    # Staff see only published schedules (their own entries are filtered below).
    return schedule.status == MonthlySchedule.Status.PUBLISHED


@extend_schema(tags=["Admin · Staff operations"], summary="List or create shift patterns (N on / M off or custom)")
class ShiftPatternListCreateView(APIView):
    permission_classes = [HasCapability]
    required_capability = "shift.manage"

    def get(self, request):
        if request.query_params.get("seed_defaults") == "true" and not ShiftPattern.objects.exists():
            svc.ensure_default_shift_patterns_and_templates()
        queryset = ShiftPattern.objects.all().order_by("department", "name")
        if active := request.query_params.get("active"):
            queryset = queryset.filter(is_active=active.lower() in ("1", "true", "yes"))
        if request.query_params.get("whole_hotel") == "true":
            queryset = queryset.filter(department="")
        elif dept := request.query_params.get("department"):
            norm_dept = svc._norm_dept(dept)
            queryset = queryset.filter(Q(department__iexact=dept) | Q(department__iexact=norm_dept) | Q(department=""))
        return _page(self, request, queryset, ShiftPatternSerializer)

    def post(self, request):
        serializer = ShiftPatternSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        pattern = serializer.save()
        log_action(actor=request.user, action="SHIFT_PATTERN_CREATED", instance=pattern, request=request,
                   metadata={"code": pattern.code})
        return success_response(ShiftPatternSerializer(pattern).data, message="Shift pattern created.", status=status.HTTP_201_CREATED)


@extend_schema(tags=["Admin · Staff operations"], summary="Update a shift pattern")
class ShiftPatternDetailView(APIView):
    permission_classes = [HasCapability]
    required_capability = "shift.manage"

    def patch(self, request, pk):
        pattern = ShiftPattern.objects.filter(pk=pk).first()
        if pattern is None:
            raise NotFound("Shift pattern not found.")
        serializer = ShiftPatternSerializer(pattern, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        pattern = serializer.save()
        log_action(actor=request.user, action="SHIFT_PATTERN_UPDATED", instance=pattern, request=request,
                   metadata={"code": pattern.code})
        return success_response(ShiftPatternSerializer(pattern).data, message="Shift pattern updated.")


@extend_schema(tags=["Admin · Staff operations"], summary="List or create public holidays")
class PublicHolidayListCreateView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("shift.manage", "attendance.clock")
    require_any_capability = True

    def get(self, request):
        queryset = PublicHoliday.objects.all().order_by("date")
        if year := request.query_params.get("year"):
            queryset = queryset.filter(date__year=year)
        return _page(self, request, queryset, PublicHolidaySerializer)

    def post(self, request):
        if not has_capability(request.user, "shift.manage"):
            raise ValidationError("Only schedule managers can add public holidays.")
        serializer = PublicHolidaySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        holiday = serializer.save()
        log_action(actor=request.user, action="PUBLIC_HOLIDAY_CREATED", instance=holiday, request=request,
                   metadata={"date": holiday.date.isoformat(), "name": holiday.name})
        return success_response(PublicHolidaySerializer(holiday).data, message="Public holiday saved.", status=status.HTTP_201_CREATED)


@extend_schema(tags=["Admin · Staff operations"], summary="List or create monthly schedules")
class MonthlyScheduleListCreateView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("shift.manage", "attendance.clock")
    require_any_capability = True

    def get(self, request):
        queryset = MonthlySchedule.objects.all().order_by("-year", "-month")
        if not has_capability(request.user, "shift.manage"):
            queryset = queryset.filter(status=MonthlySchedule.Status.PUBLISHED)
        if year := request.query_params.get("year"):
            queryset = queryset.filter(year=year)
        if month := request.query_params.get("month"):
            queryset = queryset.filter(month=month)
        if dept := request.query_params.get("department"):
            norm_dept = svc._norm_dept(dept)
            queryset = queryset.filter(Q(department__iexact=dept) | Q(department__iexact=norm_dept))
        if st := request.query_params.get("status"):
            queryset = queryset.filter(status=st)
        return _page(self, request, queryset, MonthlyScheduleSerializer)

    def post(self, request):
        if not has_capability(request.user, "shift.manage"):
            raise ValidationError("Only schedule managers can create monthly schedules.")
        year = int(request.data.get("year") or 0)
        month = int(request.data.get("month") or 0)
        raw_dept = str(request.data.get("department") or "").strip()[:120]
        department = svc._norm_dept(raw_dept) if raw_dept else ""
        if not (2000 <= year <= 2100 and 1 <= month <= 12):
            raise ValidationError({"year": "Choose a valid year and month (1-12)."})
        existing = MonthlySchedule.objects.filter(
            year=year, month=month,
        ).filter(Q(department=department) | Q(department__iexact=raw_dept)).first()
        if existing is not None:
            return success_response(MonthlyScheduleSerializer(existing).data,
                                    message="Existing monthly schedule returned.", status=status.HTTP_200_OK)
        import secrets
        from django.utils import timezone as _tz
        schedule = MonthlySchedule.objects.create(
            reference=f"MSCH-{_tz.now():%Y%m%d}-{secrets.token_hex(6).upper()}",
            title=str(request.data.get("title") or "")[:160],
            year=year, month=month, department=department,
            created_by=request.user, notes=str(request.data.get("notes") or "")[:5000], explicit_staff=request.data.get("explicit_staff") is True,
        )
        log_action(actor=request.user, action="MONTHLY_SCHEDULE_CREATED", instance=schedule, request=request,
                   metadata={"reference": schedule.reference})
        return success_response(MonthlyScheduleSerializer(schedule).data, message="Monthly schedule created.", status=status.HTTP_201_CREATED)


@extend_schema(tags=["Admin · Staff operations"], summary="Monthly schedule detail + entries")
class MonthlyScheduleDetailView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("shift.manage", "attendance.clock")
    require_any_capability = True

    def get(self, request, reference):
        schedule = _schedule_or_404(reference)
        if not _can_view_schedule(request.user, schedule):
            raise NotFound("Monthly schedule not found.")
        data = MonthlyScheduleSerializer(schedule).data
        entries = MonthlyScheduleEntry.objects.select_related("staff", "template", "pattern", "shift_assignment").filter(schedule=schedule)
        if not has_capability(request.user, "shift.manage"):
            entries = entries.filter(staff=request.user)
        if day := request.query_params.get("date"):
            entries = entries.filter(date=day)
        if staff_id := request.query_params.get("staff_id"):
            entries = entries.filter(staff_id=staff_id)
        data["entries"] = MonthlyScheduleEntrySerializer(entries.order_by("date", "staff__last_name"), many=True).data
        return success_response(data)

    def patch(self, request, reference):
        if not has_capability(request.user, "shift.manage"):
            raise ValidationError("Only schedule managers can edit monthly schedules.")
        schedule = _schedule_or_404(reference)
        if schedule.status == MonthlySchedule.Status.ARCHIVED:
            raise ValidationError("An archived schedule cannot be edited.")
        for field in ("title", "notes"):
            if field in request.data:
                setattr(schedule, field, str(request.data[field] or "")[:160 if field == "title" else 5000])
        schedule.save(update_fields=["title", "notes", "updated_at"])
        return success_response(MonthlyScheduleSerializer(schedule).data, message="Monthly schedule updated.")


class MonthlyRosterRequest(serializers.Serializer):
    action = serializers.ChoiceField(choices=("add", "remove"))
    staff_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), allow_empty=False, max_length=1000)
    pattern_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    template_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)


@extend_schema(tags=["Admin · Staff operations"], summary="Manage staff assigned to a draft monthly schedule")
class MonthlyScheduleStaffView(APIView):
    permission_classes = [HasCapability]
    required_capability = "shift.manage"

    def get(self, request, reference):
        from .models import MonthlyScheduleStaff
        schedule = _schedule_or_404(reference)
        roster = {r.staff_id: r for r in MonthlyScheduleStaff.objects.filter(schedule=schedule)}
        # Existing generated schedules can be migrated to explicit selection on first edit.
        legacy = set(schedule.entries.values_list("staff_id", flat=True)) if not schedule.explicit_staff else set()
        eligible = {u.pk: u for u in svc._staff_for_schedule(schedule)}
        all_ids = set(eligible) | set(roster) | legacy
        users = User.objects.filter(pk__in=all_ids).select_related("staff_profile").order_by("last_name", "first_name", "pk")
        return success_response({"explicit_staff": schedule.explicit_staff, "staff": [{
            "id": u.pk, "name": u.full_name or u.email, "department": svc._department_of(u),
            "eligible": u.pk in eligible, "assigned": u.pk in roster or u.pk in legacy,
            "pattern_id": roster[u.pk].pattern_id if u.pk in roster else None,
            "template_id": roster[u.pk].template_id if u.pk in roster else None,
        } for u in users]})

    @transaction.atomic
    def post(self, request, reference):
        from .models import MonthlyScheduleStaff, ShiftTemplate
        serializer = MonthlyRosterRequest(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        schedule = MonthlySchedule.objects.select_for_update().filter(reference=reference).first()
        if schedule is None:
            raise NotFound("Monthly schedule not found.")
        if schedule.status != MonthlySchedule.Status.DRAFT:
            raise ValidationError("Staff can only be added or removed on a draft schedule.")
        ids = set(data["staff_ids"])
        if len(ids) != len(data["staff_ids"]):
            raise ValidationError({"staff_ids": "Duplicate staff IDs are not allowed."})
        # Converting a legacy generated schedule retains all of its existing staff.
        if not schedule.explicit_staff:
            legacy = set(schedule.entries.values_list("staff_id", flat=True))
            MonthlyScheduleStaff.objects.bulk_create([MonthlyScheduleStaff(schedule=schedule, staff_id=i) for i in legacy], ignore_conflicts=True)
            schedule.explicit_staff = True
            schedule.save(update_fields=["explicit_staff", "updated_at"])
        if data["action"] == "add":
            eligible = {u.pk for u in svc._staff_for_schedule(schedule)}
            if not ids.issubset(eligible):
                raise ValidationError({"staff_ids": "All staff must be active and within the schedule department."})
            pattern = ShiftPattern.objects.filter(pk=data.get("pattern_id"), is_active=True).first() if data.get("pattern_id") else None
            template = ShiftTemplate.objects.filter(pk=data.get("template_id"), is_active=True).first() if data.get("template_id") else None
            if data.get("pattern_id") and not pattern:
                raise ValidationError({"pattern_id": "Choose an active pattern."})
            if data.get("template_id") and not template:
                raise ValidationError({"template_id": "Choose an active shift template."})
            for staff_id in ids:
                obj, created = MonthlyScheduleStaff.objects.get_or_create(schedule=schedule, staff_id=staff_id)
                if "pattern_id" in data: obj.pattern = pattern
                if "template_id" in data: obj.template = template
                if not created: obj.save(update_fields=["pattern", "template", "updated_at"])
                elif pattern or template:
                    obj.save(update_fields=["pattern", "template", "updated_at"])
        else:
            if not ids.issubset(set(MonthlyScheduleStaff.objects.filter(schedule=schedule, staff_id__in=ids).values_list("staff_id", flat=True))):
                raise ValidationError({"staff_ids": "Only assigned staff can be removed."})
            schedule.entries.filter(staff_id__in=ids).delete()
            MonthlyScheduleStaff.objects.filter(schedule=schedule, staff_id__in=ids).delete()
        log_action(actor=request.user, action="MONTHLY_SCHEDULE_STAFF_CHANGED", instance=schedule,
                   metadata={"reference": schedule.reference, "action": data["action"], "staff_ids": sorted(ids),
                             "pattern_id": data.get("pattern_id"), "template_id": data.get("template_id")}, request=request)
        return success_response({"assigned_count": schedule.staff_roster.count()}, message="Monthly staff selection updated.")


@extend_schema(tags=["Admin · Staff operations"], summary="Auto-generate a monthly schedule from patterns")
class MonthlyScheduleGenerateView(APIView):
    permission_classes = [HasCapability]
    required_capability = "shift.manage"

    def post(self, request, reference):
        schedule = _schedule_or_404(reference)
        serializer = MonthlyScheduleGenerateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            summary = svc.generate_monthly_schedule(
                schedule=schedule, actor=request.user,
                staff_ids=serializer.validated_data.get("staff_ids"),
                overwrite_manual=bool(serializer.validated_data.get("overwrite_manual")),
                pattern_id=serializer.validated_data.get("pattern_id"),
                template_id=serializer.validated_data.get("template_id"),
            )
        except DjangoValidationError as exc:
            raise ValidationError(exc.message_dict if hasattr(exc, "error_dict") else {"detail": exc.messages})
        return success_response(summary, message="Monthly schedule generated. Review it before publishing.")


@extend_schema(tags=["Admin · Staff operations"], summary="Publish a monthly schedule (materialises shifts)")
class MonthlySchedulePublishView(APIView):
    permission_classes = [HasCapability]
    required_capability = "shift.manage"

    def post(self, request, reference):
        schedule = _schedule_or_404(reference)
        try:
            result = svc.publish_monthly_schedule(schedule=schedule, actor=request.user)
        except DjangoValidationError as exc:
            raise ValidationError(exc.message_dict if hasattr(exc, "error_dict") else {"detail": exc.messages})
        message = "Monthly schedule published."
        if result.get("conflicts"):
            message = f"Schedule not published: resolve {len(result['conflicts'])} conflict(s) and retry."
        return success_response(result, message=message)


@extend_schema(tags=["Admin · Staff operations"], summary="Edit one schedule day (manual override)")
class MonthlyScheduleEntryUpdateView(APIView):
    permission_classes = [HasCapability]
    required_capability = "shift.manage"

    def patch(self, request, pk):
        entry = MonthlyScheduleEntry.objects.select_related("schedule").filter(pk=pk).first()
        if entry is None:
            raise NotFound("Schedule entry not found.")
        serializer = MonthlyScheduleEntryUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            entry = svc.update_schedule_entry(
                entry=entry, actor=request.user,
                day_type=data.get("day_type"), template_id=data.get("template_id"),
                start_time=data.get("start_time"), end_time=data.get("end_time"),
                notes=data.get("notes"),
            )
        except DjangoValidationError as exc:
            raise ValidationError(exc.message_dict if hasattr(exc, "error_dict") else {"detail": exc.messages})
        return success_response(MonthlyScheduleEntrySerializer(entry).data, message="Schedule day updated.")


@extend_schema(tags=["Admin · Staff operations"], summary="Month calendar: who works / is off each day")
class MonthlyScheduleCalendarView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("shift.manage", "attendance.clock")
    require_any_capability = True

    def get(self, request, reference):
        schedule = _schedule_or_404(reference)
        if not _can_view_schedule(request.user, schedule):
            raise NotFound("Monthly schedule not found.")
        entries = MonthlyScheduleEntry.objects.select_related("staff", "template").filter(schedule=schedule)
        if not has_capability(request.user, "shift.manage"):
            entries = entries.filter(staff=request.user)
        by_date: dict[str, list] = {}
        for entry in entries.order_by("date", "staff__last_name"):
            by_date.setdefault(entry.date.isoformat(), []).append(MonthlyScheduleEntrySerializer(entry).data)
        last_day = calendar.monthrange(schedule.year, schedule.month)[1]
        days = []
        for day_num in range(1, last_day + 1):
            iso = date(schedule.year, schedule.month, day_num).isoformat()
            days.append({"date": iso, "entries": by_date.get(iso, [])})
        return success_response({
            "schedule": MonthlyScheduleSerializer(schedule).data,
            "days": days,
        })


@extend_schema(tags=["Admin · Staff operations"], summary="Export a monthly schedule as Excel or CSV")
class MonthlyScheduleExportView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("shift.manage", "attendance.clock")
    require_any_capability = True

    def get(self, request, reference):
        schedule = _schedule_or_404(reference)
        if not _can_view_schedule(request.user, schedule):
            raise NotFound("Monthly schedule not found.")
        # NOTE: DRF reserves ``?format=`` for renderer negotiation (this project
        # ships a JSON renderer only), so a ?format=csv URL 404s inside DRF
        # before this view ever runs. Exports therefore use ``?export=``, the
        # same convention the accounting/reporting exports already follow.
        fmt = str(request.query_params.get("export") or request.query_params.get("format") or "csv").lower()
        entries = MonthlyScheduleEntry.objects.select_related("staff", "template").filter(schedule=schedule).order_by("date", "staff__last_name")
        if not has_capability(request.user, "shift.manage"):
            entries = entries.filter(staff=request.user)
        rows = [{
            "date": e.date.isoformat(), "staff": e.staff.full_name, "email": e.staff.email,
            "department": e.department, "day_type": e.day_type,
            "shift": e.template.code if e.template else "",
            "start": e.start_time.isoformat() if e.start_time else "",
            "end": e.end_time.isoformat() if e.end_time else "",
            "manual_override": "Yes" if e.is_manual_override else "No",
        } for e in entries]
        log_action(actor=request.user, action="MONTHLY_SCHEDULE_EXPORTED", instance=schedule, request=request,
                   metadata={"reference": schedule.reference, "format": fmt, "rows": len(rows)})
        if fmt == "xlsx":
            from io import BytesIO
            from openpyxl import Workbook
            wb = Workbook()
            ws = wb.active
            ws.title = "Schedule"
            headers = ["Date", "Staff", "Email", "Department", "Day type", "Shift", "Start", "End", "Manual override"]
            ws.append(headers)
            for row in rows:
                ws.append([row["date"], row["staff"], row["email"], row["department"], row["day_type"],
                           row["shift"], row["start"], row["end"], row["manual_override"]])
            buf = BytesIO()
            wb.save(buf)
            from django.http import HttpResponse
            resp = HttpResponse(buf.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            resp["Content-Disposition"] = f'attachment; filename="{schedule.reference}.xlsx"'
            return resp
        import csv
        from io import StringIO
        from django.http import HttpResponse
        out = StringIO()
        writer = csv.DictWriter(out, fieldnames=["date", "staff", "email", "department", "day_type", "shift", "start", "end", "manual_override"])
        writer.writeheader()
        writer.writerows(rows)
        resp = HttpResponse(out.getvalue(), content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="{schedule.reference}.csv"'
        return resp


@extend_schema(tags=["Admin · Staff operations"], summary="My published schedule (staff self-view)")
class MyScheduleView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("attendance.clock", "shift.manage", "staff.view")
    require_any_capability = True

    def get(self, request):
        year = request.query_params.get("year")
        month = request.query_params.get("month")
        staff_id = request.query_params.get("staff_id")
        can_manage = has_capability(request.user, "shift.manage") or has_capability(request.user, "staff.view") or request.user.role == User.Role.ADMIN
        target_staff_id = int(staff_id) if (staff_id and can_manage and str(staff_id).isdigit()) else request.user.pk
        entries = MonthlyScheduleEntry.objects.select_related("schedule", "template").filter(
            staff_id=target_staff_id,
        )
        if not can_manage or not staff_id:
            entries = entries.filter(schedule__status=MonthlySchedule.Status.PUBLISHED)
        else:
            entries = entries.exclude(schedule__status=MonthlySchedule.Status.ARCHIVED)
        if year:
            entries = entries.filter(schedule__year=year)
        if month:
            entries = entries.filter(schedule__month=month)
        return _page(self, request, entries.order_by("date"), MonthlyScheduleEntrySerializer)
