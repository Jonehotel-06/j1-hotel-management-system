"""Django-admin fallback for inventory, procurement, and the stock ledger.

The staff dashboard is the primary interface; this registration exists so an
administrator can inspect and correct reference data without shell access.
The ledger itself (movements, receipt lines, count events) is append-only, so
those models are registered read-only: editing them in the admin would either
be rejected by the model or, worse, rewrite stock history.
"""
from django.contrib import admin

from .models import (
    BarStoreClosingLine,
    BarStoreComplementary,
    BarStoreDamage,
    BarStoreOpeningLine,
    BarStoreReconciliation,
    BarStoreSession,
    GoodsReceipt,
    GoodsReceiptLine,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseOrderPayment,
    StockBalance,
    StockCategory,
    StockConsumptionRequest,
    StockConsumptionRequestEvent,
    StockCount,
    StockCountEvent,
    StockCountLine,
    StockItem,
    StockLocation,
    StockMovement,
    StockRecipe,
    StockRecipeLine,
    StockUnit,
    Supplier,
)


class ReadOnlyAdmin(admin.ModelAdmin):
    """Inspect-only registration for append-only/derived records."""

    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StockLocation)
class StockLocationAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("code", "name")


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ("name", "reference", "status", "phone", "email")
    list_filter = ("status",)
    search_fields = ("name", "reference", "email", "phone", "tax_reference")


class StockRecipeLineInline(admin.TabularInline):
    model = StockRecipeLine
    extra = 0
    autocomplete_fields = ()


@admin.register(StockItem)
class StockItemAdmin(admin.ModelAdmin):
    list_display = (
        "sku", "name", "category", "item_type", "base_unit",
        "units_per_pack", "standard_cost", "reorder_level", "is_active",
    )
    list_filter = ("item_type", "is_active", "category")
    search_fields = ("sku", "name", "category")
    autocomplete_fields = ()


@admin.register(StockBalance)
class StockBalanceAdmin(ReadOnlyAdmin):
    list_display = ("item", "location", "quantity_on_hand", "last_movement_at")
    list_filter = ("location",)
    search_fields = ("item__sku", "item__name")


@admin.register(StockMovement)
class StockMovementAdmin(ReadOnlyAdmin):
    list_display = (
        "reference", "item", "location", "type", "quantity_delta",
        "unit_cost", "department", "recipient", "occurred_at",
    )
    list_filter = ("type", "location", "department")
    search_fields = ("reference", "source_reference", "item__sku", "item__name")
    date_hierarchy = "occurred_at"


class PurchaseOrderLineInline(admin.TabularInline):
    model = PurchaseOrderLine
    extra = 0
    readonly_fields = ("item_sku", "item_name")


class PurchaseOrderPaymentInline(admin.TabularInline):
    model = PurchaseOrderPayment
    extra = 0
    readonly_fields = ("amount", "method", "reference", "paid_on", "evidence_file", "notes")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(PurchaseOrder)
class PurchaseOrderAdmin(admin.ModelAdmin):
    list_display = (
        "reference", "supplier", "delivery_location", "status",
        "approved_by", "expected_on", "created_at",
    )
    list_filter = ("status", "delivery_location")
    search_fields = ("reference", "supplier__name", "supplier_reference")
    date_hierarchy = "created_at"
    inlines = [PurchaseOrderLineInline, PurchaseOrderPaymentInline]
    readonly_fields = ("approved_at", "ordered_at", "approval_receipt_uploaded_at", "paid_at", "paid_by")


class GoodsReceiptLineInline(admin.TabularInline):
    model = GoodsReceiptLine
    extra = 0
    readonly_fields = ("item", "purchase_order_line", "quantity_received", "unit_cost", "stock_movement")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(GoodsReceipt)
