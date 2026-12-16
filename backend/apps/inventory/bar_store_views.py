"""Bar Store daily stock account (bin card) API.

Every endpoint is capability-protected server-side (``bar_store.view`` /
``bar_store.operate`` / ``bar_store.adjust.approve``) and every quantity-
affecting action is executed by ``bar_store_service`` inside one database
transaction against the authoritative stock ledger.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from django.db.models import Q
from django.utils.dateparse import parse_date
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.views import APIView

from apps.core.pagination import StandardPagination
from apps.core.permissions import HasCapability
from apps.core.responses import success_response

from .models import (
    BarStoreDamage, BarStoreReconciliation, BarStoreComplementary, BarStoreSession,
    StockItem,
)
from .serializers import (
    BarStoreCloseSessionSerializer, BarStoreComplementaryCreateSerializer,
    BarStoreCorrectionSerializer, BarStoreDamageCreateSerializer,
    BarStoreOpenSessionSerializer,
)
from .services import bar_store_service
from .services.bar_store_service import (
    BAR_OPERATE_CAPABILITY, BAR_VIEW_CAPABILITY, _display_name,
)
from .services.inventory_service import unit_label

ZERO_QTY = Decimal("0.0000")


def _jsonable(value):
    """Money and quantity values travel as STRINGS (API contract); recurse."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


# ---------------------------------------------------------------------------
# Who may press the write buttons. Read stays on ``bar_store.view``; unsafe
# methods need the operator capability at the ENDPOINT (the service checks
# again at the transaction boundary, so no caller can bypass either layer).
# ---------------------------------------------------------------------------

class BarStoreOperateMixin:
    SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method in self.SAFE_METHODS:
            return
        from apps.accounts.capabilities import has_capability
        from rest_framework.exceptions import PermissionDenied

        if not has_capability(request.user, BAR_OPERATE_CAPABILITY):
            raise PermissionDenied(bar_store_service.OPERATE_REFUSAL)


def _session_or_404(reference):
    session = (
        BarStoreSession.objects.select_related("location", "opened_by", "closed_by")
        .filter(reference=reference)
        .first()
    )
    if session is None:
        raise NotFound("Bar Store stock account not found.")
    return session


def _approved_user_or_none(raw_id):
    if raw_id in (None, "", 0):
        return None
    from apps.accounts.models import User

    user = User.objects.filter(pk=raw_id, is_active=True).first()
    if user is None:
        raise ValidationError({"approved_by_id": "That staff account was not found."})
    return user


def _item_or_404(item_id):
    item = StockItem.objects.filter(pk=item_id).first()
    if item is None:
        raise ValidationError({"item_id": "That stock item was not found."})
    return item


def _date_param(request, name):
    raw = str(request.query_params.get(name) or "").strip()
    if not raw:
        return None
    parsed = parse_date(raw)
    if parsed is None:
        raise ValidationError({name: "Use a valid date (YYYY-MM-DD)."})
    return parsed


def _session_brief(session):
    return {
        "reference": session.reference,
        "session_date": session.session_date,
        "status": session.status,
        "is_open": session.is_open,
        "location_id": session.location_id,
        "location_name": session.location.name,
        "location_code": session.location.code,
        "window_start": session.window_start,
        "opened_at": session.opened_at,
        "opened_by": _display_name(session.opened_by),
        "closed_at": session.closed_at,
        "closed_by": _display_name(session.closed_by),
        "notes": session.notes,
        "closing_notes": session.closing_notes,
        "closing_evidence": session.closing_evidence,
    }


def _row_payload(row):
    return {
        "item_id": row["item_id"],
        "item_name": row["item_name"],
        "item_sku": row["item_sku"],
        "category": row.get("category") or "",
        "base_unit": row["base_unit"],
        "unit_label": unit_label(row["base_unit"]),
        "opening": row["opening"],
        "opening_source": row["opening_source"],
        "opening_source_reference": row["opening_source_reference"],
        "new_stock": row["new_stock"],
        "total": row["total"],
        "quantity_sold": row["quantity_sold"],
        "unit_price": row["unit_price"],
        "sales_amount": row["sales_amount"],
        "complementary": row["complementary"],
        "damage": row["damage"],
        "adjustments_net": row["adjustments_net"],
        "closing": row["closing"],
        "physical_count": row.get("physical_count"),
        "discrepancy": row.get("discrepancy"),
        "returns_net": row.get("returns_net") or ZERO_QTY,
    }


