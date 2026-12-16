"""Bounded capability-protected inventory and procurement operations API."""
import secrets
from io import BytesIO
from django.http import HttpResponse
from django.utils import timezone
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Case, Count, DecimalField, F, IntegerField, Min, Q, Sum, Value, When
from django.utils.dateparse import parse_date
from django.db.models.functions import Coalesce, Lower, Trim, Upper

from apps.core.utils import hotel_date_bounds
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.views import APIView

from apps.audit.services import log_action
from apps.core.approval_audit import ApprovalCategory, approval_decision_metadata
from apps.core.pagination import StandardPagination
from apps.core.permissions import HasCapability
from apps.core.responses import success_response

from .models import (
    GoodsReceipt, GoodsReceiptLine, PurchaseOrder, PurchaseOrderLine, StockBalance, StockBalanceAdjustment,
    StockCategory, StockConsumptionRequest, StockCount, StockItem, StockLocation, StockMovement, StockRecipe,
    StockIssueBatch, StockUnit, Supplier,
)
from .serializers import (
    GoodsReceiptCreateSerializer, GoodsReceiptSerializer, IssueStockSerializer,
    ManualIngredientIssueCreateSerializer, OpeningStockSerializer,
    ProcurementItemLookupSerializer, ProcurementLocationLookupSerializer,
    PurchaseOrderAccountingSerializer, PurchaseOrderCreateSerializer, PurchaseOrderDecisionSerializer,
    PurchaseOrderDetailSerializer, PurchaseOrderListSerializer,
    PurchaseOrderPaymentInputSerializer, PurchaseOrderUpdateSerializer, ReturnStockSerializer,
    StockBalanceAdjustmentSerializer, StockBalanceAdjustSerializer, StockBalanceSerializer,
    StockCategoryReorderSerializer, StockCategorySerializer,
    SupplierReferenceInputSerializer,
    StockConsumptionRequestSerializer, StockReplenishSerializer, ReorderContextSerializer,
    StockCountCreateSerializer, StockCountSerializer, StockCountSubmitSerializer, StockItemSerializer,
    StockIssuanceCreateSerializer, StockIssuanceReadSerializer, StockUnitSerializer,
    InventoryMenuItemDirectorySerializer,
    ProductProfitabilityRowSerializer, ProductProfitabilitySummarySerializer,
    StockIssueBatchSerializer, StockLocationSerializer, StockMovementSerializer,
    StockRecipeCreateSerializer, StockRecipeSerializer,
    SupplierSerializer, TransferStockSerializer,
)
from .services.stock_valuation_report import build_stock_valuation
from .services.valuation_service import (
    SORT_KEYS, product_profitability_projection, projection_filter_choices, projection_summary, sort_projection,
)
from .services.inventory_service import (
    adjust_stock_balance, approve_purchase_order, approve_stock_count, attach_purchase_order_receipt,
    cancel_purchase_order, canonical_unit, convert_stock_quantity, create_manual_ingredient_issue,
    create_purchase_order, create_stock_recipe, evaluate_item_stock_threshold_alerts,
    issue_stock, mark_purchase_order_ordered, process_pending_pos_consumption, process_pos_stock_consumption,
    receive_goods, record_opening_stock, record_purchase_order_payment, record_stock_return,
    reject_purchase_order, replenish_stock_item, resolve_entered_quantity, retire_stock_recipe,
    reverse_pos_stock_consumption, scoped_key, start_stock_count, submit_purchase_order, submit_stock_count,
    record_stock_issuance, transfer_stock, unit_label, update_purchase_order,
)

from .services.stock_history import annotate_stock_history
from .services.category_ordering import category_order_expression, category_rank_map, category_sort_key
from .services.stock_routing import (
    KITCHEN_ISSUE, LEGACY_KITCHEN, MANUAL_STOCK_OUT, kitchen_issue_query,
    legacy_kitchen_query, locations_with_role, manual_stock_out_query,
)


# ---------------------------------------------------------------------------
# Task 09 (targeted fixes 01) — WHO MAY RECORD STOCK
#
# The Store Keeper keeps the hotel's stock; Admin and the General Manager
# oversee it. No other department may create or adjust a stock record, so the
# cashier, the chef, the waiter, the receptionist, the accountant and everyone
# else are refused at the API — not merely hidden in the interface.
#
# Reading stock stays exactly as wide as it was: those endpoints still accept
# ``inventory.manage``, so every department keeps the visibility it needs to
# do its job (a chef seeing ingredients, a waiter seeing what is available).
# Only the MUTATIONS carry the extra ``inventory.record`` requirement below.
#
# Operational consumption is NOT affected: POS sales, kitchen tickets and
# approved stock issues post through their own existing services, which this
# change never touches. The restriction covers MANUAL stock recording only.
# ---------------------------------------------------------------------------
STOCK_RECORDING_CAPABILITY = "inventory.record"
STOCK_RECORDING_REFUSAL = (
    "Only the Store Keeper, the Administrator or the General Manager can record stock. "
    "Your role has stock visibility but no stock-recording authority."
)


class StockRecordingMixin:
    """Require ``inventory.record`` on top of the existing inventory gate.

    Applied to every endpoint that CREATES or ADJUSTS a stock record:

    * stock items and locations (create / edit)
    * opening stock, receipts, issues, returns, transfers, replenishments
    * stock-balance adjustments and stock-count creation/submission

    Read-only endpoints are untouched. ``HasCapability`` still runs first, so
    the refusal is a 403 for anyone outside the inventory workspace and a
    precise 403 for a permitted viewer without recording authority.
    """

    stock_recording_capability = STOCK_RECORDING_CAPABILITY

    #: Methods that only READ. A list/create view serves GET for everybody who
    #: holds the existing inventory capability, so the recording authority is
    #: checked on the unsafe methods only.
    SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method in self.SAFE_METHODS:
            return
        from apps.accounts.capabilities import has_capability
        from rest_framework.exceptions import PermissionDenied

        if not has_capability(request.user, self.stock_recording_capability):
            raise PermissionDenied(STOCK_RECORDING_REFUSAL)


def _positive_int_param(request, name):
    """Return a validated positive query parameter or None; never 500 on text."""
    raw = str(request.query_params.get(name) or "").strip()
    if not raw:
        return None
    if not raw.isdigit() or int(raw) < 1:
        raise ValidationError({name: "Use a positive numeric id."})
    return int(raw)


def _page(view, request, queryset, serializer):
    paginator = StandardPagination(); page = paginator.paginate_queryset(queryset, request, view=view)
    return paginator.get_paginated_response(serializer(page, many=True).data)


def _supplier_reference():
    return f"SUP-{secrets.token_hex(6).upper()}"


def _po_or_404(reference, *, detail=False):
    queryset = PurchaseOrder.objects.select_related(
        "supplier", "delivery_location", "requested_by", "approved_by", "paid_by",
    ).annotate(line_count=Count("lines"))
    if detail: queryset = queryset.prefetch_related("lines__item", "payments__evidence_uploaded_by")
    po = queryset.filter(reference=reference).first()
    if po is None: raise NotFound("Purchase order not found.")
    return po


def _po_supplier(supplier_id):
    """Resolve the order's supplier as a FIELD error the form can highlight."""
    supplier = Supplier.objects.filter(pk=supplier_id).first()
    if supplier is None:
        raise ValidationError({"supplier_id": "That supplier no longer exists. Search and choose the supplier again."})
    return supplier


def _po_location(location_id):
    location = StockLocation.objects.filter(pk=location_id).first()
    if location is None:
        raise ValidationError({"delivery_location_id": "That delivery location no longer exists. Choose another location."})
    return location


#: Purchase orders the Accounting hand-off may see: submitted onwards. A DRAFT
#: is the requester's unfinished work and is never shown outside Procurement.
ACCOUNTING_VISIBLE_STATUSES = tuple(
    value for value in PurchaseOrder.Status.values if value != PurchaseOrder.Status.DRAFT
)


@extend_schema(tags=["Admin · Inventory"], summary="List or create stock locations")
class StockLocationListCreateView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def get(self, request):
        queryset=StockLocation.objects.all().order_by("name")
        if request.query_params.get("active") == "true": queryset=queryset.filter(is_active=True)
        kitchen = request.query_params.get("kitchen")
        if kitchen in ("true", "false"):
            matches = locations_with_role(StockLocation.OperationalRole.KITCHEN)
            queryset = queryset.filter(matches) if kitchen == "true" else queryset.exclude(matches)
        if search:=request.query_params.get("search"):
            queryset=queryset.filter(Q(code__icontains=search)|Q(name__icontains=search))
        return _page(self, request, queryset, StockLocationSerializer)
    def post(self, request):
        serializer=StockLocationSerializer(data=request.data); serializer.is_valid(raise_exception=True); location=serializer.save()
        log_action(actor=request.user, action="STOCK_LOCATION_CREATED", instance=location, request=request)
        return success_response(StockLocationSerializer(location).data, message="Stock location created.", status=status.HTTP_201_CREATED)


class StockLocationDetailView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def patch(self, request, pk):
        location=StockLocation.objects.filter(pk=pk).first()
        if location is None: raise NotFound("Stock location not found.")
        serializer=StockLocationSerializer(location, data=request.data, partial=True); serializer.is_valid(raise_exception=True); location=serializer.save()
        return success_response(StockLocationSerializer(location).data, message="Stock location updated.")


@extend_schema(tags=["Admin · Inventory"], summary="List or create configured measurement units")
class StockUnitListCreateView(StockRecordingMixin, APIView):
    """Configurable unit catalogue; no browser-side hard-coded unit list."""

    permission_classes = [HasCapability]
    required_capability = "inventory.manage"

    def get(self, request):
        queryset = StockUnit.objects.all().order_by("code")
        if request.query_params.get("active") == "true":
            queryset = queryset.filter(is_active=True)
        if search := (request.query_params.get("search") or "").strip():
            queryset = queryset.filter(Q(code__icontains=search) | Q(label__icontains=search))
        return success_response(StockUnitSerializer(queryset[:200], many=True).data)

    def post(self, request):
        serializer = StockUnitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        unit = serializer.save()
        return success_response(
            StockUnitSerializer(unit).data,
            message="Measurement unit configured. Conversions still require an explicit factor.",
            status=status.HTTP_201_CREATED,
        )


