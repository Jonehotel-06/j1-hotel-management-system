"""Least-privilege Rooms Inspection API; no guest or financial data is exposed."""
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated

from apps.accounts.capabilities import has_capability
from apps.audit.services import log_action
from apps.core.responses import success_response
from apps.rooms.models import Room, RoomInspectionReport
from apps.stays.models import Stay, StayRoom


def _current_assignments():
    return (StayRoom.objects.filter(
        released_at__isnull=True,
        actual_check_in_at__isnull=False,
        actual_check_out_at__isnull=True,
        stay__status=Stay.Status.IN_HOUSE,
    ).select_related("room", "stay").order_by("room__room_number", "assigned_at", "pk"))


def _occupancy_projection():
    rooms = {}
    for assignment in _current_assignments():
        room = assignment.room
        entry = rooms.setdefault(room.pk, {
            "room_id": room.pk,
            "room_number": room.room_number,
            "room_status": room.status,
            "occupied_since": assignment.actual_check_in_at,
            "occupancy_assignment_count": 0,
        })
        entry["occupancy_assignment_count"] += 1
    for item in rooms.values():
        item["status_discrepancy"] = item["room_status"] != Room.Status.OCCUPIED or item["occupancy_assignment_count"] != 1
    return sorted(rooms.values(), key=lambda row: row["room_number"])


def _report_data(report):
    return {
        "id": report.pk,
        "room_id": report.room_id,
        "room_number": report.room.room_number,
        "inspected_at": report.inspected_at,
        "reporter_id": report.reporter_id,
        "reporter_name": report.reporter.full_name,
        "inspection_status": report.inspection_status,
        "observations": report.observations,
        "suspected_occupancy_discrepancy": report.suspected_occupancy_discrepancy,
        "follow_up_status": report.follow_up_status,
    }


class InspectionOccupiedRoomsView(APIView):
    permission_classes = [IsAuthenticated]
    """Inspection role sees room numbers and minimal live occupancy metadata only."""
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not has_capability(request.user, "rooms_inspection.view"):
            raise PermissionDenied("Rooms Inspection access is required.")

    def get(self, request):
        rooms = _occupancy_projection()
        return success_response({"rooms": rooms, "occupied_room_count": len(rooms)})


class InspectionReportMineView(APIView):
    permission_classes = [IsAuthenticated]
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not has_capability(request.user, "rooms_inspection.report"):
            raise PermissionDenied("Rooms Inspection report access is required.")

    def get(self, request):
        rows = RoomInspectionReport.objects.filter(reporter=request.user).select_related("room", "reporter")[:200]
        return success_response([_report_data(row) for row in rows])

    def post(self, request):
        try:
            room_id = int(request.data.get("room_id"))
        except (TypeError, ValueError):
            raise ValidationError({"room_id": "Choose a room from the current occupancy list."})
        key = str(request.data.get("idempotency_key") or "").strip()
        if not 8 <= len(key) <= 80:
            raise ValidationError({"idempotency_key": "Provide a unique request key between 8 and 80 characters."})
        state = str(request.data.get("inspection_status") or "CLEAR").strip().upper()
        if state not in RoomInspectionReport.InspectionStatus.values:
            raise ValidationError({"inspection_status": "Use CLEAR, ISSUE or UNABLE."})
        notes = str(request.data.get("observations") or "").strip()
        if len(notes) > 2000:
            raise ValidationError({"observations": "Observations must be 2,000 characters or fewer."})
        suspected = request.data.get("suspected_occupancy_discrepancy", False)
        if not isinstance(suspected, bool):
            raise ValidationError({"suspected_occupancy_discrepancy": "Use true or false."})
        room = get_object_or_404(Room, pk=room_id, is_active=True)
        live_ids = {row["room_id"] for row in _occupancy_projection()}
        if room.pk not in live_ids:
            raise ValidationError({"room_id": "Reports can only be submitted for a currently occupied room."})
        existing = RoomInspectionReport.objects.filter(reporter=request.user, idempotency_key=key).select_related("room", "reporter").first()
        if existing:
            same = (existing.room_id == room.pk and existing.inspection_status == state
                    and existing.observations == notes
                    and existing.suspected_occupancy_discrepancy == suspected)
            if not same:
                raise ValidationError({"idempotency_key": "This request key was already used for a different report."})
            return success_response(_report_data(existing), message="Existing report returned (idempotent retry).")
        try:
            with transaction.atomic():
                report = RoomInspectionReport.objects.create(
                    room=room, reporter=request.user, inspection_status=state, observations=notes,
                    suspected_occupancy_discrepancy=suspected, idempotency_key=key,
                )
        except IntegrityError:
            report = RoomInspectionReport.objects.filter(reporter=request.user, idempotency_key=key).select_related("room", "reporter").first()
            if report is None:
                raise
            same = (report.room_id == room.pk and report.inspection_status == state
                    and report.observations == notes
                    and report.suspected_occupancy_discrepancy == suspected)
            if not same:
                raise ValidationError({"idempotency_key": "This request key was already used for a different report."})
            return success_response(_report_data(report), message="Existing report returned (idempotent retry).")
        log_action(actor=request.user, action="ROOM_INSPECTION_REPORT_SUBMITTED", instance=report,
                   request=request, metadata={"room_id": room.pk, "suspected_discrepancy": suspected})
        report = RoomInspectionReport.objects.select_related("room", "reporter").get(pk=report.pk)
        return success_response(_report_data(report), message="Inspection report submitted.", status=status.HTTP_201_CREATED)


class InspectionReportReviewView(APIView):
    """Explicitly granted reviewer; only follow-up state may change."""
    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not has_capability(request.user, "rooms_inspection.review"):
            raise PermissionDenied("Rooms Inspection review access is required.")

    def get(self, request):
        queryset = RoomInspectionReport.objects.select_related("room", "reporter").all()
        state = (request.query_params.get("follow_up_status") or "").strip().upper()
        if state:
            if state not in RoomInspectionReport.FollowUpStatus.values:
                raise ValidationError({"follow_up_status": "Invalid follow-up status."})
            queryset = queryset.filter(follow_up_status=state)
        return success_response([_report_data(row) for row in queryset[:500]])

    def patch(self, request, pk):
        report = get_object_or_404(RoomInspectionReport.objects.select_related("room", "reporter"), pk=pk)
        state = str(request.data.get("follow_up_status") or "").strip().upper()
        if state not in RoomInspectionReport.FollowUpStatus.values:
            raise ValidationError({"follow_up_status": "Use OPEN, INVESTIGATING, RESOLVED or DISMISSED."})
        old = report.follow_up_status
        report.follow_up_status = state
        report.save(update_fields=["follow_up_status", "updated_at"])
        log_action(actor=request.user, action="ROOM_INSPECTION_FOLLOWUP_UPDATED", instance=report,
                   request=request, changes={"follow_up_status": {"old": old, "new": state}})
        return success_response(_report_data(report), message="Inspection follow-up updated.")