@extend_schema(tags=["Admin · Bar Store"], summary="Bar Store stock-account status")
class BarStoreStatusView(APIView):
    permission_classes = [HasCapability]
    required_capability = BAR_VIEW_CAPABILITY

    def get(self, request):
        location = bar_store_service.bar_store_location()
        active = (
            BarStoreSession.objects.filter(location=location, status=BarStoreSession.Status.OPEN)
            .select_related("location", "opened_by", "closed_by")
            .order_by("-pk")
            .first()
        )
        latest = active or (
            BarStoreSession.objects.filter(location=location)
            .select_related("location", "opened_by", "closed_by")
            .order_by("-session_date", "-pk")
            .first()
        )
        from apps.accounts.capabilities import has_capability
        from apps.hotel.models import HotelSettings
        from .models import StockCategory

        commencement_date = HotelSettings.get_settings().opening_stock_commencement_date
        category_order = list(
            StockCategory.objects.filter(is_active=True)
            .order_by("sort_order", "name", "pk")
            .values("id", "name", "service_area", "sort_order")
        )

        return success_response(_jsonable({
            "location": {"id": location.pk, "code": location.code, "name": location.name},
            "has_open_session": active is not None,
            "active_session": _session_brief(active) if active else None,
            "latest_session": _session_brief(latest) if latest else None,
            "opening_stock_commencement_date": commencement_date,
            "category_order": category_order,
            "permissions": {
                "can_view": has_capability(request.user, bar_store_service.BAR_VIEW_CAPABILITY),
                "can_operate": has_capability(request.user, BAR_OPERATE_CAPABILITY),
                "can_approve": bar_store_service.assert_can_approve_bar_store(request.user),
            },
        }))


@extend_schema(tags=["Admin · Bar Store"], summary="List stock sessions or open a new one")
class BarStoreSessionListCreateView(BarStoreOperateMixin, APIView):
    permission_classes = [HasCapability]
    required_capability = BAR_VIEW_CAPABILITY

    def get(self, request):
        bar_store_service.assert_can_view_bar_store(request.user)
        queryset = BarStoreSession.objects.select_related("location", "opened_by", "closed_by")
        location = bar_store_service.bar_store_location()
        queryset = queryset.filter(location=location)
        date_value = _date_param(request, "date")
        if date_value is not None:
            queryset = queryset.filter(session_date=date_value)
        date_from = _date_param(request, "date_from")
        if date_from is not None:
            queryset = queryset.filter(session_date__gte=date_from)
        date_to = _date_param(request, "date_to")
        if date_to is not None:
            queryset = queryset.filter(session_date__lte=date_to)
        raw_status = str(request.query_params.get("status") or "").strip().upper()
        if raw_status in BarStoreSession.Status.values:
            queryset = queryset.filter(status=raw_status)
        if search := str(request.query_params.get("search") or "").strip():
            queryset = queryset.filter(
                Q(reference__icontains=search)
                | Q(notes__icontains=search)
                | Q(opened_by__email__icontains=search)
                | Q(closed_by__email__icontains=search)
            )
        queryset = queryset.order_by("-session_date", "-pk")
        paginator = StandardPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(_jsonable([_session_brief(row) for row in page]))

    def post(self, request):
        serializer = BarStoreOpenSessionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        session_date = data.get("session_date")
        session, _created = bar_store_service.open_session(
            actor=request.user, session_date=session_date,
            notes=data.get("notes", ""), request=request,
        )
        return success_response(_jsonable(_session_brief(session)), message="Bar Store stock account opened.", status=status.HTTP_201_CREATED)


@extend_schema(tags=["Admin · Bar Store"], summary="Bin-card detail of one stock session")
class BarStoreSessionDetailView(APIView):
    permission_classes = [HasCapability]
    required_capability = BAR_VIEW_CAPABILITY

    def get(self, request, reference):
        session = _session_or_404(reference)
        payload = bar_store_service.session_payload(
            session=session, search=str(request.query_params.get("search") or ""),
        )
        return success_response(_jsonable({
            "session": _session_brief(session),
            "rows": [_row_payload(row) for row in payload["rows"]],
            "summary": payload["summary"],
        }))