class GoodsReceiptAdmin(ReadOnlyAdmin):
    list_display = ("reference", "purchase_order", "supplier", "location", "received_on", "received_by")
    list_filter = ("location",)
    search_fields = ("reference", "supplier_delivery_reference", "purchase_order__reference")
    date_hierarchy = "received_on"
    inlines = [GoodsReceiptLineInline]


@admin.register(StockRecipe)
class StockRecipeAdmin(admin.ModelAdmin):
    list_display = ("menu_item", "version", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("menu_item__name", "menu_item__sku")
    inlines = [StockRecipeLineInline]


@admin.register(StockConsumptionRequest)
class StockConsumptionRequestAdmin(ReadOnlyAdmin):
    list_display = ("reference", "pos_order", "status", "requested_at", "processed_at")
    list_filter = ("status",)


@admin.register(StockConsumptionRequestEvent)
class StockConsumptionRequestEventAdmin(ReadOnlyAdmin):
    list_display = ("request", "type", "created_at")
    list_filter = ("type",)


class StockCountLineInline(admin.TabularInline):
    model = StockCountLine
    extra = 0
    readonly_fields = ("item", "expected_quantity", "counted_quantity", "variance", "adjustment_movement")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(StockCount)
class StockCountAdmin(ReadOnlyAdmin):
    list_display = ("reference", "location", "status", "initiated_by", "submitted_at", "approved_at")
    list_filter = ("status", "location")
    inlines = [StockCountLineInline]


@admin.register(StockCountEvent)
class StockCountEventAdmin(ReadOnlyAdmin):
    list_display = ("stock_count", "type", "actor", "created_at")
    list_filter = ("type",)


@admin.register(StockCategory)
class StockCategoryAdmin(admin.ModelAdmin):
    list_display = ("sort_order", "name", "service_area", "is_active", "updated_at")
    list_display_links = ("name",)
    list_editable = ("sort_order", "is_active")
    list_filter = ("service_area", "is_active")
    search_fields = ("name", "description")
    ordering = ("sort_order", "name", "pk")


@admin.register(StockUnit)
class StockUnitAdmin(admin.ModelAdmin):
    list_display = ("code", "label", "description", "is_active")
    list_filter = ("is_active",)
    search_fields = ("code", "label", "description")


@admin.register(BarStoreSession)
class BarStoreSessionAdmin(ReadOnlyAdmin):
    list_display = ("reference", "location", "session_date", "status", "opened_at", "opened_by", "closed_at", "closed_by")
    list_filter = ("status", "location")
    search_fields = ("reference", "notes", "closing_notes")
    date_hierarchy = "session_date"


@admin.register(BarStoreOpeningLine)
class BarStoreOpeningLineAdmin(ReadOnlyAdmin):
    list_display = ("session", "item_name", "opening_quantity", "source", "source_reference")
    search_fields = ("item_name", "item_sku", "source_reference")


@admin.register(BarStoreClosingLine)
class BarStoreClosingLineAdmin(ReadOnlyAdmin):
    list_display = ("session", "item_name", "opening_quantity", "new_stock", "quantity_sold", "closing_quantity", "sales_amount")
    search_fields = ("item_name", "item_sku")


@admin.register(BarStoreComplementary)
class BarStoreComplementaryAdmin(ReadOnlyAdmin):
    list_display = ("reference", "session", "item_name", "quantity", "recipient", "approver_name", "occurred_at")
    search_fields = ("reference", "item_name", "recipient", "reason")


@admin.register(BarStoreDamage)
class BarStoreDamageAdmin(ReadOnlyAdmin):
    list_display = ("reference", "session", "item_name", "quantity", "category", "approver_name", "occurred_at")
    list_filter = ("category",)
    search_fields = ("reference", "item_name", "reason")


@admin.register(BarStoreReconciliation)
class BarStoreReconciliationAdmin(ReadOnlyAdmin):
    list_display = ("reference", "session", "item_name", "expected_quantity", "physical_quantity", "difference", "category", "occurred_at")
    list_filter = ("category",)
    search_fields = ("reference", "item_name", "reason")