@extend_schema(tags=["Admin · Inventory"], summary="Edit a configured measurement unit")
class StockUnitDetailView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]
    required_capability = "inventory.manage"

    def patch(self, request, pk):
        unit = StockUnit.objects.filter(pk=pk).first()
        if unit is None:
            raise NotFound("Measurement unit not found.")
        serializer = StockUnitSerializer(unit, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        unit = serializer.save()
        return success_response(StockUnitSerializer(unit).data, message="Measurement unit updated.")


@extend_schema(tags=["Admin · Inventory"], summary="List or record independent stock issuances")
class StockIssuanceView(StockRecordingMixin, APIView):
    """Kitchen issuance / manual stock-out through the one inventory ledger.

    The ``kitchen-issues/`` alias selects the same service with a different
    audit mode; neither route requires a POS dish, recipe or menu item.
    """

    permission_classes = [HasCapability]
    required_capability = "inventory.manage"

    mode = MANUAL_STOCK_OUT

    def get(self, request):
        workflow = (kitchen_issue_query() | legacy_kitchen_query()) if self.mode == KITCHEN_ISSUE else manual_stock_out_query()
        queryset = (
            StockMovement.objects.select_related("item", "location", "actor")
            .filter(workflow, type__in=[StockMovement.Type.ISSUE, StockMovement.Type.TRANSFER_OUT])
            .order_by("-occurred_at", "-pk")
        )
        if search := (request.query_params.get("search") or "").strip():
            queryset = queryset.filter(
                Q(reference__icontains=search) | Q(source_reference__icontains=search)
                | Q(item__name__icontains=search) | Q(item__sku__icontains=search)
                | Q(recipient__icontains=search) | Q(notes__icontains=search)
            )
        if reason := (request.query_params.get("reason") or "").strip().upper():
            queryset = queryset.filter(metadata__reason=reason)
        item_id = _positive_int_param(request, "item_id")
        if item_id:
            queryset = queryset.filter(item_id=item_id)
        location_id = _positive_int_param(request, "location_id")
        if location_id:
            queryset = queryset.filter(location_id=location_id)
        return _page(self, request, queryset, StockIssuanceReadSerializer)

    @transaction.atomic
    def post(self, request):
        serializer = StockIssuanceCreateSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        item = StockItem.objects.filter(pk=data["item_id"]).first()
        if item is None:
            raise ValidationError({"item_id": "Unknown stock item."})
        source_location = StockLocation.objects.filter(pk=data["source_location_id"]).first()
        if source_location is None:
            raise ValidationError({"source_location_id": "Unknown source store."})
        destination_location = None
        if data.get("destination_location_id"):
            destination_location = StockLocation.objects.filter(pk=data["destination_location_id"]).first()
            if destination_location is None:
                raise ValidationError({"destination_location_id": "Unknown receiving store."})
        movement, created = record_stock_issuance(
            item=item,
            source_location=source_location,
            destination_location=destination_location,
            quantity=data["quantity"],
            actor=request.user,
            unit=data.get("unit") or "",
            conversion_factor=data.get("conversion_factor"),
            destination=data.get("destination") or "",
            department=data.get("department") or "",
            recipient=data.get("recipient") or "",
            reason=data["reason"],
            remarks=data.get("remarks") or "",
            mode=self.mode,
            idempotency_key=data.get("idempotency_key") or "",
        )
        if created:
            log_action(actor=request.user, action=f"{self.mode}_RECORDED", instance=movement, request=request,
                       metadata={"reference": movement.source_reference, "item": item.sku,
                                 "source_location_id": source_location.pk,
                                 "destination_location_id": movement.metadata.get("destination_location_id"),
                                 "quantity": str(abs(movement.quantity_delta)), "department": movement.department,
                                 "movement_type": movement.type})
        return success_response(
            {"created": created, "transaction": StockIssuanceReadSerializer(movement).data},
            message="Stock issuance recorded." if created else "This stock issuance was already recorded.",
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema(tags=["Admin · Inventory"], summary="List or create stock catalog items")
class StockItemListCreateView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"

    #: Whitelisted orderings for the SKU search. A storekeeper searching a SKU
    #: expects an exact match first, then the closest name — never the whole
    #: catalog sorted by category.
    ORDERINGS = {
        "sku": ("sku", "name", "pk"),
        "-sku": ("-sku", "name", "pk"),
        "name": ("name", "pk"),
        "-name": ("-name", "pk"),
        "category": ("category", "name", "pk"),
        "-updated": ("-updated_at", "pk"),
    }

    def get(self, request):
        zero_dec = Value(Decimal("0.0000"), output_field=DecimalField(max_digits=14, decimal_places=4))
        queryset = (
            StockItem.objects.select_related("preferred_supplier")
            .annotate(total_on_hand=Coalesce(Sum("balances__quantity_on_hand"), zero_dec))
            .order_by("category", "name", "pk")
        )
        if request.query_params.get("active") == "true": queryset=queryset.filter(is_active=True)
        if category:=request.query_params.get("category"): queryset=queryset.filter(category=category)
        stock_status = (
            request.query_params.get("stock_status")
            or request.query_params.get("status")
            or ""
        ).strip().upper()
        if stock_status in ("HEALTHY", "ADEQUATE", "IN_STOCK"):
            queryset = queryset.filter(total_on_hand__gt=Decimal("0.0000")).filter(total_on_hand__gt=F("reorder_level"))
        elif stock_status == "LOW_STOCK":
            queryset = queryset.filter(
                total_on_hand__gt=Decimal("0.0000"),
                reorder_level__gt=Decimal("0.0000"),
                total_on_hand__lte=F("reorder_level"),
            )
        elif stock_status == "OUT_OF_STOCK":
            queryset = queryset.filter(total_on_hand__lte=Decimal("0.0000"))
        elif stock_status == "NEEDS_REORDER":
            queryset = queryset.filter(
                Q(total_on_hand__lte=Decimal("0.0000"))
                | Q(reorder_level__gt=Decimal("0.0000"), total_on_hand__lte=F("reorder_level"))
            )
        # SKU search: the SKU, the item name, the category and the printed
        # barcode all identify the same record, so one search box may match any
        # of them. An exact (case-insensitive) SKU match is ordered first
        # because the add-item screen uses this endpoint to detect that a SKU
        # already exists before a duplicate is created.
        search = (request.query_params.get("search") or "").strip()
        if search:
            queryset = queryset.filter(
                Q(sku__icontains=search) | Q(name__icontains=search)
                | Q(category__icontains=search) | Q(barcode__iexact=search)
            )
        ordering = self.ORDERINGS.get(request.query_params.get("ordering") or "")
        if ordering:
            if request.query_params.get("ordering") == "category":
                cat_expr, cat_norm = category_order_expression("category")
                queryset = queryset.annotate(_cat_rank=cat_expr, _cat_norm=cat_norm).order_by("_cat_rank", "_cat_norm", "name", "pk")
            else:
                queryset = queryset.order_by(*ordering)
        elif search:
            queryset = queryset.annotate(
                sku_match=Case(When(sku__iexact=search, then=Value(0)), default=Value(1), output_field=IntegerField())
            ).order_by("sku_match", "name", "pk")
        else:
            cat_expr, cat_norm = category_order_expression("category")
            queryset = queryset.annotate(_cat_rank=cat_expr, _cat_norm=cat_norm).order_by("_cat_rank", "_cat_norm", "name", "pk")
        return _page(self, request, queryset, StockItemSerializer)

    def post(self, request):
        # Binding and validating first keeps every 400 cheap and complete: the
        # caller never sees "created, then rejected because the opening
        # quantity could not be converted".
        serializer = StockItemSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        opening_qty = request.data.get("opening_quantity")
        opening_loc = request.data.get("opening_location_id")
        opening_unit = request.data.get("opening_unit")
        opening_factor = request.data.get("opening_conversion_factor")
        supplied = any(value not in (None, "") for value in (opening_qty, opening_loc, opening_unit, opening_factor))
        opening = None
        location = None
        if supplied:
            if opening_qty in (None, ""):
                raise ValidationError({"opening_quantity": "Enter the opening quantity, or clear the opening-stock fields."})
            if opening_loc in (None, ""):
                raise ValidationError({"opening_location_id": "Choose the location the opening quantity sits in."})
            raw = {"item_id": 1, "location_id": opening_loc, "quantity": opening_qty,
                   "unit": opening_unit or "", "conversion_factor": opening_factor or None}
            opening_serializer = OpeningStockSerializer(data=raw)
            if not opening_serializer.is_valid():
                aliases = {"quantity": "opening_quantity", "location_id": "opening_location_id",
                           "unit": "opening_unit", "conversion_factor": "opening_conversion_factor"}
                raise ValidationError({aliases.get(k, k): v for k, v in opening_serializer.errors.items()})
            opening = opening_serializer.validated_data
            location = StockLocation.objects.filter(pk=opening["location_id"], is_active=True).first()
            if location is None:
                raise ValidationError({"opening_location_id": "Choose an active stock location."})
        # ONE transaction for the item AND its opening movement: a rejected
        # opening quantity must leave NO catalog row behind, otherwise the
        # retry hits a duplicate SKU that the operator never meant to create.
        try:
            with transaction.atomic():
                item = serializer.save()
                if opening is not None:
                    quantity, evidence = _opening_in_base_units(item, opening)
                    record_opening_stock(item=item, location=location, quantity=quantity, actor=request.user,
                        source_key=f"item-opening:{item.pk}:{location.pk}", unit_cost=item.standard_cost,
                        notes="Initial opening stock on item creation", metadata=evidence)
        except IntegrityError as exc:
            raise ValidationError({"detail": "Another record was saved with the same code or the same direct-sale POS menu item. Reload and try again."}) from exc
        log_action(actor=request.user, action="STOCK_ITEM_CREATED", instance=item, request=request)
        return success_response(StockItemSerializer(item).data, message="Stock item created.", status=status.HTTP_201_CREATED)


@extend_schema(tags=["Admin · Inventory"], summary="Identify one stock item from a scanned barcode")
class StockBarcodeLookupView(APIView):
    """Task 03 — narrow, read-only lookup for a USB HID barcode scanner.

    One indexed query per scan instead of downloading the catalogue. The
    response identifies the item and reports its CURRENT balances; it records
    NO movement, adjustment, receipt or count, and the permission it requires is
    the read-side ``inventory.manage`` — the same capability that already lets a
    department see stock. The screen still needs ``inventory.record`` to act on
    what it found.

    ``?barcode=`` (or ``?code=``) is the scanned value. A code matching nothing
    returns 404 with a message that says so plainly; a code matching more than
    one item returns 400 asking for the duplicate to be corrected, because
    guessing which item was meant is exactly the mistake a stock room cannot
    afford.
    """

    permission_classes = [HasCapability]
    required_capability = "inventory.manage"

    def get(self, request):
        from .services.stock_barcode_service import resolve_stock_item, scan_payload

        code = (
            request.query_params.get("barcode")
            or request.query_params.get("code")
            or request.query_params.get("sku")
            or ""
        )
        item, matched_by = resolve_stock_item(code)
        payload = scan_payload(item, matched_by)
        message = (
            f"{item.name} · {item.sku}"
            + (" (inactive item)" if not item.is_active else "")
        )
        return success_response(payload, message=message)


@extend_schema(tags=["Admin · Inventory"], summary="Find active POS menu items for inventory recipe setup")
class InventoryMenuItemDirectoryView(APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"

    def get(self, request):
        from apps.pos.models import MenuItem

        queryset = MenuItem.objects.filter(is_active=True).select_related("category").order_by("category__sort_order", "category__name", "name", "pk")
        if search := request.query_params.get("search"):
            queryset = queryset.filter(Q(sku__icontains=search) | Q(name__icontains=search) | Q(category__name__icontains=search))
        return _page(self, request, queryset, InventoryMenuItemDirectorySerializer)


class StockItemDetailView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def patch(self, request, pk):
        item=StockItem.objects.select_related("preferred_supplier").filter(pk=pk).first()
        if item is None: raise NotFound("Stock item not found.")
        previous_reorder_level = item.reorder_level
        serializer=StockItemSerializer(item, data=request.data, partial=True); serializer.is_valid(raise_exception=True)
        try:
            item=serializer.save()
        except IntegrityError as exc:
            raise ValidationError({"detail": "Another record was saved with the same code or the same direct-sale POS menu item. Reload and try again."}) from exc
        if item.reorder_level != previous_reorder_level:
            evaluate_item_stock_threshold_alerts(item=item, previous_reorder_level=previous_reorder_level)
        # Classification and direct-sale configuration decide HOW stock is
        # deducted, so the change is auditable like any other control change.
        log_action(
            actor=request.user, action="STOCK_ITEM_UPDATED", instance=item, request=request,
            summary=f"Stock item {item.sku} updated",
            metadata={
                "sku": item.sku, "item_type": item.item_type,
                "direct_sale_menu_item": item.direct_sale_menu_item_id,
                "direct_sale_location": item.direct_sale_location_id,
                "direct_sale_quantity": str(item.direct_sale_quantity),
                "direct_sale_configured": item.is_direct_sale_configured,
            },
        )
        return success_response(StockItemSerializer(item).data, message="Stock item updated.")


@extend_schema(tags=["Admin · Inventory"], summary="List current locked stock-balance projections")
class StockBalanceListView(APIView):
    """Stock at hand, searchable by every identifier a storekeeper actually has.

    One ``search`` term matches the item's SKU, name, category, printed barcode
    and the location's code or name, so a single box answers "where is this
    thing". Filtering happens in SQL against indexed columns and the item and
    location are joined in the same query (``select_related``), so a page of
    balances costs ONE query plus the count — never one query per row.
    """

    permission_classes = [HasCapability]; required_capability = "inventory.manage"

    #: Whitelisted sort keys. An arbitrary ``?ordering=`` is never passed to
    #: the ORM; anything unknown keeps the default (SKU, then location).
    ORDERINGS = {
        "sku": ("item__sku", "location__code", "pk"),
        "-sku": ("-item__sku", "location__code", "pk"),
        "name": ("item__name", "location__code", "pk"),
        "-name": ("-item__name", "location__code", "pk"),
        "category": ("_cat_rank", "_cat_norm", "item__name", "location__code", "pk"),
        "location": ("location__code", "item__sku", "pk"),
        "quantity": ("quantity_on_hand", "item__sku", "pk"),
        "-quantity": ("-quantity_on_hand", "item__sku", "pk"),
        "last_movement": ("last_movement_at", "pk"),
        "-last_movement": ("-last_movement_at", "pk"),
    }

    def get(self, request):
        params = request.query_params
        queryset = StockBalance.objects.select_related("item", "location")
        item_id = _positive_int_param(request, "item_id")
        location_id = _positive_int_param(request, "location_id")
        if item_id:
            queryset = queryset.filter(item_id=item_id)
        if location_id:
            queryset = queryset.filter(location_id=location_id)
        if item_type := params.get("item_type"):
            queryset = queryset.filter(item__item_type=item_type)
        if active := params.get("active"):
            queryset = queryset.filter(item__is_active=(active == "true"))
        search = (params.get("search") or "").strip()
        if search:
            queryset = queryset.filter(
                Q(item__sku__icontains=search) | Q(item__name__icontains=search)
                | Q(item__category__icontains=search) | Q(item__barcode__icontains=search)
                | Q(location__code__icontains=search) | Q(location__name__icontains=search)
            )
        # Facets are scoped to the same search, locations and stock visibility,
        # but not the selected category or page. Never combine dissimilar units.
        needs_facets = params.get("include_categories") == "true"
        category = (params.get("category") or "").strip().lower()
        if category or params.get("uncategorized") == "true":
            queryset = queryset.alias(category_key=Lower(Trim("item__category"))).filter(category_key=category)

        # Compute status breakdown across the scoped queryset before applying stock_status filter.
        counts_agg = queryset.aggregate(
            total=Count("pk"),
            out_of_stock=Count("pk", filter=Q(quantity_on_hand__lte=Decimal("0.0000"))),
            low_stock=Count(
                "pk",
                filter=Q(
                    quantity_on_hand__gt=Decimal("0.0000"),
                    item__reorder_level__gt=Decimal("0.0000"),
                    quantity_on_hand__lte=F("item__reorder_level"),
                ),
            ),
            healthy=Count(
                "pk",
                filter=Q(quantity_on_hand__gt=Decimal("0.0000")) & Q(quantity_on_hand__gt=F("item__reorder_level")),
            ),
        )
        unstocked_items = []
        default_loc = None
        if active != "false":
            default_loc = (
                StockLocation.objects.filter(pk=location_id, is_active=True).first()
                if location_id
                else StockLocation.objects.filter(is_active=True).order_by("-is_reception", "pk").first()
            )
            if default_loc is not None:
                unstocked_qs = StockItem.objects.filter(is_active=True, balances__isnull=True)
                if item_id:
                    unstocked_qs = unstocked_qs.filter(pk=item_id)
                if item_type:
                    unstocked_qs = unstocked_qs.filter(item_type=item_type)
                if search:
                    unstocked_qs = unstocked_qs.filter(
                        Q(sku__icontains=search) | Q(name__icontains=search)
                        | Q(category__icontains=search) | Q(barcode__icontains=search)
                    )
                if category or params.get("uncategorized") == "true":
                    unstocked_qs = unstocked_qs.alias(category_key=Lower(Trim("category"))).filter(category_key=category)
                unstocked_items = list(unstocked_qs.order_by("sku", "pk"))

        unstocked_count = len(unstocked_items)
        out_of_stock_total = (counts_agg["out_of_stock"] or 0) + unstocked_count
        low_stock_total = counts_agg["low_stock"] or 0
        healthy_total = counts_agg["healthy"] or 0
        status_counts = {
            "all": (counts_agg["total"] or 0) + unstocked_count,
            "healthy": healthy_total,
            "low_stock": low_stock_total,
            "out_of_stock": out_of_stock_total,
            "needs_reorder": low_stock_total + out_of_stock_total,
        }

        stock_status = (params.get("stock_status") or params.get("status") or "").strip().upper()
        if not stock_status and params.get("reorder") == "true":
            queryset = queryset.filter(quantity_on_hand__lte=F("item__reorder_level"))
        elif stock_status in ("HEALTHY", "ADEQUATE", "IN_STOCK"):
            queryset = queryset.filter(quantity_on_hand__gt=Decimal("0.0000")).filter(
                quantity_on_hand__gt=F("item__reorder_level")
            )
        elif stock_status == "LOW_STOCK":
            queryset = queryset.filter(
                quantity_on_hand__gt=Decimal("0.0000"),
                item__reorder_level__gt=Decimal("0.0000"),
                quantity_on_hand__lte=F("item__reorder_level"),
            )
        elif stock_status == "OUT_OF_STOCK":
            queryset = queryset.filter(quantity_on_hand__lte=Decimal("0.0000"))
        elif stock_status == "NEEDS_REORDER":
            queryset = queryset.filter(
                Q(quantity_on_hand__lte=Decimal("0.0000"))
                | Q(item__reorder_level__gt=Decimal("0.0000"), quantity_on_hand__lte=F("item__reorder_level"))
            )

        facets = queryset if needs_facets else None
        ordering_key = params.get("ordering")
        ordering = self.ORDERINGS.get(ordering_key, self.ORDERINGS["sku"])
        # Cumulative Stock-at-Hand columns (opening, general total, last
        # replenishment, last issue, total issued, balance, last updated) are
        # attached as correlated subqueries over the append-only movement
        # ledger: still ONE query for the page, no denormalised counters, and
        # nothing that can reset daily or on refresh.
        ordered_qs = annotate_stock_history(queryset)
        if ordering_key == "category":
            cat_expr, cat_norm = category_order_expression("item__category")
            ordered_qs = ordered_qs.annotate(_cat_rank=cat_expr, _cat_norm=cat_norm)
        ordered_qs = ordered_qs.order_by(*ordering)
        if stock_status in ("OUT_OF_STOCK", "NEEDS_REORDER") and unstocked_items and default_loc is not None:
            virtual_balances = [
                StockBalance(
                    id=None,
                    item=item,
                    location=default_loc,
                    quantity_on_hand=Decimal("0.0000"),
                    last_movement_at=None,
                    updated_at=item.updated_at,
                )
                for item in unstocked_items
            ]
            combined = list(ordered_qs) + virtual_balances
            response = _page(self, request, combined, StockBalanceSerializer)
        else:
            response = _page(self, request, ordered_qs, StockBalanceSerializer)

        response.data["status_counts"] = status_counts
        if needs_facets:
            groups = (facets.order_by().values(category_key=Lower(Trim("item__category")),
                                                unit=Upper(Trim("item__base_unit")))
                      .annotate(label=Min(Trim("item__category")), quantity=Sum("quantity_on_hand"))
                      .order_by("category_key", "unit"))
            categories = {}
            for group in groups:
                key = group["category_key"]
                entry = categories.setdefault(key, {"key": key, "label": group["label"] or "Uncategorized", "units": []})
                entry["units"].append({"unit": group["unit"], "quantity": str(group["quantity"].quantize(Decimal("0.0001")))})
            rank_map = category_rank_map()
            ordered_categories = sorted(
                categories.values(),
                key=lambda entry: category_sort_key(entry["label"] if entry["key"] else "", rank_map),
            )
            response.data["data"] = {
                "results": response.data["data"], "categories": ordered_categories,
                "locations": list(StockLocation.objects.order_by("name", "pk").values("id", "code", "name")),
                "status_counts": status_counts,
            }
        return response


@extend_schema(tags=["Admin · Inventory"], summary="Correct one stock balance (administrator only)")
class StockBalanceAdjustView(StockRecordingMixin, APIView):
    """Administrator-only correction of stock at hand.

    Gated on ``inventory.adjust.approve`` — the capability that already owns
    stock-adjustment authority — so a storekeeper who may record movements
    still cannot silently restate a balance. The correction is posted as an
    immutable ADJUSTMENT movement plus append-only adjustment evidence (who,
    previous, new, when, why); the balance projection is never overwritten in
    place and history is never recalculated.
    """

    permission_classes = [HasCapability]; required_capability = "inventory.adjust.approve"

    def post(self, request, pk):
        balance = StockBalance.objects.select_related("item", "location").filter(pk=pk).first()
        if balance is None: raise NotFound("Stock balance not found.")
        serializer = StockBalanceAdjustSerializer(data=request.data); serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        adjustment, created = adjust_stock_balance(
            balance=balance, new_quantity=data["quantity"], reason=data["reason"], actor=request.user,
            notes=data.get("notes", ""), idempotency_key=data.get("idempotency_key", ""),
        )
        if created:
            log_action(
                actor=request.user, action="STOCK_BALANCE_ADJUSTED", instance=balance, request=request,
                summary=f"{balance.item.sku} @ {balance.location.code} corrected",
                changes={
                    "previous_quantity": str(adjustment.previous_quantity),
                    "new_quantity": str(adjustment.new_quantity),
                    "quantity_delta": str(adjustment.quantity_delta),
                },
                metadata={
                    "balance_id": balance.pk, "item_sku": balance.item.sku,
                    "location_code": balance.location.code, "base_unit": adjustment.base_unit,
                    "reason": adjustment.reason, "movement": adjustment.movement.reference,
                },
            )
        balance.refresh_from_db()
        return success_response(
            {
                "adjustment": StockBalanceAdjustmentSerializer(adjustment).data,
                "balance": StockBalanceSerializer(balance).data,
            },
            message="Stock balance corrected." if created else "This correction was already recorded.",
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema(tags=["Admin · Inventory"], summary="List stock-balance corrections (audit trail)")
class StockBalanceAdjustmentListView(APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"

    def get(self, request):
        queryset = (StockBalanceAdjustment.objects
                    .select_related("item", "location", "actor", "movement")
                    .order_by("-created_at", "-pk"))
        if item_id := request.query_params.get("item_id"): queryset = queryset.filter(item_id=item_id)
        if location_id := request.query_params.get("location_id"): queryset = queryset.filter(location_id=location_id)
        if balance_id := request.query_params.get("balance_id"): queryset = queryset.filter(balance_id=balance_id)
        return _page(self, request, queryset, StockBalanceAdjustmentSerializer)


@extend_schema(tags=["Admin · Inventory"], summary="Replenish an existing stock item without changing its master data")
class StockItemReplenishView(StockRecordingMixin, APIView):
    """Add stock to an existing item — the 'replenish' half of Add Stock Item.

    Selecting an existing SKU must never create a second catalog row and must
    never rewrite that row's name, category, unit, barcode or selling
    references. This endpoint therefore accepts ONLY a quantity (in a chosen
    unit), a location, an optional unit cost and free-text references: the
    master record is untouched, and the stock increase is an auditable RECEIPT
    movement rather than a redefinition of the item.
    """

    permission_classes = [HasCapability]; required_capability = "inventory.manage"

    def post(self, request, pk):
        item = StockItem.objects.select_related("preferred_supplier").filter(pk=pk).first()
        if item is None: raise NotFound("Stock item not found.")
        serializer = StockReplenishSerializer(data=request.data); serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        location = StockLocation.objects.filter(pk=data["location_id"]).first()
        if location is None: raise NotFound("Stock location not found.")
        movement, created = replenish_stock_item(
            item=item, location=location, quantity=data["quantity"], actor=request.user,
            unit=data.get("unit") or "", conversion_factor=data.get("conversion_factor"),
            unit_cost=data.get("unit_cost"), supplier_reference=data.get("supplier_reference", ""),
            notes=data.get("notes", ""), idempotency_key=data.get("idempotency_key", ""),
        )
        if created:
            log_action(
                actor=request.user, action="STOCK_REPLENISHED", instance=item, request=request,
                summary=f"{item.sku} replenished at {location.code}",
                metadata={
                    "movement": movement.reference, "location_code": location.code,
                    "quantity_delta": str(movement.quantity_delta),
                    "entered_quantity": movement.metadata.get("entered_quantity"),
                    "entered_unit": movement.metadata.get("entered_unit"),
                    "base_unit": item.base_unit, "unit_cost": str(movement.unit_cost or ""),
                },
            )
        balance = StockBalance.objects.select_related("item", "location").filter(item=item, location=location).first()
        return success_response(
            {
                "movement": StockMovementSerializer(StockMovement.objects.select_related("item", "location", "actor").get(pk=movement.pk)).data,
                "balance": StockBalanceSerializer(balance).data if balance else None,
                "item": StockItemSerializer(item).data,
            },
            message="Stock replenished." if created else "This replenishment was already recorded.",
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema(tags=["Admin · Inventory"], summary="List immutable stock movement ledger")
class StockMovementLedgerReportView(APIView):
    """Read-only category-filtered ledger with an exact running previous balance."""
    permission_classes = [HasCapability]; required_capability = "inventory.manage"

    def get(self, request):
        from django.db.models import OuterRef, Subquery
        category = (request.query_params.get("category") or "").strip()
        location_id = _positive_int_param(request, "location_id")
        queryset = StockMovement.objects.select_related("item", "location", "actor").order_by("occurred_at", "pk")
        if category and category != "__all__":
            if category == "__uncategorized__":
                queryset = queryset.alias(category_key=Lower(Trim("item__category"))).filter(category_key="")
            else:
                queryset = queryset.filter(item__category__iexact=category)
        if location_id:
            if not StockLocation.objects.filter(pk=location_id).exists():
                raise ValidationError({"location_id": "Select an existing stock location."})
            queryset = queryset.filter(location_id=location_id)
        if movement_type := request.query_params.get("type"):
            allowed_types = {choice for choice, _ in StockMovement.Type.choices}
            if movement_type not in allowed_types:
                raise ValidationError({"type": "Select a valid stock movement type."})
            queryset = queryset.filter(type=movement_type)
        if department := request.query_params.get("department"):
            queryset = queryset.filter(department=department)
        report_workflows = {KITCHEN_ISSUE: kitchen_issue_query, LEGACY_KITCHEN: legacy_kitchen_query,
                            MANUAL_STOCK_OUT: manual_stock_out_query}
        workflow = request.query_params.get("workflow")
        if workflow:
            if workflow not in report_workflows:
                raise ValidationError({"workflow": "Select a valid issue workflow."})
            queryset = queryset.filter(report_workflows[workflow]())
        if item_id := _positive_int_param(request, "item_id"):
            queryset = queryset.filter(item_id=item_id)
        if movement_id := _positive_int_param(request, "movement_id"):
            queryset = queryset.filter(pk=movement_id)
        start_date = end_date = None
        if start := request.query_params.get("start"):
            start_date = parse_date(start)
            if start_date is None: raise ValidationError({"start": "Use ISO date format YYYY-MM-DD."})
            lower, _ = hotel_date_bounds(start_date, start_date)
            queryset = queryset.filter(occurred_at__gte=lower)
        if end := request.query_params.get("end"):
            end_date = parse_date(end)
            if end_date is None: raise ValidationError({"end": "Use ISO date format YYYY-MM-DD."})
            _, upper = hotel_date_bounds(end_date, end_date)
            queryset = queryset.filter(occurred_at__lt=upper)
        if start_date and end_date and end_date < start_date:
            raise ValidationError({"end": "End date cannot be before start date."})
        prior = StockMovement.objects.filter(item_id=OuterRef("item_id"), location_id=OuterRef("location_id")).filter(
            Q(occurred_at__lt=OuterRef("occurred_at")) | Q(occurred_at=OuterRef("occurred_at"), pk__lt=OuterRef("pk"))
        ).order_by().values("item_id").annotate(total=Sum("quantity_delta")).values("total")[:1]
        queryset = queryset.annotate(previous_balance=Coalesce(Subquery(prior), Value(Decimal("0"))))
        paginator = StandardPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        data = StockMovementSerializer(page, many=True).data
        for row, movement in zip(data, page):
            row["id"] = movement.pk
            row["previous_balance"] = str(movement.previous_balance)
            row["balance_after"] = str(movement.previous_balance + movement.quantity_delta)
            row["location_name"] = movement.location.name
            row["category"] = movement.item.category or ""
        return paginator.get_paginated_response(data)


class StockMovementListView(APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def get(self, request):
        queryset=StockMovement.objects.select_related(
            "item", "location", "actor", "menu_item", "preparation_batch"
        ).order_by("-occurred_at", "-pk")
        if item_id:=request.query_params.get("item_id"): queryset=queryset.filter(item_id=item_id)
        if location_id:=request.query_params.get("location_id"): queryset=queryset.filter(location_id=location_id)
        if movement_type:=request.query_params.get("type"): queryset=queryset.filter(type=movement_type)
        workflows = {KITCHEN_ISSUE: kitchen_issue_query, LEGACY_KITCHEN: legacy_kitchen_query,
                     MANUAL_STOCK_OUT: manual_stock_out_query}
        if workflow := workflows.get(request.query_params.get("workflow")):
            queryset = queryset.filter(workflow())
        if department:=request.query_params.get("department"): queryset=queryset.filter(department=department)
        if item_type:=request.query_params.get("item_type"): queryset=queryset.filter(item__item_type=item_type)
        start = request.query_params.get("start")
        end = request.query_params.get("end")
        start_date = parse_date(start) if start else None
        end_date = parse_date(end) if end else None
        if start and start_date is None: raise ValidationError({"start": "Use ISO date format YYYY-MM-DD."})
        if end and end_date is None: raise ValidationError({"end": "Use ISO date format YYYY-MM-DD."})
        if start_date and end_date and end_date < start_date:
            raise ValidationError({"end": "End date cannot be before start date."})
        if start_date and end_date:
            lower, upper = hotel_date_bounds(start_date, end_date)
            queryset = queryset.filter(occurred_at__gte=lower, occurred_at__lt=upper)
        elif start_date:
            lower, _ = hotel_date_bounds(start_date, start_date)
            queryset = queryset.filter(occurred_at__gte=lower)
        elif end_date:
            _, upper = hotel_date_bounds(end_date, end_date)
            queryset = queryset.filter(occurred_at__lt=upper)
        return _page(self, request, queryset, StockMovementSerializer)


@extend_schema(tags=["Admin · Inventory"], summary="List or record manual dish ingredient issues")
class ManualIngredientIssueListCreateView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]
    required_capability = "inventory.manage"

    def get(self, request):
        queryset = StockIssueBatch.objects.select_related(
            "menu_item", "location", "created_by"
        ).prefetch_related("movements__item", "movements__location").order_by(
            "-preparation_on", "-created_at", "-pk"
        )
        if menu_item_id := request.query_params.get("menu_item_id"):
            queryset = queryset.filter(menu_item_id=menu_item_id)
        if batch_reference := request.query_params.get("batch_reference"):
            queryset = queryset.filter(batch_reference__icontains=batch_reference)
        return _page(self, request, queryset, StockIssueBatchSerializer)

    def post(self, request):
        serializer = ManualIngredientIssueCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        batch, created = create_manual_ingredient_issue(
            menu_item_id=data["menu_item_id"], location_id=data["location_id"],
            department=data["department"], recipient=data["recipient"],
            preparation_on=data.get("preparation_on"), batch_reference=data.get("batch_reference", ""),
            notes=data.get("notes", ""), lines=data["lines"], actor=request.user,
            idempotency_key=data["idempotency_key"],
        )
        if created:
            log_action(
                actor=request.user, action="MANUAL_INGREDIENT_ISSUE_CREATED", instance=batch,
                summary=f"Manual ingredient issue {batch.reference} recorded for {batch.menu_item.name}",
                metadata={
                    "reference": batch.reference, "dish_sku": batch.menu_item.sku,
                    "preparation_on": batch.preparation_on.isoformat(),
                    "line_count": batch.movements.count(),
                },
            )
        batch = StockIssueBatch.objects.select_related(
            "menu_item", "location", "created_by"
        ).prefetch_related("movements__item", "movements__location").get(pk=batch.pk)
        return success_response(
            StockIssueBatchSerializer(batch).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


def _recipe_or_404(reference):
    recipe = StockRecipe.objects.select_related("menu_item", "location", "created_by", "retired_by").prefetch_related("lines__item").filter(reference=reference).first()
    if recipe is None: raise NotFound("Stock recipe not found.")
    return recipe


@extend_schema(tags=["Admin · Inventory"], summary="List or create versioned POS menu stock recipes")
class StockRecipeListCreateView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def get(self, request):
        queryset = StockRecipe.objects.select_related("menu_item", "location", "created_by", "retired_by").prefetch_related("lines__item").order_by("menu_item__sku", "-version")
        if request.query_params.get("active") == "true": queryset = queryset.filter(is_active=True)
        if menu_item_id := request.query_params.get("menu_item_id"): queryset = queryset.filter(menu_item_id=menu_item_id)
        return _page(self, request, queryset, StockRecipeSerializer)
    def post(self, request):
        serializer = StockRecipeCreateSerializer(data=request.data); serializer.is_valid(raise_exception=True); data = serializer.validated_data
        from apps.pos.models import MenuItem
        menu_item = MenuItem.objects.filter(pk=data["menu_item_id"], is_active=True).first()
        if menu_item is None: raise NotFound("Active POS menu item not found.")
        location = StockLocation.objects.filter(pk=data["location_id"]).first()
        if location is None: raise NotFound("Stock location not found.")
        key = scoped_key(prefix="stock-recipe", scope=f"menu:{menu_item.pk}", raw_key=data["idempotency_key"])
        recipe, created = create_stock_recipe(menu_item=menu_item, location=location, tracking_mode=data["tracking_mode"],
                                               components=data.get("components", []), actor=request.user, idempotency_key=key,
                                               notes=data.get("notes", ""))
        recipe = _recipe_or_404(recipe.reference)
        if created: log_action(actor=request.user, action="STOCK_RECIPE_VERSION_CREATED", instance=recipe, request=request, metadata={"reference": recipe.reference, "version": recipe.version})
        return success_response(StockRecipeSerializer(recipe).data, message="Stock recipe version created." if created else "Existing stock recipe returned.", status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class StockRecipeRetireView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def post(self, request, reference):
        recipe = retire_stock_recipe(recipe=_recipe_or_404(reference), actor=request.user)
        recipe = _recipe_or_404(recipe.reference)
        log_action(actor=request.user, action="STOCK_RECIPE_RETIRED", instance=recipe, request=request, metadata={"reference": recipe.reference})
        return success_response(StockRecipeSerializer(recipe).data, message="Stock recipe retired.")


@extend_schema(tags=["Admin · Inventory"], summary="List durable POS-to-inventory recipe-consumption hand-offs")
class StockConsumptionRequestListView(APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def get(self, request):
        queryset = StockConsumptionRequest.objects.select_related("pos_order", "pos_order__created_by", "processed_by").order_by("-requested_at", "-pk")
        if status_value := request.query_params.get("status"):
            queryset = queryset.filter(status=status_value)
        return _page(self, request, queryset, StockConsumptionRequestSerializer)


class StockConsumptionRequestProcessView(APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def post(self, request, reference):
        consumption = StockConsumptionRequest.objects.filter(reference=reference).first()
        if consumption is None: raise NotFound("Stock-consumption request not found.")
        consumption, created = process_pos_stock_consumption(request=consumption, actor=request.user)
        consumption = StockConsumptionRequest.objects.select_related("pos_order", "pos_order__created_by", "processed_by").get(pk=consumption.pk)
        if consumption.status in {StockConsumptionRequest.Status.PROCESSED, StockConsumptionRequest.Status.SKIPPED}:
            message = "POS stock consumption processed." if created else "POS stock consumption was already processed."
        else:
            message = "POS stock consumption needs recipe configuration before it can post."
        log_action(actor=request.user, action="POS_STOCK_CONSUMPTION_HANDLED", instance=consumption, request=request,
                   metadata={"reference": consumption.reference, "status": consumption.status})
        return success_response(StockConsumptionRequestSerializer(consumption).data, message=message)


class StockConsumptionCatchUpView(APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def post(self, request):
        limit = request.data.get("limit", 200) if isinstance(request.data, dict) else 200
        summary = process_pending_pos_consumption(limit=limit, actor=request.user)
        return success_response(summary, message="Pending POS consumption hand-offs processed.")


class StockConsumptionReverseView(APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def post(self, request, reference):
        consumption = StockConsumptionRequest.objects.filter(reference=reference).first()
        if consumption is None: raise NotFound("Stock-consumption request not found.")
        reason = (request.data.get("reason") or "") if isinstance(request.data, dict) else ""
        consumption, reversed_now = reverse_pos_stock_consumption(
            request_or_order=consumption, actor=request.user, reason=reason,
        )
        consumption = StockConsumptionRequest.objects.select_related("pos_order", "pos_order__created_by", "processed_by").get(pk=consumption.pk)
        log_action(actor=request.user, action="POS_STOCK_CONSUMPTION_REVERSED", instance=consumption, request=request,
                   metadata={"reference": consumption.reference, "reversed": reversed_now})
        return success_response(
            StockConsumptionRequestSerializer(consumption).data,
            message="POS stock consumption reversed." if reversed_now else "No active consumption to reverse.",
        )


@extend_schema(tags=["Admin · Inventory"], summary="List stock counts or begin a frozen stock-count snapshot")
class StockCountListCreateView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def get(self, request):
        queryset = StockCount.objects.select_related("location", "initiated_by", "submitted_by", "approved_by").prefetch_related("lines__item", "lines__adjustment_movement").order_by("-created_at", "-pk")
        if status_value := request.query_params.get("status"):
            queryset = queryset.filter(status=status_value)
        if location_id := request.query_params.get("location_id"):
            queryset = queryset.filter(location_id=location_id)
        return _page(self, request, queryset, StockCountSerializer)
    def post(self, request):
        serializer = StockCountCreateSerializer(data=request.data); serializer.is_valid(raise_exception=True); data = serializer.validated_data
        location = StockLocation.objects.filter(pk=data["location_id"]).first()
        if location is None: raise NotFound("Stock location not found.")
        stock_count = start_stock_count(location=location, item_ids=data["item_ids"], actor=request.user, notes=data.get("notes", ""))
        stock_count = StockCount.objects.select_related("location", "initiated_by", "submitted_by", "approved_by").prefetch_related("lines__item", "lines__adjustment_movement").get(pk=stock_count.pk)
        log_action(actor=request.user, action="STOCK_COUNT_STARTED", instance=stock_count, request=request, metadata={"reference": stock_count.reference})
        return success_response(StockCountSerializer(stock_count).data, message="Stock-count snapshot started.", status=status.HTTP_201_CREATED)


class StockCountDetailView(APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def get(self, request, reference):
        stock_count = StockCount.objects.select_related("location", "initiated_by", "submitted_by", "approved_by").prefetch_related("lines__item", "lines__adjustment_movement").filter(reference=reference).first()
        if stock_count is None: raise NotFound("Stock count not found.")
        return success_response(StockCountSerializer(stock_count).data)


class StockCountSubmitView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def post(self, request, reference):
        serializer = StockCountSubmitSerializer(data=request.data); serializer.is_valid(raise_exception=True)
        stock_count = StockCount.objects.filter(reference=reference).first()
        if stock_count is None: raise NotFound("Stock count not found.")
        stock_count = submit_stock_count(stock_count=stock_count, counts=serializer.validated_data["lines"], actor=request.user)
        stock_count = StockCount.objects.select_related("location", "initiated_by", "submitted_by", "approved_by").prefetch_related("lines__item", "lines__adjustment_movement").get(pk=stock_count.pk)
        log_action(actor=request.user, action="STOCK_COUNT_SUBMITTED", instance=stock_count, request=request, metadata={"reference": stock_count.reference})
        message = "Stock count posted without adjustment." if stock_count.status == StockCount.Status.POSTED else "Stock count submitted for variance approval."
        return success_response(StockCountSerializer(stock_count).data, message=message)


class StockCountApproveView(APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.adjust.approve"
    def post(self, request, reference):
        before = StockCount.objects.select_related("initiated_by", "submitted_by").filter(reference=reference).first()
        if before is None: raise NotFound("Stock count not found.")
        previous_status = before.status
        stock_count = approve_stock_count(stock_count=before, actor=request.user)
        stock_count = StockCount.objects.select_related("location", "initiated_by", "submitted_by", "approved_by").prefetch_related("lines__item", "lines__adjustment_movement").get(pk=stock_count.pk)
        metadata = {"reference": stock_count.reference}
        metadata.update(approval_decision_metadata(
            category=ApprovalCategory.STOCK_COUNT, reference=stock_count.reference,
            initiated_by=stock_count.submitted_by or stock_count.initiated_by, decided_by=request.user,
            previous_status=previous_status, new_status=stock_count.status,
        ))
        log_action(actor=request.user, action="STOCK_COUNT_APPROVED_AND_POSTED", instance=stock_count, request=request, metadata=metadata)
        return success_response(StockCountSerializer(stock_count).data, message="Approved stock-count adjustments posted.")


@extend_schema(tags=["Admin · Inventory"], summary="Record a source-keyed controlled outgoing stock issue")
class StockIssueView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def post(self, request):
        serializer=IssueStockSerializer(data=request.data); serializer.is_valid(raise_exception=True); data=serializer.validated_data
        item=StockItem.objects.filter(pk=data["item_id"]).first()
        if item is None: raise NotFound("Stock item not found.")
        location=StockLocation.objects.filter(pk=data["location_id"]).first()
        if location is None: raise NotFound("Stock location not found.")
        key=scoped_key(prefix="stock-issue", scope=f"staff:{request.user.pk}", raw_key=data.get("idempotency_key"))
        if not key: raise ValidationError({"idempotency_key": "An idempotency key is required for stock issue."})
        # A crate leaving the store is the common case ("give the bar 3 crates"),
        # so an issue may be stated in a container unit. It is converted to the
        # item's own base unit exactly once, here, using the item's declared pack
        # size (or the operator's explicit factor); the ledger always stores the
        # base-unit quantity, and omitting the unit keeps the old contract.
        quantity = data["quantity"]
        issued_unit = str(data.get("unit") or "").strip()
        if issued_unit:
            quantity, _evidence = resolve_entered_quantity(
                data["quantity"], item=item, unit=issued_unit,
                conversion_factor=data.get("conversion_factor"), allow_declared_pack_size=True,
            )
        elif data.get("conversion_factor") is not None:
            raise ValidationError({
                "unit": "Choose the unit the issued quantity is counted in before giving a conversion factor."
            })
        movement, created=issue_stock(item=item, location=location, quantity=quantity, actor=request.user, source_key=key,
                                      movement_type=data["type"], source_reference=data.get("source_reference", ""), notes=data.get("notes", ""),
                                      department=data.get("department", ""), recipient=data.get("recipient", ""))
        if created:
            # The immutable movement already carries item, quantity, store,
            # department, recipient, issuing user and reason; the audit log adds
            # the request-level trail (who pressed the button, from where).
            log_action(
                actor=request.user, action="STOCK_ISSUED", instance=movement, request=request,
                summary=f"Issued {movement.quantity_delta} {item.base_unit} of {item.sku} to {movement.department or 'no department named'}",
                metadata={
                    "reference": movement.reference, "item": item.sku, "location": location.code,
                    "department": movement.department, "recipient": movement.recipient,
                    "quantity": str(data["quantity"]), "type": movement.type,
                },
            )
        return success_response(StockMovementSerializer(StockMovement.objects.select_related("item", "location", "actor").get(pk=movement.pk)).data,
                                message="Stock issue recorded." if created else "Existing stock issue returned.",
                                status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@extend_schema(tags=["Admin · Inventory"], summary="Record a source-keyed opening stock balance")
def _opening_in_base_units(item, data):
    """Convert a typed opening quantity into the item's own base unit.

    The base unit is what every balance, issue, receipt and report is measured
    in; the unit the quantity was COUNTED in is evidence only. The conversion
    rules live in one shared service helper, so opening stock, replenishment
    and every other typed quantity can never disagree about what "1 CRATE"
    means. No implicit pack-size lookup happens here: one item's saved pack
    size does not prove which container was actually counted, so the operator
    states the container size themselves.
    """
    unit = data.get("unit") or item.base_unit
    factor = data.get("conversion_factor")
    try:
        return resolve_entered_quantity(
            data["quantity"], item=item, unit=unit, conversion_factor=factor,
            allow_declared_pack_size=False,
        )
    except InvalidOperation as exc:
        raise ValidationError({"quantity": "The converted quantity is too large to record."}) from exc


class StockOpeningView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    @transaction.atomic
    def post(self, request):
        serializer = OpeningStockSerializer(data=request.data); serializer.is_valid(raise_exception=True); data = serializer.validated_data
        item = StockItem.objects.select_for_update().filter(pk=data["item_id"], is_active=True).first()
        if item is None: raise ValidationError({"item_id": "Choose an active stock item."})
        location = StockLocation.objects.filter(pk=data["location_id"], is_active=True).first()
        if location is None: raise ValidationError({"location_id": "Choose an active stock location."})
        quantity, evidence = _opening_in_base_units(item, data)
        from apps.hotel.models import HotelSettings

        commencement_date = HotelSettings.get_settings().opening_stock_commencement_date
        effective_date = data.get("effective_date")
        if commencement_date is not None and effective_date is not None and effective_date < commencement_date:
            raise ValidationError({
                "effective_date": (
                    f"Opening stock accounting commences on {commencement_date:%d %B %Y}. "
                    f"Choose {commencement_date.isoformat()} or a later date."
                )
            })
        metadata = dict(evidence or {})
        if effective_date is not None:
            metadata["effective_date"] = effective_date.isoformat()
        if commencement_date is not None:
            metadata["opening_stock_commencement_date"] = commencement_date.isoformat()
        raw_key = data.get("idempotency_key") or f"opening:{item.pk}:{location.pk}:{data['quantity']}"
        key = scoped_key(prefix="stock-opening", scope=f"staff:{request.user.pk}", raw_key=raw_key)
        existing = StockMovement.objects.filter(source_key=key).first()
        if existing:
            if (existing.item_id != item.pk or existing.location_id != location.pk or
                    existing.quantity_delta != quantity or
                    (data.get("unit_cost") is not None and existing.unit_cost != data["unit_cost"])):
                raise ValidationError({"idempotency_key": "This key was already used for different opening stock."})
            movement, created = existing, False
        else:
            if StockMovement.objects.filter(item=item, location=location, type=StockMovement.Type.OPENING).exists():
                raise ValidationError({"item_id": "An opening balance already exists for this item and location. Use a receipt or an approved adjustment instead."})
            movement, created = record_opening_stock(
                item=item, location=location, quantity=quantity, actor=request.user,
                source_key=key, unit_cost=data.get("unit_cost"), notes=data.get("notes", ""), metadata=metadata,
            )
        return success_response(
            StockMovementSerializer(StockMovement.objects.select_related("item", "location", "actor").get(pk=movement.pk)).data,
            message="Opening stock recorded." if created else "Existing opening stock returned.",
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema(tags=["Admin · Inventory"], summary="Record a source-keyed stock return into store")
class StockReturnView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def post(self, request):
        serializer = ReturnStockSerializer(data=request.data); serializer.is_valid(raise_exception=True); data = serializer.validated_data
        item = StockItem.objects.filter(pk=data["item_id"]).first()
        if item is None: raise NotFound("Stock item not found.")
        location = StockLocation.objects.filter(pk=data["location_id"]).first()
        if location is None: raise NotFound("Stock location not found.")
        raw_key = data.get("idempotency_key") or f"return:{item.pk}:{location.pk}:{data['quantity']}"
        key = scoped_key(prefix="stock-return", scope=f"staff:{request.user.pk}", raw_key=raw_key)
        movement, created = record_stock_return(
            item=item, location=location, quantity=data["quantity"], actor=request.user,
            source_key=key, unit_cost=data.get("unit_cost"),
            source_reference=data.get("source_reference", ""), notes=data.get("notes", ""),
            direction=data.get("direction", "IN"),
            department=data.get("department", ""), recipient=data.get("recipient", ""),
        )
        return success_response(
            StockMovementSerializer(StockMovement.objects.select_related("item", "location", "actor").get(pk=movement.pk)).data,
            message="Stock return recorded." if created else "Existing stock return returned.",
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema(tags=["Admin · Inventory"], summary="Transfer stock between two active locations")
class StockTransferView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]; required_capability = "inventory.manage"
    def post(self, request):
        serializer = TransferStockSerializer(data=request.data); serializer.is_valid(raise_exception=True); data = serializer.validated_data
        item = StockItem.objects.filter(pk=data["item_id"]).first()
        if item is None: raise NotFound("Stock item not found.")
        from_loc = StockLocation.objects.filter(pk=data["from_location_id"]).first()
        to_loc = StockLocation.objects.filter(pk=data["to_location_id"]).first()
        if from_loc is None or to_loc is None: raise NotFound("Stock location not found.")
        raw_key = data.get("idempotency_key") or f"transfer:{item.pk}:{from_loc.pk}:{to_loc.pk}:{data['quantity']}"
        key = scoped_key(prefix="stock-transfer", scope=f"staff:{request.user.pk}", raw_key=raw_key)
        (outbound, inbound), created = transfer_stock(
            item=item, from_location=from_loc, to_location=to_loc, quantity=data["quantity"],
            actor=request.user, transfer_key=key, notes=data.get("notes", ""),
        )
        return success_response(
            {
                "outbound": StockMovementSerializer(StockMovement.objects.select_related("item", "location", "actor").get(pk=outbound.pk)).data,
                "inbound": StockMovementSerializer(StockMovement.objects.select_related("item", "location", "actor").get(pk=inbound.pk)).data,
            },
            message="Stock transfer recorded." if created else "Existing stock transfer returned.",
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema(tags=["Admin · Procurement"], summary="List or create suppliers")
class SupplierListCreateView(APIView):
    permission_classes = [HasCapability]; required_capability = "procurement.manage"
    def get(self, request):
        queryset=Supplier.objects.all().order_by("name")
        if status_value:=request.query_params.get("status"): queryset=queryset.filter(status=status_value)
        if search:=request.query_params.get("search"): queryset=queryset.filter(Q(name__icontains=search)|Q(email__icontains=search)|Q(phone__icontains=search))
        return _page(self, request, queryset, SupplierSerializer)
    def post(self, request):
        serializer=SupplierSerializer(data=request.data); serializer.is_valid(raise_exception=True)
        supplier=serializer.save(reference=_supplier_reference())
        log_action(actor=request.user, action="SUPPLIER_CREATED", instance=supplier, request=request)
        return success_response(SupplierSerializer(supplier).data, message="Supplier created.", status=status.HTTP_201_CREATED)


class SupplierDetailView(APIView):
    permission_classes = [HasCapability]; required_capability = "procurement.manage"

    def get(self, request, pk):
        supplier = Supplier.objects.filter(pk=pk).first()
        if supplier is None: raise NotFound("Supplier not found.")
        return success_response(SupplierSerializer(supplier).data)

    def patch(self, request, pk):
        supplier=Supplier.objects.filter(pk=pk).first()
        if supplier is None: raise NotFound("Supplier not found.")
        serializer=SupplierSerializer(supplier, data=request.data, partial=True); serializer.is_valid(raise_exception=True); supplier=serializer.save()
        return success_response(SupplierSerializer(supplier).data, message="Supplier updated.")


@extend_schema(tags=["Admin · Procurement"], summary="Active delivery locations for purchase-order drafts (read-only)")
class ProcurementLocationLookupView(APIView):
    """Read-only directory of ACTIVE stock locations for the purchase-order form.

    ``/locations/`` is gated on ``inventory.manage`` because it also creates
    locations. A Procurement Officer holds ``procurement.manage`` only, so the
    purchase-order form could not search a delivery location (403) and no
    draft could ever be raised from that role. This lookup grants exactly the
    read the form needs and nothing that changes stock.
    """

    permission_classes = [HasCapability]; required_capability = "procurement.manage"

    def get(self, request):
        queryset = StockLocation.objects.filter(is_active=True).order_by("name", "pk")
        if search := (request.query_params.get("search") or "").strip():
            queryset = queryset.filter(Q(code__icontains=search) | Q(name__icontains=search))
        return _page(self, request, queryset, ProcurementLocationLookupSerializer)


@extend_schema(tags=["Admin · Procurement"], summary="Active stock items for purchase-order lines (read-only)")
class ProcurementItemLookupView(APIView):
    """Read-only, purchase-side directory of ACTIVE stock items (see the
    location lookup above for why ``/items/`` cannot be reused)."""

    permission_classes = [HasCapability]; required_capability = "procurement.manage"

    def get(self, request):
        queryset = StockItem.objects.filter(is_active=True).select_related("preferred_supplier").order_by("category", "name", "pk")
        if category := request.query_params.get("category"):
            queryset = queryset.filter(category=category)
        if search := (request.query_params.get("search") or "").strip():
            queryset = queryset.filter(Q(sku__icontains=search) | Q(name__icontains=search))
        return _page(self, request, queryset, ProcurementItemLookupSerializer)


@extend_schema(tags=["Admin · Procurement"], summary="Read-only context for reordering one item")
class ProcurementItemReorderContextView(APIView):
    """Everything the reorder dialog needs about ONE item, in one bounded read.

    Task: staff must not re-type a name, SKU, category, unit or price to
    reorder something they already stock. The dialog therefore selects an item
    and receives its identity, purchasing references, per-store balances, the
    most recent actual purchase cost and what is already on order — from the
    server, so nothing is copied or guessed in the browser.

    Read-only and non-mutating: creating the resulting purchase-order draft
    uses the existing ``purchase-orders/`` endpoint, so the procurement
    approval workflow is untouched and NO stock changes here.
    """

    permission_classes = [HasCapability]; required_capability = "procurement.manage"

    #: Orders whose lines still represent stock that has not arrived yet. Only
    #: these are counted as "on order"; a received or cancelled order is not
    #: outstanding demand.
    OPEN_STATUSES = (
        PurchaseOrder.Status.DRAFT, PurchaseOrder.Status.SUBMITTED, PurchaseOrder.Status.APPROVED,
        PurchaseOrder.Status.ORDERED, PurchaseOrder.Status.PARTIALLY_RECEIVED,
    )

    def get(self, request, pk):
        item = StockItem.objects.select_related("preferred_supplier").filter(pk=pk).first()
        if item is None: raise NotFound("Stock item not found.")
        balances = list(
            StockBalance.objects.filter(item=item).select_related("location").order_by("location__name", "location__pk")
        )
        rows = [
            {
                "location_id": row.location_id, "location_code": row.location.code,
                "location_name": row.location.name, "quantity_on_hand": row.quantity_on_hand,
                "reorder_level": item.reorder_level,
                "needs_reorder": row.quantity_on_hand <= item.reorder_level,
            }
            for row in balances
        ]
        total_on_hand = sum((Decimal(row.quantity_on_hand) for row in balances), Decimal("0.0000"))
        # The dialog's default delivery store: the store already holding this
        # item, else the first store holding anything (both are real rows).
        default_location = None
        if balances:
            default_location = sorted(balances, key=lambda row: (-Decimal(row.quantity_on_hand), row.location.name))[0].location_id
        last_line = (
            GoodsReceiptLine.objects.filter(item=item)
            .select_related("goods_receipt__supplier")
            .order_by("-goods_receipt__received_on", "-pk")
            .first()
        )
        last_receipt = None
        if last_line is not None:
            last_receipt = {
                "quantity_received": str(last_line.quantity_received),
                "unit_cost": str(last_line.unit_cost),
                "received_on": last_line.goods_receipt.received_on.isoformat(),
                "supplier_name": (last_line.goods_receipt.supplier.name if last_line.goods_receipt.supplier_id else ""),
            }
        outstanding = (
            PurchaseOrderLine.objects.filter(item=item, purchase_order__status__in=self.OPEN_STATUSES)
            .annotate(remaining=F("quantity_ordered") - F("quantity_received"))
            .aggregate(total=Sum("remaining"))["total"]
        ) or Decimal("0.0000")
        payload = {
            "item": item,
            "balances": rows,
            "total_on_hand": total_on_hand,
            "default_location_id": default_location,
            "last_receipt": last_receipt,
            "open_purchase_order_quantity": outstanding,
        }
        return success_response(ReorderContextSerializer(payload).data)


@extend_schema(tags=["Admin · Procurement"], summary="List or create purchase orders")
class PurchaseOrderListCreateView(APIView):
    permission_classes = [HasCapability]; required_capability = "procurement.manage"
    def get(self, request):
        # Totals and progress are computed from lines/payments for every row;
        # prefetching keeps the page at a fixed number of queries.
        queryset=(PurchaseOrder.objects.select_related("supplier", "delivery_location", "requested_by", "approved_by", "paid_by")
                  .annotate(line_count=Count("lines")).prefetch_related("lines", "payments").order_by("-created_at", "-pk"))
        if status_value:=request.query_params.get("status"): queryset=queryset.filter(status=status_value)
        if supplier_id:=request.query_params.get("supplier_id"): queryset=queryset.filter(supplier_id=supplier_id)
        return _page(self, request, queryset, PurchaseOrderListSerializer)
    def post(self, request):
        serializer=PurchaseOrderCreateSerializer(data=request.data); serializer.is_valid(raise_exception=True); data=serializer.validated_data
        supplier=_po_supplier(data["supplier_id"])
        location=_po_location(data["delivery_location_id"])
        key=scoped_key(prefix="purchase-order", scope=f"staff:{request.user.pk}", raw_key=data.get("idempotency_key"))
        po, created=create_purchase_order(supplier=supplier, delivery_location=location, lines=data["lines"], requested_by=request.user,
                                          expected_on=data.get("expected_on"), notes=data.get("notes", ""), supplier_reference=data.get("supplier_reference", ""), idempotency_key=key)
        if created: log_action(actor=request.user, action="PURCHASE_ORDER_CREATED", instance=po, request=request, metadata={"reference": po.reference})
        return success_response(PurchaseOrderDetailSerializer(_po_or_404(po.reference, detail=True)).data,
                                message="Purchase order created." if created else "Existing purchase order returned.", status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@extend_schema(tags=["Admin · Procurement"], summary="Read or edit a purchase order and its lines")
class PurchaseOrderDetailView(APIView):
    permission_classes = [HasCapability]; required_capability = "procurement.manage"

    def get(self, request, reference):
        return success_response(PurchaseOrderDetailSerializer(_po_or_404(reference, detail=True)).data)

    def patch(self, request, reference):
        """Edit an order only while it is still DRAFT or SUBMITTED.

        The service enforces the APPROVED boundary; the dashboard removes the
        Edit action at the same point so the two can never disagree.
        """
        po = _po_or_404(reference)
        serializer = PurchaseOrderUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)

        supplier = None
        if "supplier_id" in data:
            supplier = _po_supplier(data.pop("supplier_id"))
        location = None
        if "delivery_location_id" in data:
            location = _po_location(data.pop("delivery_location_id"))
        lines = data.pop("lines", None)
        changes = dict(data)
        if supplier is not None:
            changes["supplier"] = supplier
        if location is not None:
            changes["delivery_location"] = location

        po = update_purchase_order(purchase_order=po, actor=request.user, changes=changes, lines=lines)
        log_action(
            actor=request.user, action="PURCHASE_ORDER_UPDATED", instance=po, request=request,
            metadata={"reference": po.reference, "status": po.status, "lines_replaced": lines is not None},
        )
        return success_response(
            PurchaseOrderDetailSerializer(_po_or_404(po.reference, detail=True)).data,
            message="Purchase order updated.",
        )


class PurchaseOrderSubmitView(APIView):
    permission_classes = [HasCapability]; required_capability = "procurement.manage"
    def post(self, request, reference):
        before=_po_or_404(reference)
        po=submit_purchase_order(purchase_order=before, actor=request.user)
        if before.status != po.status:
            log_action(actor=request.user, action="PURCHASE_ORDER_SUBMITTED", instance=po, request=request,
                       metadata={"reference": po.reference, "from_status": before.status, "to_status": po.status})
        return success_response(PurchaseOrderDetailSerializer(_po_or_404(po.reference, detail=True)).data, message="Purchase order submitted.")


@extend_schema(tags=["Admin · Procurement"], summary="Reject a submitted purchase order (returns it to draft with a reason)")
class PurchaseOrderRejectView(APIView):
    """The approver's refusal. The order goes back to DRAFT for its requester to
    correct and resubmit, or cancel; the reason is kept on the order and in the
    audit log. Same capability as approval."""

    permission_classes = [HasCapability]; required_capability = "procurement.approve"

    def post(self, request, reference):
        serializer = PurchaseOrderDecisionSerializer(data=request.data); serializer.is_valid(raise_exception=True)
        before = _po_or_404(reference)
        po = reject_purchase_order(purchase_order=before, actor=request.user, reason=serializer.validated_data["reason"])
        metadata = {"reference": po.reference, "reason": serializer.validated_data["reason"], "to_status": po.status}
        metadata.update(approval_decision_metadata(
            category=ApprovalCategory.PURCHASE_ORDER, reference=po.reference,
            initiated_by=before.requested_by, decided_by=request.user,
            previous_status=before.status, new_status=po.status,
            note=serializer.validated_data["reason"],
        ))
        log_action(actor=request.user, action="PURCHASE_ORDER_REJECTED", instance=po, request=request, metadata=metadata)
        return success_response(PurchaseOrderDetailSerializer(_po_or_404(po.reference, detail=True)).data,
                                message="Purchase order rejected and returned to draft.")


@extend_schema(tags=["Admin · Procurement"], summary="Cancel an unapproved purchase order (kept, never deleted)")
class PurchaseOrderCancelView(APIView):
    permission_classes = [HasCapability]; required_capability = "procurement.manage"

    def post(self, request, reference):
        serializer = PurchaseOrderDecisionSerializer(data=request.data); serializer.is_valid(raise_exception=True)
        before = _po_or_404(reference)
        po = cancel_purchase_order(purchase_order=before, actor=request.user, reason=serializer.validated_data["reason"])
        if before.status != po.status:
            log_action(actor=request.user, action="PURCHASE_ORDER_CANCELLED", instance=po, request=request,
                       metadata={"reference": po.reference, "reason": serializer.validated_data["reason"], "from_status": before.status})
        return success_response(PurchaseOrderDetailSerializer(_po_or_404(po.reference, detail=True)).data,
                                message="Purchase order cancelled." if before.status != po.status else "Purchase order was already cancelled.")


class PurchaseOrderApproveView(APIView):
    permission_classes = [HasCapability]; required_capability = "procurement.approve"
    # Approval accepts the optional invoice/payment receipt in the same action.
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def post(self, request, reference):
        before = _po_or_404(reference)
        po = approve_purchase_order(
            purchase_order=before, actor=request.user,
            receipt_file=request.FILES.get("approval_receipt"),
            payment_reference=(request.data.get("payment_reference") or "").strip()[:160],
        )
        metadata = {
            "reference": po.reference,
            "payment_reference": po.payment_reference,
            "has_receipt": bool(po.approval_receipt),
        }
        metadata.update(approval_decision_metadata(
            category=ApprovalCategory.PURCHASE_ORDER, reference=po.reference,
            initiated_by=before.requested_by, decided_by=request.user,
            previous_status=before.status, new_status=po.status,
        ))
        log_action(actor=request.user, action="PURCHASE_ORDER_APPROVED", instance=po, request=request, metadata=metadata)
        return success_response(PurchaseOrderDetailSerializer(_po_or_404(po.reference, detail=True)).data, message="Purchase order approved.")


class PurchaseOrderReceiptUploadView(APIView):
    """Attach or replace the supplier invoice/payment receipt after approval."""

    permission_classes = [HasCapability]; required_capability = "procurement.approve"
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, reference):
        upload = request.FILES.get("approval_receipt") or request.FILES.get("receipt")
        payment_reference = request.data.get("payment_reference")
        if upload is None and payment_reference is None:
            raise ValidationError({"approval_receipt": "Attach a receipt/invoice file or enter a payment reference."})
        po = attach_purchase_order_receipt(
            purchase_order=_po_or_404(reference), actor=request.user,
            upload=upload, payment_reference=payment_reference,
        )
        log_action(
            actor=request.user, action="PURCHASE_ORDER_RECEIPT_ATTACHED", instance=po, request=request,
            metadata={"reference": po.reference, "has_receipt": bool(po.approval_receipt)},
        )
        return success_response(
            PurchaseOrderDetailSerializer(_po_or_404(po.reference, detail=True)).data,
            message="Purchase-order receipt saved.",
        )


class PurchaseOrderOrderedView(APIView):
    permission_classes = [HasCapability]; required_capability = "procurement.manage"
    def post(self, request, reference):
        before=_po_or_404(reference)
        po=mark_purchase_order_ordered(purchase_order=before, actor=request.user)
        if before.status != po.status:
            log_action(actor=request.user, action="PURCHASE_ORDER_ORDERED", instance=po, request=request,
                       metadata={"reference": po.reference, "from_status": before.status})
        return success_response(PurchaseOrderDetailSerializer(_po_or_404(po.reference, detail=True)).data, message="Purchase order marked ordered.")


@extend_schema(
    tags=["Admin · Procurement"],
    summary="Record money paid to the supplier, with receipt or invoice evidence",
)
class PurchaseOrderPayView(APIView):
    """Append a real payment to an approved order.

    The order's approval receipt only proves what was filed at
    approval; this endpoint is the money-out itself — amount, how it
    was paid, the bank/cheque reference, the date, and the supplier
    invoice or payment slip as evidence. The order moves to PAID
    once the payments cover its total.
    """

    permission_classes = [HasCapability]; required_capability = "procurement.approve"
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def post(self, request, reference):
        serializer = PurchaseOrderPaymentInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        po = _po_or_404(reference)
        payment = record_purchase_order_payment(
            purchase_order=po, actor=request.user,
            method=data["method"],
            amount=data.get("amount"),
            reference=data.get("reference", ""),
            paid_on=data.get("paid_on"),
            evidence_file=request.FILES.get("evidence_file") or request.FILES.get("receipt"),
            notes=data.get("notes", ""),
            accounting_settlement_reference=data.get("accounting_settlement_reference", ""),
        )
        po = _po_or_404(po.reference, detail=True)
        log_action(
            actor=request.user, action="SUPPLIER_PAYMENT_RECORDED", instance=po, request=request,
            metadata={
                "reference": po.reference, "payment_id": payment.pk,
                "amount": str(payment.amount), "method": payment.method,
                "payment_reference": payment.reference,
                "accounting_settlement_reference": payment.accounting_settlement_reference,
                "has_evidence": bool(payment.evidence_file),
            },
        )
        return success_response(
            PurchaseOrderDetailSerializer(po).data,
            message="Supplier payment recorded."
            if po.status != PurchaseOrder.Status.PAID
            else "Supplier payment recorded; the purchase order is fully paid.",
        )


class GoodsReceiptCreateView(StockRecordingMixin, APIView):
    permission_classes = [HasCapability]; required_capability = "procurement.manage"
    def post(self, request, reference):
        serializer=GoodsReceiptCreateSerializer(data=request.data); serializer.is_valid(raise_exception=True); data=serializer.validated_data
        po=_po_or_404(reference)
        key=scoped_key(prefix="goods-receipt", scope=f"staff:{request.user.pk}:{po.reference}", raw_key=data["idempotency_key"])
        receipt, created=receive_goods(purchase_order=po, receipt_lines=data["lines"], actor=request.user, source_key=key,
                                       received_on=data.get("received_on"), supplier_delivery_reference=data.get("supplier_delivery_reference", ""), notes=data.get("notes", ""))
        receipt=GoodsReceipt.objects.select_related("location", "supplier").prefetch_related("lines__item", "lines__stock_movement").get(pk=receipt.pk)
        if created: log_action(actor=request.user, action="GOODS_RECEIPT_POSTED", instance=receipt, request=request, metadata={"reference": receipt.reference, "purchase_order": po.reference})
        return success_response(GoodsReceiptSerializer(receipt).data, message="Goods receipt posted." if created else "Existing goods receipt returned.", status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


def _accounting_po_queryset():
    return (
        PurchaseOrder.objects.filter(status__in=ACCOUNTING_VISIBLE_STATUSES)
        .select_related("supplier", "delivery_location", "requested_by", "approved_by", "paid_by")
        .annotate(line_count=Count("lines"))
        .prefetch_related(
            "lines__item", "payments__evidence_uploaded_by",
            "goods_receipts__lines", "goods_receipts__received_by",
        )
    )


class _AccountingHandoffAccess:
    """Who may READ the procurement hand-off: accounting and oversight roles.

    ``expense.manage`` alone is deliberately not enough — the current matrix
    also grants it to cashiers and waiters. ``reports.financial.view`` covers
    ACCOUNTANT/ACCOUNTS_MANAGER and management; approvers are included so the
    two sides of the approval see the same record. Read-only: no write method
    exists on these views.
    """

    permission_classes = [HasCapability]
    required_capabilities = ("reports.financial.view", "expense.approve", "procurement.approve")
    require_any_capability = True


@extend_schema(tags=["Admin · Procurement"], summary="Accounting hand-off: submitted purchase orders (read-only)")
class PurchaseOrderAccountingListView(_AccountingHandoffAccess, APIView):
    """Purchase orders from submission onwards, with totals, receipt and payment
    progress, so Accounting can verify an order and raise the supplier payable
    through the existing Expenses workflow. Drafts are never listed."""

    def get(self, request):
        queryset = _accounting_po_queryset().order_by("-created_at", "-pk")
        if status_value := request.query_params.get("status"):
            if status_value not in ACCOUNTING_VISIBLE_STATUSES:
                raise ValidationError({"status": "Choose a submitted, approved, ordered, received, paid or cancelled status."})
            queryset = queryset.filter(status=status_value)
        if supplier_id := request.query_params.get("supplier_id"):
            queryset = queryset.filter(supplier_id=supplier_id)
        if search := (request.query_params.get("search") or "").strip():
            queryset = queryset.filter(
                Q(reference__icontains=search) | Q(supplier__name__icontains=search) | Q(supplier_reference__icontains=search)
            )
        return _page(self, request, queryset, PurchaseOrderAccountingSerializer)


@extend_schema(tags=["Admin · Procurement"], summary="Accounting hand-off: one submitted purchase order (read-only)")
class PurchaseOrderAccountingDetailView(_AccountingHandoffAccess, APIView):
    def get(self, request, reference):
        po = _accounting_po_queryset().filter(reference=reference).first()
        if po is None:
            raise NotFound("Purchase order not found, or it has not been submitted yet.")
        return success_response(PurchaseOrderAccountingSerializer(po).data)


@extend_schema(
    tags=["Admin · Procurement"],
    summary="Accounting hand-off: record the verified supplier purchase-order reference",
)
class PurchaseOrderSupplierReferenceView(_AccountingHandoffAccess, APIView):
    """Record (or correct) the supplier's own reference for this order.

    ``PurchaseOrderUpdateSerializer`` can only set ``supplier_reference``
    while the order is a DRAFT or SUBMITTED — by the time the order reaches
    Accounting it is immutable there, so the verified supplier reference
    (the number the supplier's invoice or confirmation carries) had nowhere
    to be recorded. This is that place: same hand-off access as reading the
    panel, an audit entry for every change, and no other field is touched.
    """

    serializer_class = SupplierReferenceInputSerializer

    def post(self, request, reference):
        po = _accounting_po_queryset().filter(reference=reference).first()
        if po is None:
            raise NotFound("Purchase order not found, or it has not been submitted yet.")
        serializer = SupplierReferenceInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_reference = serializer.validated_data["supplier_reference"]
        before = po.supplier_reference
        if new_reference != before:
            po.supplier_reference = new_reference
            po.save(update_fields=["supplier_reference", "updated_at"])
            log_action(
                actor=request.user, action="PURCHASE_ORDER_SUPPLIER_REFERENCE_SET",
                instance=po, request=request,
                metadata={
                    "reference": po.reference,
                    "supplier_reference_from": before,
                    "supplier_reference_to": new_reference,
                },
            )
        return success_response(
            PurchaseOrderAccountingSerializer(po).data,
            message="Supplier reference updated.",
        )


def _bool_param(request, name):
    """Tri-state boolean query parameter: absent -> None, "true"/"false" -> bool."""
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return None
    if raw.lower() in {"true", "1", "yes"}:
        return True
    if raw.lower() in {"false", "0", "no"}:
        return False
    raise ValidationError({name: "Use true or false."})


def _decimal_param(request, name):
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return None
    try:
        return Decimal(raw)
    except (InvalidOperation, TypeError) as exc:
        raise ValidationError({name: "Use a decimal number."}) from exc


@extend_schema(
    tags=["Admin · Inventory"],
    summary="Product profitability and stock valuation projection",
    description=(
        "A read-only, clearly-labelled forward projection built from the immutable "
        "stock ledger, the goods-receipt cost history and the active recipes. It "
        "posts nothing and never alters stored amounts. Fields that cannot be "
        "derived (no cost basis, or no active recipe) are returned as null."
    ),
)
class ProductProfitabilityView(APIView):
    """Searchable, sortable, paginated product profitability/valuation projection."""

    permission_classes = [HasCapability]
    required_capabilities = ("inventory.manage", "reports.financial.view")
    require_any_capability = True

    def get(self, request):
        sort = request.query_params.get("sort") or "sku"
        if sort not in SORT_KEYS:
            raise ValidationError({"sort": f"Use one of: {', '.join(SORT_KEYS)}."})
        direction = (request.query_params.get("direction") or "asc").lower()
        if direction not in {"asc", "desc"}:
            raise ValidationError({"direction": "Use asc or desc."})

        location_id = request.query_params.get("location_id") or None
        if location_id is not None:
            try:
                location_id = int(location_id)
            except (TypeError, ValueError) as exc:
                raise ValidationError({"location_id": "Use a numeric location id."}) from exc
        supplier_id = request.query_params.get("supplier_id") or None
        if supplier_id is not None:
            try:
                supplier_id = int(supplier_id)
            except (TypeError, ValueError) as exc:
                raise ValidationError({"supplier_id": "Use a numeric supplier id."}) from exc

        rows = product_profitability_projection(
            search=(request.query_params.get("search") or "").strip(),
            location_id=location_id,
            department=(request.query_params.get("department") or "").strip(),
            supplier_id=supplier_id,
            category=(request.query_params.get("category") or "").strip(),
            low_stock_only=bool(_bool_param(request, "low_stock")),
            sellable=_bool_param(request, "sellable"),
            min_margin=_decimal_param(request, "min_margin"),
        )
        rows = sort_projection(rows, sort=sort, direction=direction)
        summary = projection_summary(rows)

        paginator = StandardPagination()
        page = paginator.paginate_queryset(rows, request, view=self)
        response = paginator.get_paginated_response(ProductProfitabilityRowSerializer(page, many=True).data)
        # The projection is a projection: say so in the payload so a consumer can
        # never mistake the figures for posted accounting balances.
        response.data["summary"] = ProductProfitabilitySummarySerializer(summary).data
        response.data["projection"] = summary["projection"]
        return response


@extend_schema(tags=["Admin · Inventory"], summary="Current stock valuation and printable PDF report")
class StockValuationReportView(APIView):
    """Read-only ledger/balance valuation, optionally emitted as a PDF."""
    permission_classes = [HasCapability]
    required_capabilities = ("inventory.manage", "reports.financial.view")
    require_any_capability = True

    def get(self, request):
        category = (request.query_params.get("category") or "ALL").strip().upper()
        try:
            report = build_stock_valuation(category)
        except ValueError as exc:
            raise ValidationError({"category": str(exc)}) from exc
        if (request.query_params.get("export") or "json").strip().lower() != "pdf":
            return success_response(report, message="Stock valuation calculated from current balances; no stock was changed.")

        try:
            from reportlab.lib import colors
            from reportlab.lib.enums import TA_CENTER, TA_RIGHT
            from reportlab.lib.pagesizes import A4, landscape
            from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
            from reportlab.lib.units import mm
            from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
        except ImportError as exc:  # production dependency is declared; fail explicitly if omitted
            raise ValidationError({"format": "PDF export is unavailable because the reportlab dependency is not installed."}) from exc

        output = BytesIO()
        doc = SimpleDocTemplate(output, pagesize=landscape(A4), rightMargin=10*mm, leftMargin=10*mm,
                                topMargin=12*mm, bottomMargin=14*mm, title="J-ONE Hotel Stock Valuation")
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle("HotelReportTitle", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=15, leading=18, alignment=TA_CENTER, textColor=colors.HexColor("#17324d"))
        small = ParagraphStyle("ReportSmall", parent=styles["Normal"], fontSize=8, leading=10)
        story = [Paragraph("J-ONE Hotel &amp; Suites", title_style),
                 Paragraph("Stock Valuation Report — " + category.replace("_", " "), styles["Heading2"]),
                 Paragraph("Generated " + timezone.localtime().strftime("%d %b %Y, %H:%M %Z") + " · Currency: NGN · Values are expected projections, not realized profit.", small),
                 Spacer(1, 5*mm)]
        data = [["Item / SKU", "Category", "Qty", "Unit", "Unit cost", "Total cost", "Unit selling", "Expected sales", "Expected gross profit"]]
        def fmt(value):
            return "—" if value is None else "₦" + format(Decimal(value), ",.2f")
        for row in report["rows"]:
            data.append([
                Paragraph(f"{row['item_name']}<br/><font size='7'>{row['sku']} · {row['location_code']}</font>", small),
                row["stock_category"], format(Decimal(row["quantity"]), ",.4f").rstrip("0").rstrip("."),
                row["unit"] + " " + row["item_currency"], fmt(row["unit_cost_price"]), fmt(row["total_cost_value"]),
                fmt(row["unit_selling_price"]), fmt(row["total_expected_selling_value"]), fmt(row["expected_gross_profit"]),
            ])
        if len(data) == 1:
            data.append(["No stock balances found for this category.", "", "", "", "", "", "", "", ""])
        widths = [45*mm, 22*mm, 18*mm, 18*mm, 24*mm, 26*mm, 25*mm, 29*mm, 30*mm]
        table = Table(data, colWidths=widths, repeatRows=1, hAlign="LEFT")
        table.setStyle(TableStyle([
            ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#17324d")),
            ("TEXTCOLOR", (0,0), (-1,0), colors.white), ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
            ("FONTSIZE", (0,0), (-1,-1), 7), ("LEADING", (0,0), (-1,-1), 9),
            ("ALIGN", (2,1), (-1,-1), "RIGHT"), ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
            ("GRID", (0,0), (-1,-1), .25, colors.HexColor("#cbd5e1")),
            ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#f4f7fa")]),
            ("LEFTPADDING", (0,0), (-1,-1), 4), ("RIGHTPADDING", (0,0), (-1,-1), 4),
            ("TOPPADDING", (0,0), (-1,-1), 4), ("BOTTOMPADDING", (0,0), (-1,-1), 4),
        ]))
        story.append(table)
        story.append(Spacer(1, 5*mm))
        grand = report["grand_totals"]
        for subtotal_category, subtotal in report["category_totals"].items():
            if subtotal["item_count"]:
                story.append(Paragraph(
                    f"<b>{subtotal_category} subtotal — cost {fmt(subtotal['cost_value'])} · "
                    f"expected selling value {fmt(subtotal['expected_selling_value'])} · "
                    f"expected gross profit {fmt(subtotal['expected_gross_profit'])}</b>", small
                ))
        if grand["totals_are_partial"]:
            story.append(Paragraph(f"Incomplete valuation: {grand['missing_cost_count']} row(s) have no cost basis and {grand['missing_selling_price_count']} row(s) have no selling price. Displayed totals include known amounts only; missing prices were not estimated.", small))
        for label, key in (("GRAND TOTAL COST VALUE", "cost_value"),
                           ("GRAND TOTAL EXPECTED SELLING VALUE", "expected_selling_value"),
                           ("GRAND TOTAL EXPECTED GROSS PROFIT", "expected_gross_profit")):
            story.append(Paragraph(f"<b>{label}: {fmt(grand[key])}</b>", styles["Heading3"]))
        if grand["negative_quantity_count"]:
            story.append(Paragraph(f"Integrity warning: {grand['negative_quantity_count']} row(s) have negative current stock and are shown without clipping.", small))
        if grand.get("unsupported_currency_count"):
            story.append(Paragraph(f"Currency warning: {grand['unsupported_currency_count']} row(s) are not NGN and are not included in NGN valuation totals; no exchange rate was assumed.", small))
        def footer(canvas, doc_obj):
            canvas.saveState(); canvas.setFont("Helvetica", 8)
            canvas.drawRightString(landscape(A4)[0] - 10*mm, 7*mm, f"Page {doc_obj.page}")
            canvas.restoreState()
        doc.build(story, onFirstPage=footer, onLaterPages=footer)
        response = HttpResponse(output.getvalue(), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="j-one-stock-valuation-{category.lower()}.pdf"'
        return response


@extend_schema(tags=["Admin · Inventory"], summary="Filter options for the profitability projection")
class ProductProfitabilityFiltersView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("inventory.manage", "reports.financial.view")
    require_any_capability = True

    def get(self, request):
        return success_response(projection_filter_choices())


@extend_schema(tags=["Admin · Inventory"], summary="Read-only inventory settings (commencement date)")
class InventorySettingsView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("inventory.manage", "bar_store.view")
    require_any_capability = True

    def get(self, request):
        from apps.hotel.models import HotelSettings

        settings_obj = HotelSettings.get_settings()
        return success_response({
            "opening_stock_commencement_date": (
                settings_obj.opening_stock_commencement_date.isoformat()
                if settings_obj.opening_stock_commencement_date else None
            ),
            "timezone": getattr(__import__("django.conf", fromlist=["settings"]).settings, "TIME_ZONE", "Africa/Lagos"),
        })


@extend_schema(tags=["Admin · Inventory"], summary="List or create configurable stock categories")
class StockCategoryListCreateView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("inventory.manage", "bar_store.view")
    require_any_capability = True

    def get(self, request):
        qs = StockCategory.objects.all()
        if request.query_params.get("active") == "true":
            qs = qs.filter(is_active=True)
        if area := str(request.query_params.get("service_area") or "").strip().upper():
            qs = qs.filter(service_area=area)
        qs = qs.order_by("sort_order", "name", "pk")
        return success_response(StockCategorySerializer(qs, many=True).data)

    def post(self, request):
        from apps.accounts.capabilities import has_capability
        from rest_framework.exceptions import PermissionDenied

        if not has_capability(request.user, "inventory.manage"):
            raise PermissionDenied("You do not have permission to manage stock categories.")
        serializer = StockCategorySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        category = serializer.save()
        log_action(
            actor=request.user, action="inventory.category.created", instance=category, request=request,
            summary=f"Created stock category {category.name} (order {category.sort_order})",
            changes={"name": category.name, "sort_order": category.sort_order, "service_area": category.service_area},
        )
        return success_response(
            StockCategorySerializer(category).data,
            message="Stock category created.",
            status=status.HTTP_201_CREATED,
        )


@extend_schema(tags=["Admin · Inventory"], summary="Update a configurable stock category")
class StockCategoryDetailView(APIView):
    permission_classes = [HasCapability]
    required_capability = "inventory.manage"

    def get(self, request, pk):
        category = StockCategory.objects.filter(pk=pk).first()
        if category is None:
            raise NotFound("Stock category not found.")
        return success_response(StockCategorySerializer(category).data)

    def patch(self, request, pk):
        category = StockCategory.objects.filter(pk=pk).first()
        if category is None:
            raise NotFound("Stock category not found.")
        serializer = StockCategorySerializer(category, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        updated = serializer.save()
        log_action(
            actor=request.user, action="inventory.category.updated", instance=updated, request=request,
            summary=f"Updated stock category {updated.name} (order {updated.sort_order})",
            changes={"name": updated.name, "sort_order": updated.sort_order, "is_active": updated.is_active},
        )
        return success_response(StockCategorySerializer(updated).data, message="Stock category updated.")


@extend_schema(tags=["Admin · Inventory"], summary="Persist custom display order for stock categories")
class StockCategoryReorderView(APIView):
    permission_classes = [HasCapability]
    required_capability = "inventory.manage"

    @transaction.atomic
    def post(self, request):
        serializer = StockCategoryReorderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ordered_ids = serializer.validated_data["ordered_ids"]
        unique_ids = list(dict.fromkeys(ordered_ids))
        existing = {row.pk: row for row in StockCategory.objects.select_for_update().filter(pk__in=unique_ids)}
        missing = [pk for pk in unique_ids if pk not in existing]
        if missing:
            raise ValidationError({"ordered_ids": f"Unknown category id(s): {missing}."})
        for idx, pk in enumerate(unique_ids, start=1):
            cat = existing[pk]
            if cat.sort_order != idx:
                cat.sort_order = idx
                cat.save(update_fields=["sort_order", "updated_at"])
        # Push any categories not listed strictly after the explicitly ordered set.
        remaining = list(StockCategory.objects.select_for_update().exclude(pk__in=unique_ids).order_by("sort_order", "name", "pk"))
        offset = len(unique_ids) + 1
        for i, cat in enumerate(remaining):
            new_order = offset + i
            if cat.sort_order != new_order:
                cat.sort_order = new_order
                cat.save(update_fields=["sort_order", "updated_at"])
        log_action(
            actor=request.user, action="inventory.categories.reordered", request=request,
            summary=f"Reordered {len(unique_ids)} stock categories",
            changes={"ordered_ids": unique_ids},
        )
        ordered = StockCategory.objects.all().order_by("sort_order", "name", "pk")
        return success_response(StockCategorySerializer(ordered, many=True).data, message="Category order saved.")