@extend_schema(tags=["Admin · Bar Store"], summary="Close the Bar Store stock account")
class BarStoreSessionCloseView(BarStoreOperateMixin, APIView):
    permission_classes = [HasCapability]
    required_capability = BAR_VIEW_CAPABILITY

    def post(self, request, reference):
        session = _session_or_404(reference)
        serializer = BarStoreCloseSessionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        session = bar_store_service.close_session(
            session=session, actor=request.user,
            physical_counts=data.get("physical_counts") or [],
            closing_notes=data.get("closing_notes", ""),
            approved_by=_approved_user_or_none(data.get("approved_by_id")),
            request=request,
        )
        payload = bar_store_service.session_payload(session=session)
        return success_response(_jsonable({
            "session": _session_brief(session),
            "rows": [_row_payload(row) for row in payload["rows"]],
            "summary": payload["summary"],
        }), message="Bar Store stock account closed.")


@extend_schema(tags=["Admin · Bar Store"], summary="Record or list complimentary items")
class BarStoreComplementaryListCreateView(BarStoreOperateMixin, APIView):
    permission_classes = [HasCapability]
    required_capability = BAR_VIEW_CAPABILITY

    def get(self, request, reference):
        session = _session_or_404(reference)
        records = BarStoreComplementary.objects.filter(session=session).select_related(
            "item", "actor", "approved_by",
        ).order_by("-occurred_at", "-pk")
        return success_response(_jsonable([
            {
                "reference": record.reference,
                "item_id": record.item_id,
                "item_name": record.item_name,
                "item_sku": record.item_sku,
                "base_unit": record.base_unit,
                "unit_label": unit_label(record.base_unit),
                "quantity": record.quantity,
                "occurred_at": record.occurred_at,
                "recipient": record.recipient,
                "reason": record.reason,
                "approved_by": record.approver_name,
                "recorded_by": _display_name(record.actor),
                "notes": record.notes,
                "movement_reference": record.movement_id,
            }
            for record in records
        ]))

    def post(self, request, reference):
        session = _session_or_404(reference)
        serializer = BarStoreComplementaryCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        record, _created = bar_store_service.record_complementary(
            session=session, item=_item_or_404(data["item_id"]),
            quantity=data["quantity"], recipient=data["recipient"],
            reason=data["reason"], actor=request.user,
            approved_by=_approved_user_or_none(data.get("approved_by_id")),
            notes=data.get("notes", ""),
            idempotency_key=data.get("idempotency_key", ""),
            request=request,
        )
        return success_response(_jsonable({
            "reference": record.reference, "item_name": record.item_name,
            "quantity": record.quantity, "recipient": record.recipient,
            "occurred_at": record.occurred_at,
        }), message="Complimentary stock recorded.", status=status.HTTP_201_CREATED)


@extend_schema(tags=["Admin · Bar Store"], summary="Record or list damages")
class BarStoreDamageListCreateView(BarStoreOperateMixin, APIView):
    permission_classes = [HasCapability]
    required_capability = BAR_VIEW_CAPABILITY

    def get(self, request, reference):
        session = _session_or_404(reference)
        records = BarStoreDamage.objects.filter(session=session).select_related(
            "item", "actor", "approved_by",
        ).order_by("-occurred_at", "-pk")
        return success_response(_jsonable([
            {
                "reference": record.reference,
                "item_id": record.item_id,
                "item_name": record.item_name,
                "item_sku": record.item_sku,
                "base_unit": record.base_unit,
                "unit_label": unit_label(record.base_unit),
                "quantity": record.quantity,
                "category": record.category,
                "occurred_at": record.occurred_at,
                "reason": record.reason,
                "responsible_staff": record.responsible_staff,
                "approved_by": record.approver_name,
                "recorded_by": _display_name(record.actor),
                "notes": record.notes,
                "movement_reference": record.movement_id,
            }
            for record in records
        ]))

    def post(self, request, reference):
        session = _session_or_404(reference)
        serializer = BarStoreDamageCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        record, _created = bar_store_service.record_damage(
            session=session, item=_item_or_404(data["item_id"]),
            quantity=data["quantity"], reason=data["reason"],
            category=data.get("category") or "BROKEN",
            responsible_staff=data.get("responsible_staff", ""),
            actor=request.user,
            approved_by=_approved_user_or_none(data.get("approved_by_id")),
            notes=data.get("notes", ""),
            idempotency_key=data.get("idempotency_key", ""),
            request=request,
        )
        return success_response(_jsonable({
            "reference": record.reference, "item_name": record.item_name,
            "quantity": record.quantity, "category": record.category,
            "occurred_at": record.occurred_at,
        }), message="Damage recorded.", status=status.HTTP_201_CREATED)


@extend_schema(tags=["Admin · Bar Store"], summary="Authorised stock correction (Edit column)")
class BarStoreCorrectionView(BarStoreOperateMixin, APIView):
    permission_classes = [HasCapability]
    required_capability = BAR_VIEW_CAPABILITY

    def post(self, request, reference):
        session = _session_or_404(reference)
        serializer = BarStoreCorrectionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        adjustment, _created = bar_store_service.record_correction(
            session=session, item=_item_or_404(data["item_id"]),
            new_quantity=data["new_quantity"], reason=data["reason"],
            actor=request.user,
            approved_by=_approved_user_or_none(data.get("approved_by_id")),
            notes=data.get("notes", ""),
            idempotency_key=data.get("idempotency_key", ""),
            request=request,
        )
        return success_response(_jsonable({
            "item_id": adjustment.item_id,
            "previous_quantity": adjustment.previous_quantity,
            "new_quantity": adjustment.new_quantity,
            "quantity_delta": adjustment.quantity_delta,
            "reason": adjustment.reason,
            "recorded_at": adjustment.created_at,
        }), message="Stock correction recorded.", status=status.HTTP_201_CREATED)


@extend_schema(tags=["Admin · Bar Store"], summary="Full stock history of one item")
class BarStoreItemHistoryView(APIView):
    permission_classes = [HasCapability]
    required_capability = BAR_VIEW_CAPABILITY

    def get(self, request, item_id):
        item = _item_or_404(item_id)
        location = bar_store_service.bar_store_location()
        session = None
        if reference := str(request.query_params.get("session") or "").strip():
            session = _session_or_404(reference)
        history = bar_store_service.item_history(
            item=item, location=location, session=session,
            date_from=_date_param(request, "date_from"),
            date_to=_date_param(request, "date_to"),
        )
        return success_response(_jsonable({
            "item": {
                "id": item.pk, "name": item.name, "sku": item.sku,
                "base_unit": item.base_unit, "unit_label": unit_label(item.base_unit),
            },
            "session_lines": [
                {**line, "session_date": line["session_date"].isoformat() if line["session_date"] else None}
                for line in history["session_lines"]
            ],
            "movements": [
                {
                    "reference": m["reference"], "type": m["type"],
                    "quantity_delta": m["quantity_delta"],
                    "occurred_at": m["occurred_at"], "actor": m["actor"],
                    "source_reference": m["source_reference"], "notes": m["notes"],
                    "bar_workflow": m["bar_workflow"], "pos_order": m["pos_order"],
                    "recipient": m["recipient"],
                }
                for m in history["movements"]
            ],
            "complementary": history["complementary"],
            "damages": history["damages"],
            "reconciliations": history["reconciliations"],
        }))


@extend_schema(tags=["Admin · Bar Store"], summary="Staff who may authorise Bar Store records")
class BarStoreApproverListView(APIView):
    """Names + ids of active staff holding ``bar_store.adjust.approve``.

    Needed by the complimentary/damage/correction forms so the recording staff
    member can name the authorising manager. Only the id, display name and
    role are exposed, and only to Bar Store operators.
    """

    permission_classes = [HasCapability]
    required_capability = BAR_VIEW_CAPABILITY

    def get(self, request):
        from apps.accounts.capabilities import capability_codes_for_user
        from apps.accounts.models import User

        bar_store_service.assert_can_operate_bar_store(request.user)
        approvers = []
        # NOTE: ``is_staff`` on this project means "Django admin access only"
        # and is False for ordinary staff accounts — membership here is the
        # role (every operational role, guests excluded).
        candidates = (
            User.objects.filter(is_active=True).exclude(role=User.Role.GUEST).order_by("email")[:400]
        )
        for user in candidates:
            codes = capability_codes_for_user(user)
            if bar_store_service.BAR_APPROVE_CAPABILITY in codes:
                approvers.append({
                    "id": user.pk,
                    "name": _display_name(user) or user.email,
                    "role": user.role,
                })
        self_actor_can_approve = bar_store_service.assert_can_approve_bar_store(request.user)
        return success_response(_jsonable({
            "approvers": approvers,
            "self_can_approve": self_actor_can_approve,
        }))
