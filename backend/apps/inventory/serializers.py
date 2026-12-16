"""Bounded inventory/procurement API representations and command validation."""
import logging
from decimal import Decimal, ROUND_HALF_UP
import re

from django.db import models
from rest_framework import serializers

from apps.pos.models import MenuItem

from .models import (
    GoodsReceipt, GoodsReceiptLine, PurchaseOrder, PurchaseOrderLine, PurchaseOrderPayment,
    StockBalance, StockBalanceAdjustment, StockConsumptionRequest, StockCount, StockCountLine,
    StockDepartment, StockIssueBatch, StockItem, StockLocation, StockMovement, StockRecipe, StockRecipeLine,
    StockUnit, Supplier,
)
from .services.inventory_service import canonical_unit, is_container_unit, unit_label
from .services.stock_routing import location_role, movement_workflow

logger = logging.getLogger(__name__)


class EmptyAsNoneRelatedField(serializers.PrimaryKeyRelatedField):
    """An untouched select in an edit form posts "", which must mean "unchanged".

    The dashes edit dialog submits every field it rendered, so an optional
    relation that the user never touched arrives as an empty string rather than
    as a missing key. Treating it as ``None`` keeps the PATCH partial instead of
    answering "Invalid pk \"\" - object does not exist".
    """

    def to_internal_value(self, data):
        if isinstance(data, str) and data.strip() == "":
            return None
        return super().to_internal_value(data)


class EmptyAsNoneDecimalField(serializers.DecimalField):
    """An optional decimal posted as "" means "leave the stored value alone"."""

    def to_internal_value(self, data):
        if isinstance(data, str) and data.strip() == "":
            return None
        if data is None:
            return None
        return super().to_internal_value(data)


class InventoryMenuItemDirectorySerializer(serializers.Serializer):
    """Minimal active POS-menu projection for inventory-owned recipe setup."""

    id = serializers.IntegerField(read_only=True)
    sku = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    category_name = serializers.CharField(source="category.name", read_only=True)
    currency = serializers.CharField(read_only=True)


class StockLocationSerializer(serializers.ModelSerializer):
    effective_operational_role = serializers.SerializerMethodField()

    def get_effective_operational_role(self, obj):
        return location_role(obj)

    class Meta:
        model = StockLocation
        fields = ["id", "code", "name", "description", "is_active", "is_reception", "operational_role",
                  "effective_operational_role", "created_at", "updated_at"]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate(self, attrs):
        instance = self.instance
        active = attrs.get("is_active", getattr(instance, "is_active", True))
        reception = attrs.get("is_reception", getattr(instance, "is_reception", False))
        role = attrs.get("operational_role", getattr(instance, "operational_role", ""))
        if reception and role in (StockLocation.OperationalRole.MAIN, StockLocation.OperationalRole.KITCHEN):
            raise serializers.ValidationError({"is_reception": "A Main or Kitchen store cannot also be the Reception shelf."})
        if reception and not active:
            raise serializers.ValidationError({"is_reception": "An inactive location cannot be the configured Reception store."})
        return attrs

    def _single_reception_location(self, instance):
        if instance and instance.is_reception:
            StockLocation.objects.filter(is_reception=True).exclude(pk=instance.pk).update(is_reception=False)

    def create(self, validated_data):
        instance = super().create(validated_data)
        self._single_reception_location(instance)
        return instance

    def update(self, instance, validated_data):
        if "is_active" in validated_data and not validated_data["is_active"]:
            validated_data["is_reception"] = False
        instance = super().update(instance, validated_data)
        self._single_reception_location(instance)
        return instance


class StockUnitSerializer(serializers.ModelSerializer):
    """Configured measurement token; code is the value sent as ``base_unit``."""

    class Meta:
        model = StockUnit
        fields = ["id", "code", "label", "description", "is_active", "created_at", "updated_at"]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_code(self, value):
        token = str(value or "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9 ./_-]*", token):
            raise serializers.ValidationError("Use letters, numbers, spaces, dots, slashes, hyphens or underscores for a unit code.")
        if len(token) > 30:
            raise serializers.ValidationError("A unit code may be at most 30 characters.")
        clash = StockUnit.objects.filter(code__iexact=token).exclude(pk=getattr(self.instance, "pk", None)).first()
        if clash is not None:
            raise serializers.ValidationError(f"{clash.code} is already configured. Edit that unit instead of creating a duplicate.")
        return token

    def validate_label(self, value):
        label = str(value or "").strip()
        if not label and self.initial_data:
            return str(self.initial_data.get("code") or "").strip().upper()
        return label[:80]


class ProcurementLocationLookupSerializer(serializers.ModelSerializer):
    """Active delivery location, as the purchase-order form needs to pick one."""

    class Meta:
        model = StockLocation
        fields = ["id", "code", "name", "is_active"]
        read_only_fields = fields


class ProcurementItemLookupSerializer(serializers.ModelSerializer):
    """Purchase-side projection of an active stock item for purchase-order lines.

    Deliberately minimal: the unit and pack data the line needs to convert a
    pack quantity into base units, plus PURCHASE-cost references. No POS or
    selling-price field is exposed here — purchase cost and the customer-facing
    price stay separate.
    """

    preferred_supplier_name = serializers.CharField(source="preferred_supplier.name", read_only=True, allow_null=True)

    class Meta:
        model = StockItem
        fields = [
            "id", "sku", "name", "category", "barcode", "item_type", "base_unit", "base_unit_label",
            "units_per_pack", "pack_price", "standard_cost", "currency", "reorder_level",
            "preferred_supplier", "preferred_supplier_name", "is_active",
        ]
        read_only_fields = fields

    base_unit_label = serializers.SerializerMethodField()

    def get_base_unit_label(self, obj):
        return unit_label(obj.base_unit)


class SupplierSerializer(serializers.ModelSerializer):
    class Meta:
        model = Supplier
        fields = [
            "id", "reference", "name", "status", "contact_name", "email", "phone", "address",
            "payment_terms", "tax_reference", "notes", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "reference", "created_at", "updated_at"]


class StockItemSerializer(serializers.ModelSerializer):
    preferred_supplier_name = serializers.CharField(source="preferred_supplier.name", read_only=True, allow_null=True)
    # What one pack/bag costs at the per-piece standard cost; display-only.
    pack_cost = serializers.SerializerMethodField()
    # How the item is used (sellable product / recipe ingredient / operational
    # consumable / reusable asset). The label is additive so a screen never has
    # to reproduce the choice list.
    item_type_label = serializers.CharField(source="get_item_type_display", read_only=True)
    stock_consumption_mode_label = serializers.CharField(
        source="get_stock_consumption_mode_display", read_only=True
    )
    # The unit the balance is counted in, spelled out for humans ("Kilograms
    # (kg)"). Additive and read-only: the stored token is unchanged, and no
    # screen has to keep its own copy of the label table.
    base_unit_label = serializers.SerializerMethodField()
    #: True when the item declares how many base units one pack/carton/crate
    #: holds, i.e. when a container quantity can be converted exactly.
    pack_conversion_available = serializers.SerializerMethodField()
    # Explicit direct-sale configuration: which POS menu item this stocked
    # product is sold as, how many base units one menu unit consumes, and which
    # store it is drawn from. Empty means "deduct only through a recipe".
    direct_sale_menu_item = EmptyAsNoneRelatedField(
        queryset=MenuItem.objects.all(), required=False, allow_null=True
    )
    direct_sale_menu_item_name = serializers.CharField(
        source="direct_sale_menu_item.name", read_only=True, allow_null=True
    )
    direct_sale_menu_item_sku = serializers.CharField(
        source="direct_sale_menu_item.sku", read_only=True, allow_null=True
    )
    direct_sale_quantity = EmptyAsNoneDecimalField(
        max_digits=14, decimal_places=4, min_value=Decimal("0.0001"), required=False, allow_null=True
    )
    direct_sale_location = EmptyAsNoneRelatedField(
        queryset=StockLocation.objects.all(), required=False, allow_null=True
    )
    direct_sale_location_code = serializers.CharField(
        source="direct_sale_location.code", read_only=True, allow_null=True
    )
    direct_sale_configured = serializers.BooleanField(source="is_direct_sale_configured", read_only=True)
    quantity_on_hand = serializers.SerializerMethodField()
    needs_reorder = serializers.SerializerMethodField()
    stock_state = serializers.SerializerMethodField()

    class Meta:
        model = StockItem
        fields = [
            "id", "sku", "name", "category", "barcode", "item_type", "item_type_label", "base_unit",
            "stock_consumption_mode", "stock_consumption_mode_label",
            "base_unit_label", "pack_conversion_available", "units_per_pack",
            "pack_price", "pack_cost", "reorder_level", "standard_cost", "unit_selling_price", "currency",
            "quantity_on_hand", "needs_reorder", "stock_state",
            "preferred_supplier", "preferred_supplier_name", "is_active", "notes",
            "direct_sale_menu_item", "direct_sale_menu_item_name", "direct_sale_menu_item_sku",
            "direct_sale_quantity", "direct_sale_location", "direct_sale_location_code", "direct_sale_configured",
            "created_at", "updated_at",
        ]
        read_only_fields = [
            "id", "pack_cost", "item_type_label", "stock_consumption_mode_label",
            "base_unit_label", "pack_conversion_available",
            "quantity_on_hand", "needs_reorder", "stock_state",
            "direct_sale_menu_item_name", "direct_sale_menu_item_sku",
            "direct_sale_location_code", "direct_sale_configured", "created_at", "updated_at",
        ]

    def _item_total_on_hand(self, obj) -> Decimal:
        annotated = getattr(obj, "total_on_hand", None)
        if annotated is not None:
            return Decimal(str(annotated)).quantize(Decimal("0.0001"))
        total = obj.balances.aggregate(s=models.Sum("quantity_on_hand"))["s"] if obj.pk else None
        return Decimal(str(total or 0)).quantize(Decimal("0.0001"))

    def get_quantity_on_hand(self, obj):
        return str(self._item_total_on_hand(obj))

    def get_needs_reorder(self, obj):
        qty = self._item_total_on_hand(obj)
        if qty <= Decimal("0.0000"):
            return True
        return obj.reorder_level > Decimal("0.0000") and qty <= obj.reorder_level

    def get_stock_state(self, obj):
        qty = self._item_total_on_hand(obj)
        if qty <= Decimal("0.0000"):
            return "OUT_OF_STOCK"
        if obj.reorder_level > Decimal("0.0000") and qty <= obj.reorder_level:
            return "LOW_STOCK"
        return "ADEQUATE"

    def to_internal_value(self, data):
        if isinstance(data, dict) and "low_stock_threshold" in data and "reorder_level" not in data:
            data = dict(data)
            data["reorder_level"] = data["low_stock_threshold"]
        return super().to_internal_value(data)

    def get_base_unit_label(self, obj):
        return unit_label(obj.base_unit)

    def get_pack_conversion_available(self, obj):
        return bool(obj.units_per_pack)

    def get_pack_cost(self, obj):
        if obj.units_per_pack and obj.standard_cost:
            return str((obj.standard_cost * obj.units_per_pack).quantize(Decimal("0.01")))
        return None

    #: Words that describe a supplier container rather than a countable unit.
    #: Once an item states how many pieces a container holds, the ledger must
    #: count PIECES: recording 12 pieces as "1 PACK" is what made receipts look
    #: like they arrived in packs while the physical count was in pieces.
    PACKAGING_UNITS = {"PACK", "PACKET", "BAG", "CRATE", "CARTON", "CASE", "SACK", "BOX"}

    def validate_base_unit(self, value):
        token = str(value or "").strip().upper()
        if not token:
            raise serializers.ValidationError(
                "Choose the unit this stock is counted in (Pieces, Bottles, Kilograms, Litres …)."
            )
        if len(token) > 30:
            raise serializers.ValidationError("A unit name may be at most 30 characters.")
        return token

    def validate_sku(self, value):
        """One SKU is one stock item, compared case-insensitively.

        The database's unique index is case-sensitive on some backends, so
        "WATER-1" and "water-1" could otherwise both exist and a SKU search
        would return two different items for one code. The duplicate is
        refused here, with the existing item named, so the operator is told to
        replenish the item rather than create a twin.
        """
        sku = str(value or "").strip()
        if not sku:
            raise serializers.ValidationError("Enter a SKU for this stock item.")
        clash = (
            StockItem.objects.filter(sku__iexact=sku)
            .exclude(pk=getattr(self.instance, "pk", None))
            .only("sku", "name")
            .first()
        )
        if clash is not None:
            raise serializers.ValidationError(
                f"SKU {clash.sku} already belongs to {clash.name}. Search that SKU and replenish the "
                "existing item instead of creating a duplicate."
            )
        return sku

    def validate_barcode(self, value):
        barcode = str(value or "").strip()
        if not barcode:
            return None
        clash = (
            StockItem.objects.filter(barcode__iexact=barcode)
            .exclude(pk=getattr(self.instance, "pk", None))
            .only("sku", "name")
            .first()
        )
        if clash is not None:
            raise serializers.ValidationError(
                f"Barcode {barcode} is already recorded on {clash.sku} · {clash.name}."
            )
        return barcode

    def validate(self, attrs):
        # Staff may record the actual pack price and the pieces it contains
        # instead of doing the division themselves: when no per-piece cost was
        # entered, the standard cost (always per ONE base unit) is derived
        # from the pack price. An explicit per-piece price always wins, so a
        # corrected piece price is never silently overwritten.
        pack_price = attrs.get("pack_price", getattr(self.instance, "pack_price", None))
        units_per_pack = attrs.get("units_per_pack", getattr(self.instance, "units_per_pack", None))
        standard_cost = attrs.get("standard_cost", getattr(self.instance, "standard_cost", None))
        base_unit = str(attrs.get("base_unit", getattr(self.instance, "base_unit", "")) or "").strip().upper()
        if base_unit in self.PACKAGING_UNITS and units_per_pack:
            raise serializers.ValidationError({
                "base_unit": (
                    "Count this item in PIECE, not in a pack/bag. A pack contains "
                    f"{units_per_pack} pieces, so the stock ledger must count pieces; "
                    "enter the pack size under 'Pieces in one pack/bag' instead."
                )
            })
        if pack_price and units_per_pack and not standard_cost:
            attrs["standard_cost"] = (pack_price / units_per_pack).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        self._validate_unit_history(attrs, base_unit=base_unit, units_per_pack=units_per_pack)
        self._validate_direct_sale(attrs)
        return attrs

    def _validate_unit_history(self, attrs, *, base_unit, units_per_pack):
        """Never let a unit change silently re-interpret posted quantities.

        Every movement is stored in the item's base unit at the time it was
        posted. Changing that unit (or the pack size that converts into it) on
        an item that already has ledger history would restate every past
        balance in a different unit without touching a single historical row —
        "24" bottles would quietly become "24" crates. The change is refused
        once history exists; an authorised correction is posted through a stock
        adjustment (or a new item is created) instead.
        """
        instance = self.instance
        if instance is None or not instance.pk:
            return
        if not (instance.movements.exists() or instance.balance_adjustments.exists()):
            return
        stored_unit = str(instance.base_unit or "").strip().upper()
        if "base_unit" in attrs and base_unit != stored_unit:
            # The pack size may still be corrected (it only affects FUTURE
            # conversions), but the counted unit itself may not move: every
            # stored movement was written in the old unit.
            raise serializers.ValidationError({
                "base_unit": (
                    f"{instance.sku} already has stock movements counted in "
                    f"{unit_label(instance.base_unit)}. Changing the base unit would silently re-interpret "
                    "that history, so it is not allowed. Post an authorised stock adjustment, or create a "
                    "new item for the new unit."
                )
            })

    def _validate_direct_sale(self, attrs):
        """A direct-sale configuration must be complete, and unique per menu item.

        Deducting for a menu item requires either a real recipe or this explicit
        configuration; half a configuration would deduct from the wrong store
        (or not at all), and two stock items claiming the same menu item would
        deduct the same sale twice, so both are refused here.
        """
        instance = self.instance
        menu_item = attrs.get("direct_sale_menu_item", getattr(instance, "direct_sale_menu_item", None))
        location = attrs.get("direct_sale_location", getattr(instance, "direct_sale_location", None))
        quantity = attrs.get("direct_sale_quantity", getattr(instance, "direct_sale_quantity", None))
        if menu_item is None:
            # Clearing the menu item clears the whole configuration. Leaving a
            # store or a multiplier behind would be a half configuration that
            # reads as if something were set up, so both are normalised away in
            # the same save; the deduction path already ignores either one
            # without a menu item, so nothing can be deducted from a leftover.
            attrs["direct_sale_location"] = None
            attrs["direct_sale_quantity"] = Decimal("1.0000")
            return
        if location is None:
            raise serializers.ValidationError({
                "direct_sale_location": "Choose the store this product is drawn from; that store's balance is what the sale deducts."
            })
        if quantity is None or quantity <= Decimal("0.0000"):
            raise serializers.ValidationError({
                "direct_sale_quantity": "Enter how many base units one menu unit deducts (24 for a crate of 24 bottles)."
            })
        clash = (
            StockItem.objects.filter(direct_sale_menu_item=menu_item)
            .exclude(pk=getattr(instance, "pk", None))
            .first()
        )
        if clash is not None:
            raise serializers.ValidationError({
                "direct_sale_menu_item": (
                    f"{clash.sku} · {clash.name} already deducts this menu item. Clear that configuration first: "
                    "one sale must never be deducted by two stock items."
                )
            })


def _iso(value):
    """Serialise a datetime the same way DRF does (ISO-8601 with the hotel TZ)."""
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _relative_history_payload(columns: dict) -> dict:
    """Shape the cumulative stock figures for the Stock at Hand spreadsheet.

    Keys are explicit and stable so the page never has to infer a meaning:

    ``opening_stock``                 quantity originally recorded
    ``general_total``                 opening + every valid replenishment
    ``last_replenished_quantity``     quantity added by the latest replenishment
    ``last_replenishment_at/by/...``  when and by whom it was recorded
    ``last_issued_quantity``          quantity removed by the latest issue
    ``last_issue_at/by/department``   when, by whom, to which department
    ``total_issued``                  cumulative quantity issued
    ``balance``                       remaining quantity (the locked projection)
    ``ledger_matches_projection``     whether the ledger re-adds to that balance
    ``last_updated``                  the most recent movement of any kind
    """
    if not columns:
        return {}
    return {
        "opening_stock": columns.get("opening_stock"),
        "opening_recorded_at": _iso(columns.get("opening_recorded_at")),
        "general_total": columns.get("general_total"),
        "received_total": columns.get("received_total"),
        "last_replenished_quantity": columns.get("last_replenished_quantity"),
        "last_replenishment_at": _iso(columns.get("last_replenishment_at")),
        "last_replenishment_by": columns.get("last_replenishment_by"),
        "last_replenishment_reference": columns.get("last_replenishment_reference"),
        "last_replenishment_source": columns.get("last_replenishment_source"),
        "last_issued_quantity": columns.get("last_issued_quantity"),
        "last_issue_at": _iso(columns.get("last_issue_at")),
        "last_issue_by": columns.get("last_issue_by"),
        "last_issue_department": columns.get("last_issue_department"),
        "last_issue_department_label": columns.get("last_issue_department_label"),
        "last_issue_recipient": columns.get("last_issue_recipient"),
        "last_issue_reference": columns.get("last_issue_reference"),
        "total_issued": columns.get("total_issued"),
        "balance": columns.get("balance"),
        "ledger_balance": columns.get("ledger_balance"),
        "ledger_matches_projection": columns.get("ledger_matches_projection"),
        "first_movement_at": _iso(columns.get("first_movement_at")),
        "movement_count": columns.get("movement_count"),
        "last_updated": _iso(columns.get("last_updated")),
    }


class StockBalanceSerializer(serializers.ModelSerializer):
    item_sku = serializers.CharField(source="item.sku", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    item_type = serializers.CharField(source="item.item_type", read_only=True)
    item_type_label = serializers.CharField(source="item.get_item_type_display", read_only=True)
    base_unit = serializers.CharField(source="item.base_unit", read_only=True)
    base_unit_label = serializers.SerializerMethodField()
    item_category = serializers.CharField(source="item.category", read_only=True)
    item_barcode = serializers.CharField(source="item.barcode", read_only=True, allow_null=True)
    units_per_pack = serializers.DecimalField(source="item.units_per_pack", max_digits=10, decimal_places=2, read_only=True, allow_null=True)
    reorder_level = serializers.DecimalField(source="item.reorder_level", max_digits=14, decimal_places=4, read_only=True)
    location_code = serializers.CharField(source="location.code", read_only=True)
    location_name = serializers.CharField(source="location.name", read_only=True)
    needs_reorder = serializers.SerializerMethodField()
    stock_state = serializers.SerializerMethodField()
    #: Cumulative Stock-at-Hand history, derived from the append-only ledger.
    #: ADDITIVE: existing keys keep their exact meaning, so no current client
    #: breaks. See services/stock_history.py.
    history = serializers.SerializerMethodField()

    class Meta:
        model = StockBalance
        fields = [
            "id", "item", "item_sku", "item_name", "item_type", "item_type_label", "item_category",
            "item_barcode", "base_unit", "base_unit_label", "units_per_pack", "reorder_level",
            "location", "location_code", "location_name", "quantity_on_hand", "needs_reorder", "stock_state",
            "last_movement_at", "updated_at", "history",
        ]
        read_only_fields = fields

    def get_history(self, obj):
        """Cumulative opening / replenished / issued / balance figures.

        The list view annotates the row in one query; a detail or write
        response (adjustment, replenishment) resolves the same columns for the
        single row so every payload agrees.
        """
        from .services.stock_history import stock_history_columns, stock_history_for_one

        try:
            if hasattr(obj, "history_opening"):
                columns = stock_history_columns(obj)
            else:
                columns = stock_history_for_one(obj)
        except Exception:  # pragma: no cover - a history failure must never 500 a balance
            logger.exception("Could not build stock history for balance %s", getattr(obj, "pk", None))
            return {}
        return _relative_history_payload(columns)

    def get_base_unit_label(self, obj):
        return unit_label(obj.item.base_unit)

    def get_needs_reorder(self, obj):
        if obj.quantity_on_hand <= Decimal("0.0000"):
            return True
        return obj.item.reorder_level > Decimal("0.0000") and obj.quantity_on_hand <= obj.item.reorder_level

    def get_stock_state(self, obj):
        if obj.quantity_on_hand <= Decimal("0.0000"):
            return "OUT_OF_STOCK"
        return "LOW_STOCK" if (obj.item.reorder_level > Decimal("0.0000") and obj.quantity_on_hand <= obj.item.reorder_level) else "ADEQUATE"


class StockMovementSerializer(serializers.ModelSerializer):
    workflow = serializers.SerializerMethodField()

    def get_workflow(self, obj):
        return movement_workflow(obj)

    item_sku = serializers.CharField(source="item.sku", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    item_type = serializers.CharField(source="item.item_type", read_only=True)
    base_unit = serializers.CharField(source="item.base_unit", read_only=True)
    location_code = serializers.CharField(source="location.code", read_only=True)
    actor_email = serializers.EmailField(source="actor.email", read_only=True, allow_null=True)
    department_label = serializers.SerializerMethodField()
    base_unit_label = serializers.SerializerMethodField()
    menu_item_name = serializers.SerializerMethodField()
    menu_item_sku = serializers.SerializerMethodField()
    preparation_batch_reference = serializers.SerializerMethodField()
    batch_reference = serializers.SerializerMethodField()
    preparation_on = serializers.SerializerMethodField()

    class Meta:
        model = StockMovement
        fields = [
            "reference", "item_sku", "item_name", "item_type", "base_unit", "base_unit_label", "location_code",
            "type", "quantity_delta", "unit_cost", "currency", "occurred_at", "source_reference", "notes",
            "department", "department_label", "recipient", "actor_email", "metadata",
            "issue_method", "menu_item_name", "menu_item_sku", "preparation_batch_reference",
            "batch_reference", "preparation_on", "workflow",
        ]
        read_only_fields = fields

    def get_base_unit_label(self, obj):
        # The movement stores the quantity in the ITEM's base unit.
        return unit_label(obj.item.base_unit)

    def get_menu_item_name(self, obj):
        return obj.menu_item.name if obj.menu_item_id else ""

    def get_menu_item_sku(self, obj):
        return obj.menu_item.sku if obj.menu_item_id else ""

    def get_preparation_batch_reference(self, obj):
        return obj.preparation_batch.reference if obj.preparation_batch_id else ""

    def get_batch_reference(self, obj):
        if not obj.preparation_batch_id:
            return ""
        return obj.preparation_batch.batch_reference or obj.preparation_batch.reference

    def get_preparation_on(self, obj):
        if not obj.preparation_batch_id:
            return ""
        return obj.preparation_batch.preparation_on.isoformat()

    def get_department_label(self, obj):
        if not obj.department:
            return ""
        historical_labels = {
            "BAR": "Bar (consolidated into Waiters/Waitresses)",
            "MAINTENANCE": "Maintenance (consolidated into Housekeepers)",
            "HR": "Human Resources (consolidated into Admin Manager/Procurement)",
        }
        return dict(StockDepartment.choices).get(
            obj.department, historical_labels.get(obj.department, obj.department)
        )


class IssueStockSerializer(serializers.Serializer):
    item_id = serializers.IntegerField(min_value=1)
    location_id = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.0001"))
    type = serializers.ChoiceField(
        choices=[
            StockMovement.Type.ISSUE,
            StockMovement.Type.MAINTENANCE_ISSUE,
            StockMovement.Type.WRITE_OFF,
        ],
        default=StockMovement.Type.ISSUE,
    )
    # Who is receiving the goods and who takes custody of them. Both optional so
    # every existing caller keeps working, but they are the audit trail of an
    # internal issue and are recorded on the immutable movement itself.
    department = serializers.ChoiceField(
        choices=StockDepartment.choices, required=False, allow_blank=True, default=""
    )
    recipient = serializers.CharField(required=False, allow_blank=True, max_length=120)
    source_reference = serializers.CharField(required=False, allow_blank=True, max_length=120)
    #: Why the stock is leaving the store. Recorded on the movement's notes.
    notes = serializers.CharField(required=False, allow_blank=True, max_length=500)
    #: The unit the quantity was COUNTED in. Blank keeps the existing contract
    #: (the quantity is already in the item's base unit). A container unit
    #: (crate/carton/bag/…) is converted with the item's declared pack size, or
    #: with an explicit factor when the item records none.
    unit = serializers.CharField(required=False, allow_blank=True, max_length=30)
    conversion_factor = serializers.DecimalField(
        max_digits=14, decimal_places=4, min_value=Decimal("0.0001"), required=False, allow_null=True
    )
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=128)


class StockIssuanceCreateSerializer(serializers.Serializer):
    """Independent stock issuance / manual stock-out (no POS dish selection)."""

    REASONS = (
        "KITCHEN", "BAR", "AMENITIES", "MINI_MART", "GENERAL",
        "OPERATIONAL_CONSUMPTION", "DAMAGED", "EXPIRED", "OTHER",
    )

    item_id = serializers.IntegerField(min_value=1)
    source_location_id = serializers.IntegerField(min_value=1)
    destination_location_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    quantity = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.0001"))
    unit = serializers.CharField(required=False, allow_blank=True, max_length=30)
    conversion_factor = serializers.DecimalField(
        max_digits=14, decimal_places=4, min_value=Decimal("0.0001"), required=False, allow_null=True
    )
    destination = serializers.CharField(required=False, allow_blank=True, max_length=120)
    department = serializers.ChoiceField(choices=StockDepartment.choices, required=False, allow_blank=True, default="")
    recipient = serializers.CharField(required=False, allow_blank=True, max_length=120)
    reason = serializers.ChoiceField(choices=REASONS)
    remarks = serializers.CharField(required=False, allow_blank=True, max_length=500)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=128)

    def to_internal_value(self, data):
        unknown = set(data) - set(self.fields)
        if unknown:
            raise serializers.ValidationError({key: "This field is not accepted for stock issuance." for key in unknown})
        return super().to_internal_value(data)

    def validate(self, attrs):
        if attrs.get("destination_location_id") == attrs.get("source_location_id"):
            raise serializers.ValidationError({"destination_location_id": "Choose a different receiving store, or leave it blank for consumption."})
        return attrs


class StockIssuanceReadSerializer(serializers.Serializer):
    """One immutable outgoing movement rendered as a stock-out transaction."""

    def to_representation(self, movement):
        meta = movement.metadata or {}
        destination = meta.get("destination_location_name") or meta.get("destination") or ""
        entered = meta.get("quantity_evidence") or {}
        return {
            "reference": meta.get("transaction_reference") or movement.reference,
            "movement_reference": movement.reference,
            "item_id": movement.item_id,
            "item_sku": movement.item.sku,
            "item_name": movement.item.name,
            "source_location_id": movement.location_id,
            "source_location": movement.location.name,
            "destination_location_id": meta.get("destination_location_id"),
            "destination": destination,
            "quantity": str(abs(movement.quantity_delta)),
            "entered_quantity": str(entered.get("entered_quantity") or abs(movement.quantity_delta)),
            "unit": str(entered.get("entered_unit") or movement.item.base_unit),
            "base_unit": movement.item.base_unit,
            "base_unit_label": unit_label(movement.item.base_unit),
            "department": movement.department,
            "recipient": movement.recipient,
            "reason": meta.get("reason") or "",
            "remarks": movement.notes,
            "occurred_at": movement.occurred_at,
            "issued_by": getattr(getattr(movement.actor, "full_name", None), "strip", lambda: "")() or getattr(movement.actor, "email", ""),
            "type": movement.type,
            "mode": movement_workflow(movement) or "MANUAL_STOCK_OUT",
        }


class OpeningStockSerializer(serializers.Serializer):
    item_id = serializers.IntegerField(min_value=1)
    location_id = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.0001"))
    unit_cost = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.00"), required=False, allow_null=True)
    unit = serializers.CharField(required=False, allow_blank=True, max_length=30)
    conversion_factor = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.0001"), required=False, allow_null=True)
    effective_date = serializers.DateField(required=False, allow_null=True)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=500)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=128)


class ReturnStockSerializer(serializers.Serializer):
    item_id = serializers.IntegerField(min_value=1)
    location_id = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.0001"))
    unit_cost = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.00"), required=False, allow_null=True)
    direction = serializers.ChoiceField(choices=["IN", "OUT"], required=False, default="IN")
    department = serializers.ChoiceField(
        choices=StockDepartment.choices, required=False, allow_blank=True, default=""
    )
    recipient = serializers.CharField(required=False, allow_blank=True, max_length=120)
    #: Cite the issue (STM reference or its source reference) when unused stock or
    #: a reusable asset comes back; the ledger then enforces the issue ceiling.
    source_reference = serializers.CharField(required=False, allow_blank=True, max_length=120)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=500)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=128)


class TransferStockSerializer(serializers.Serializer):
    item_id = serializers.IntegerField(min_value=1)
    from_location_id = serializers.IntegerField(min_value=1)
    to_location_id = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.0001"))
    notes = serializers.CharField(required=False, allow_blank=True, max_length=500)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=128)


class PurchaseOrderLineSerializer(serializers.ModelSerializer):
    # ``base_unit`` is the product's own stock unit and ``quantity_outstanding``
    # is derived with Decimal arithmetic on the server. Both are additive fields:
    # they let the UI render "4 BOTTLE" and an exact outstanding quantity instead
    # of dividing floats in the browser. No stored value is changed.
    base_unit = serializers.CharField(source="item.base_unit", read_only=True)
    base_unit_label = serializers.SerializerMethodField()
    units_per_pack = serializers.DecimalField(source="item.units_per_pack", max_digits=10, decimal_places=2, read_only=True, allow_null=True)
    quantity_outstanding = serializers.SerializerMethodField()
    quantity_missing = serializers.SerializerMethodField()

    class Meta:
        model = PurchaseOrderLine
        fields = [
            "id", "item", "item_sku", "item_name", "base_unit", "base_unit_label", "units_per_pack",
            "quantity_ordered", "quantity_received", "quantity_damaged", "quantity_rejected",
            "quantity_outstanding", "quantity_missing", "unit_cost", "notes",
        ]
        read_only_fields = fields

    def get_base_unit_label(self, obj):
        # The ordered quantity is expressed in the ITEM's base unit.
        return unit_label(obj.item.base_unit)

    def _delivered(self, obj):
        return sum(
            (
                Decimal(getattr(obj, "quantity_received", 0) or 0),
                Decimal(getattr(obj, "quantity_damaged", 0) or 0),
                Decimal(getattr(obj, "quantity_rejected", 0) or 0),
            ),
            Decimal("0.0000"),
        )

    def get_quantity_outstanding(self, obj):
        outstanding = (obj.quantity_ordered or Decimal("0.0000")) - self._delivered(obj)
        return str(outstanding if outstanding > 0 else Decimal("0.0000"))

    def get_quantity_missing(self, obj):
        return self.get_quantity_outstanding(obj)


class PurchaseOrderPaymentSerializer(serializers.ModelSerializer):
    """One recorded money-out to a supplier, with its evidence."""

    evidence_url = serializers.SerializerMethodField()
    uploaded_by_email = serializers.EmailField(source="evidence_uploaded_by.email", read_only=True, allow_null=True)

    class Meta:
        model = PurchaseOrderPayment
        fields = [
            "id", "amount", "method", "reference", "paid_on",
            "evidence_url", "evidence_uploaded_at", "uploaded_by_email",
            "notes", "accounting_settlement_reference", "finance_expense_reference",
            "finance_transaction_reference", "accounting_posting_status", "created_at",
        ]
        read_only_fields = fields

    def get_evidence_url(self, obj):
        from apps.core.storage import absolute_media_url

        return absolute_media_url(obj.evidence_file, self.context.get("request"))


class PurchaseOrderPaymentInputSerializer(serializers.Serializer):
    """Record a supplier payment against an approved order.

    ``amount`` defaults to the outstanding balance server-side, so a
    full settlement is a one-field submission.
    """

    amount = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0.01"), required=False,
    )
    method = serializers.ChoiceField(choices=PurchaseOrderPayment.PaymentMethod.choices)
    reference = serializers.CharField(required=False, allow_blank=True, max_length=160)
    paid_on = serializers.DateField(required=False)
    evidence_file = serializers.FileField(required=False, allow_null=True)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    #: Optional mirror of the authoritative Accounting settlement (the
    #: executed SupplierPaymentRequest). Cross-checked server-side against
    #: the ledger; blank for payments settled outside the payables workflow.
    accounting_settlement_reference = serializers.CharField(
        required=False, allow_blank=True, max_length=64,
    )


class PurchaseOrderListSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    delivery_location_code = serializers.CharField(source="delivery_location.code", read_only=True)
    requested_by_email = serializers.EmailField(source="requested_by.email", read_only=True)
    approved_by_email = serializers.EmailField(source="approved_by.email", read_only=True, allow_null=True)
    paid_by_email = serializers.EmailField(source="paid_by.email", read_only=True, allow_null=True)
    approval_receipt_url = serializers.SerializerMethodField()
    line_count = serializers.IntegerField(read_only=True)
    # Money fields come from the related managers (the views prefetch
    # them) so lists and detail agree on the order's arithmetic.
    total_amount = serializers.SerializerMethodField()
    total_paid = serializers.SerializerMethodField()
    outstanding_amount = serializers.SerializerMethodField()
    # ``status`` is the one stored workflow state. These two are DERIVED,
    # read-only projections of the lines and the recorded payments, so the
    # independent questions "has the stock arrived?" and "has the supplier been
    # paid?" stay answerable when status reads PAID (goods may still be due) or
    # RECEIVED (money may still be owed). Never stored, never used for control.
    receipt_progress = serializers.SerializerMethodField()
    payment_progress = serializers.SerializerMethodField()

    class Meta:
        model = PurchaseOrder
        fields = [
            "reference", "supplier", "supplier_name", "delivery_location", "delivery_location_code",
            "status", "payment_status", "receipt_status", "currency", "supplier_reference",
            "requested_by_email", "approved_by_email", "approved_at", "ordered_at", "expected_on", "line_count",
            "payment_reference", "approval_receipt_url", "approval_receipt_uploaded_at",
            "total_amount", "total_paid", "outstanding_amount", "receipt_progress", "payment_progress",
            "paid_at", "paid_by", "paid_by_email",
            "created_at", "updated_at",
        ]
        read_only_fields = fields

    def get_approval_receipt_url(self, obj):
        from apps.core.storage import absolute_media_url

        return absolute_media_url(obj.approval_receipt, self.context.get("request"))

    def get_total_amount(self, obj):
        return str(obj.total_amount)

    def get_total_paid(self, obj):
        return str(obj.total_paid)

    def get_outstanding_amount(self, obj):
        return str(obj.outstanding_amount)

    def get_receipt_progress(self, obj):
        lines = list(obj.lines.all())
        delivered = [
            Decimal(getattr(line, "quantity_received", 0) or 0)
            + Decimal(getattr(line, "quantity_damaged", 0) or 0)
            + Decimal(getattr(line, "quantity_rejected", 0) or 0)
            for line in lines
        ]
        if not lines or not any(value > 0 for value in delivered):
            return "NOT_RECEIVED"
        if all(value >= Decimal(line.quantity_ordered or 0) for value, line in zip(delivered, lines)):
            return "RECEIVED"
        return "PARTIALLY_RECEIVED"

    def get_payment_progress(self, obj):
        total, paid = obj.total_amount, obj.total_paid
        if total <= 0:
            return "NOTHING_DUE"
        if paid <= 0:
            return "UNPAID"
        return "PAID" if paid >= total else "PARTIALLY_PAID"


class PurchaseOrderDetailSerializer(PurchaseOrderListSerializer):
    supplier_details = SupplierSerializer(source="supplier", read_only=True)
    lines = PurchaseOrderLineSerializer(many=True, read_only=True)
    payments = PurchaseOrderPaymentSerializer(many=True, read_only=True)
    notes = serializers.CharField(read_only=True)

    class Meta(PurchaseOrderListSerializer.Meta):
        fields = PurchaseOrderListSerializer.Meta.fields + ["supplier_details", "notes", "lines", "payments"]


class PurchaseOrderDecisionSerializer(serializers.Serializer):
    """Reject (return to draft) or cancel: the reason is mandatory evidence."""

    reason = serializers.CharField(max_length=1000, trim_whitespace=True)


class SupplierReferenceInputSerializer(serializers.Serializer):
    """Accounting's verified supplier purchase-order reference.

    The supplier's own number for this order as it appears on their invoice
    or confirmation. Blank is allowed (clearing an unverified claim); the
    value is recorded verbatim with an audit entry.
    """

    supplier_reference = serializers.CharField(required=True, allow_blank=True, max_length=120)


class PurchaseOrderGoodsReceiptSummarySerializer(serializers.ModelSerializer):
    """One goods receipt against an order, valued at its own received unit costs."""

    received_value = serializers.SerializerMethodField()
    received_by_email = serializers.EmailField(source="received_by.email", read_only=True, allow_null=True)

    class Meta:
        model = GoodsReceipt
        fields = ["reference", "received_on", "supplier_delivery_reference", "received_by_email", "received_value", "created_at"]
        read_only_fields = fields

    def get_received_value(self, obj):
        total = sum((Decimal(line.quantity_received) * Decimal(line.unit_cost) for line in obj.lines.all()), Decimal("0.00"))
        return str(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


class PurchaseOrderAccountingSerializer(PurchaseOrderDetailSerializer):
    """Read-only hand-off view of a submitted order for Accounting.

    Everything an accountant needs to verify the order before raising the
    supplier payable through the existing Expenses workflow: the approved
    lines and costs, what has physically arrived (and its value), what the
    procurement desk has already recorded as paid, and the evidence files.
    """

    goods_receipts = PurchaseOrderGoodsReceiptSummarySerializer(many=True, read_only=True)
    received_value = serializers.SerializerMethodField()

    class Meta(PurchaseOrderDetailSerializer.Meta):
        fields = PurchaseOrderDetailSerializer.Meta.fields + ["goods_receipts", "received_value"]

    def get_received_value(self, obj):
        total = sum(
            (Decimal(line.quantity_received) * Decimal(line.unit_cost)
             for receipt in obj.goods_receipts.all() for line in receipt.lines.all()),
            Decimal("0.00"),
        )
        return str(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


class PurchaseOrderCreateLineSerializer(serializers.Serializer):
    item_id = serializers.IntegerField(min_value=1)
    quantity_ordered = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.0001"))
    unit_cost = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=0)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=500)


class PurchaseOrderCreateSerializer(serializers.Serializer):
    supplier_id = serializers.IntegerField(min_value=1)
    delivery_location_id = serializers.IntegerField(min_value=1)
    expected_on = serializers.DateField(required=False, allow_null=True)
    supplier_reference = serializers.CharField(required=False, allow_blank=True, max_length=120)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=5000)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=128)
    lines = PurchaseOrderCreateLineSerializer(many=True, min_length=1, max_length=200)


class PurchaseOrderUpdateSerializer(serializers.Serializer):
    """Partial edit of an unapproved order.

    Every field is optional; supplying ``lines`` replaces the whole line set
    (the pre-approval UI always submits the complete table, so a partial line
    merge would be ambiguous). The service enforces the APPROVED boundary.
    """

    supplier_id = serializers.IntegerField(min_value=1, required=False)
    delivery_location_id = serializers.IntegerField(min_value=1, required=False)
    expected_on = serializers.DateField(required=False, allow_null=True)
    supplier_reference = serializers.CharField(required=False, allow_blank=True, max_length=120)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=5000)
    lines = PurchaseOrderCreateLineSerializer(many=True, min_length=1, max_length=200, required=False)


class GoodsReceiptInputLineSerializer(serializers.Serializer):
    purchase_order_line_id = serializers.IntegerField(min_value=1)
    quantity_received = serializers.DecimalField(
        max_digits=14, decimal_places=4, min_value=Decimal("0.0000"),
        default=Decimal("0.0000"),
    )
    quantity_damaged = serializers.DecimalField(
        max_digits=14, decimal_places=4, min_value=Decimal("0.0000"),
        default=Decimal("0.0000"), required=False,
    )
    quantity_rejected = serializers.DecimalField(
        max_digits=14, decimal_places=4, min_value=Decimal("0.0000"),
        default=Decimal("0.0000"), required=False,
    )
    unit_cost = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=0, required=False)


class GoodsReceiptCreateSerializer(serializers.Serializer):
    idempotency_key = serializers.CharField(max_length=128)
    received_on = serializers.DateField(required=False)
    supplier_delivery_reference = serializers.CharField(required=False, allow_blank=True, max_length=120)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=5000)
    lines = GoodsReceiptInputLineSerializer(many=True, min_length=1, max_length=200)

    def validate(self, attrs):
        lines = attrs.get("lines") or []
        if not any(
            sum(
                (Decimal(line.get(name) or 0) for name in
                 ("quantity_received", "quantity_damaged", "quantity_rejected")),
                Decimal("0.0000"),
            ) > Decimal("0.0000")
            for line in lines
        ):
            raise serializers.ValidationError({
                "lines": "Record at least one accepted, damaged or rejected quantity."
            })
        return attrs


class GoodsReceiptLineSerializer(serializers.ModelSerializer):
    item_sku = serializers.CharField(source="item.sku", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    base_unit = serializers.CharField(source="item.base_unit", read_only=True)
    currency = serializers.CharField(source="goods_receipt.purchase_order.currency", read_only=True, allow_null=True)
    movement_reference = serializers.SerializerMethodField()

    class Meta:
        model = GoodsReceiptLine
        fields = [
            "id", "purchase_order_line_id", "item_sku", "item_name", "base_unit", "currency",
            "quantity_received", "quantity_damaged", "quantity_rejected", "unit_cost",
            "movement_reference",
        ]
        read_only_fields = fields

    def get_movement_reference(self, obj):
        return obj.stock_movement.reference if obj.stock_movement_id else ""


class GoodsReceiptSerializer(serializers.ModelSerializer):
    lines = GoodsReceiptLineSerializer(many=True, read_only=True)
    location_code = serializers.CharField(source="location.code", read_only=True)
    supplier_name = serializers.CharField(source="supplier.name", read_only=True, allow_null=True)
    class Meta:
        model = GoodsReceipt
        fields = [
            "reference", "purchase_order", "location_code", "supplier_name", "received_on",
            "supplier_delivery_reference", "notes", "lines", "created_at",
        ]
        read_only_fields = fields


class StockConsumptionRequestSerializer(serializers.ModelSerializer):
    order_reference = serializers.CharField(source="pos_order.reference", read_only=True)
    created_by_email = serializers.EmailField(source="pos_order.created_by.email", read_only=True, allow_null=True)
    processed_by_email = serializers.EmailField(source="processed_by.email", read_only=True, allow_null=True)

    class Meta:
        model = StockConsumptionRequest
        fields = ["reference", "order_reference", "status", "payload", "requested_at", "processed_at", "created_by_email", "processed_by_email", "resolution_note", "resolution_payload"]
        read_only_fields = fields


class StockCountLineSerializer(serializers.ModelSerializer):
    item_sku = serializers.CharField(source="item.sku", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    base_unit = serializers.CharField(source="item.base_unit", read_only=True)
    adjustment_movement_reference = serializers.CharField(source="adjustment_movement.reference", read_only=True, allow_null=True)

    class Meta:
        model = StockCountLine
        fields = ["id", "item", "item_sku", "item_name", "base_unit", "expected_quantity", "counted_quantity", "variance", "adjustment_movement_reference"]
        read_only_fields = fields


class StockCountSerializer(serializers.ModelSerializer):
    location_code = serializers.CharField(source="location.code", read_only=True)
    initiated_by_email = serializers.EmailField(source="initiated_by.email", read_only=True)
    submitted_by_email = serializers.EmailField(source="submitted_by.email", read_only=True, allow_null=True)
    approved_by_email = serializers.EmailField(source="approved_by.email", read_only=True, allow_null=True)
    lines = StockCountLineSerializer(many=True, read_only=True)

    class Meta:
        model = StockCount
        fields = [
            "reference", "location", "location_code", "status", "initiated_by_email", "submitted_by_email", "submitted_at",
            "approved_by_email", "approved_at", "notes", "created_at", "updated_at", "lines",
        ]
        read_only_fields = fields


class StockCountCreateSerializer(serializers.Serializer):
    location_id = serializers.IntegerField(min_value=1)
    item_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), min_length=1, max_length=500)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=1000)


class StockCountSubmitLineSerializer(serializers.Serializer):
    line_id = serializers.IntegerField(min_value=1)
    counted_quantity = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0"))


class StockCountSubmitSerializer(serializers.Serializer):
    lines = StockCountSubmitLineSerializer(many=True, min_length=1, max_length=500)


class StockRecipeLineSerializer(serializers.ModelSerializer):
    item_sku = serializers.CharField(source="item.sku", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    base_unit = serializers.CharField(source="item.base_unit", read_only=True)

    class Meta:
        model = StockRecipeLine
        fields = [
            "id", "item", "item_sku", "item_name", "base_unit", "quantity_per_menu_unit",
            "entered_quantity", "entered_unit",
        ]
        read_only_fields = fields


class StockRecipeSerializer(serializers.ModelSerializer):
    menu_item_sku = serializers.CharField(source="menu_item.sku", read_only=True)
    menu_item_name = serializers.CharField(source="menu_item.name", read_only=True)
    location_code = serializers.CharField(source="location.code", read_only=True)
    created_by_email = serializers.EmailField(source="created_by.email", read_only=True, allow_null=True)
    retired_by_email = serializers.EmailField(source="retired_by.email", read_only=True, allow_null=True)
    lines = StockRecipeLineSerializer(many=True, read_only=True)

    class Meta:
        model = StockRecipe
        fields = [
            "reference", "menu_item", "menu_item_sku", "menu_item_name", "location", "location_code", "version",
            "tracking_mode", "is_active", "notes", "created_by_email", "retired_at", "retired_by_email", "created_at", "lines",
        ]
        read_only_fields = fields


class StockRecipeComponentInputSerializer(serializers.Serializer):
    item_id = serializers.IntegerField(min_value=1)
    quantity_per_menu_unit = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.0001"))
    unit = serializers.CharField(required=False, allow_blank=True, max_length=30)
    conversion_factor = serializers.DecimalField(
        max_digits=14, decimal_places=4, min_value=Decimal("0.0001"), required=False, allow_null=True
    )


class StockRecipeCreateSerializer(serializers.Serializer):
    menu_item_id = serializers.IntegerField(min_value=1)
    location_id = serializers.IntegerField(min_value=1)
    tracking_mode = serializers.ChoiceField(choices=StockRecipe.TrackingMode.choices, default=StockRecipe.TrackingMode.COMPONENTS)
    components = StockRecipeComponentInputSerializer(many=True, required=False, max_length=100)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=1000)
    idempotency_key = serializers.CharField(max_length=128)


class ProductProfitabilityRowSerializer(serializers.Serializer):
    """Read-only projection row.

    Every field is read-only and several are nullable: a null here means "not
    derivable from stored data" (no cost basis or no active recipe) and must be
    rendered as an em dash rather than as a zero.
    """

    projection = serializers.CharField(read_only=True)
    status = serializers.ChoiceField(choices=["OK", "NOT_SELLABLE", "NO_COST_BASIS"], read_only=True)
    item_id = serializers.IntegerField(read_only=True)
    sku = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    category = serializers.CharField(read_only=True)
    department = serializers.CharField(read_only=True)
    base_unit = serializers.CharField(read_only=True)
    base_unit_label = serializers.CharField(read_only=True)
    currency = serializers.CharField(read_only=True)
    location_id = serializers.IntegerField(read_only=True)
    location_code = serializers.CharField(read_only=True)
    location_name = serializers.CharField(read_only=True)
    supplier_id = serializers.IntegerField(read_only=True, allow_null=True)
    supplier_name = serializers.CharField(read_only=True, allow_null=True)
    purchase_unit_cost = serializers.DecimalField(max_digits=18, decimal_places=2, read_only=True, allow_null=True)
    cost_basis = serializers.CharField(read_only=True)
    standard_cost = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True, allow_null=True)
    latest_receipt_cost = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True, allow_null=True)
    selling_price = serializers.DecimalField(max_digits=18, decimal_places=2, read_only=True, allow_null=True)
    price_basis = serializers.CharField(read_only=True)
    recipe_count = serializers.IntegerField(read_only=True)
    current_stock = serializers.DecimalField(max_digits=18, decimal_places=4, read_only=True)
    reorder_level = serializers.DecimalField(max_digits=18, decimal_places=4, read_only=True)
    needs_reorder = serializers.BooleanField(read_only=True)
    stock_value = serializers.DecimalField(max_digits=20, decimal_places=2, read_only=True, allow_null=True)
    expected_sales_revenue = serializers.DecimalField(max_digits=20, decimal_places=2, read_only=True, allow_null=True)
    expected_gross_profit = serializers.DecimalField(max_digits=20, decimal_places=2, read_only=True, allow_null=True)
    expected_gross_margin_percent = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True, allow_null=True)
    last_movement_at = serializers.DateTimeField(read_only=True, allow_null=True)


class ProductProfitabilitySummarySerializer(serializers.Serializer):
    projection = serializers.CharField(read_only=True)
    row_count = serializers.IntegerField(read_only=True)
    valued_row_count = serializers.IntegerField(read_only=True)
    sellable_row_count = serializers.IntegerField(read_only=True)
    unpriced_row_count = serializers.IntegerField(read_only=True)
    total_stock_value = serializers.DecimalField(max_digits=24, decimal_places=2, read_only=True)
    total_expected_sales_revenue = serializers.DecimalField(max_digits=24, decimal_places=2, read_only=True)
    total_expected_gross_profit = serializers.DecimalField(max_digits=24, decimal_places=2, read_only=True)
    overall_expected_gross_margin_percent = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True, allow_null=True)


class StockBalanceAdjustSerializer(serializers.Serializer):
    """Administrator correction of stock at hand.

    The corrected quantity is the PHYSICAL count in the item's own base unit —
    the unit the balance column is displayed in — so there is nothing to
    convert and nothing to guess. The reason is mandatory: a balance may never
    move without a stated, recorded cause.
    """

    quantity = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.0000"))
    reason = serializers.CharField(min_length=5, max_length=500)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=128)

    def validate_reason(self, value):
        reason = str(value or "").strip()
        if len(reason) < 5:
            raise serializers.ValidationError("Give the reason for this correction (at least 5 characters).")
        return reason


class StockReplenishSerializer(serializers.Serializer):
    """Add stock to an existing item — master data is deliberately absent.

    Nothing here can rename, recategorise, re-unit or re-barcode the item: a
    replenishment only states how much arrived, in which unit (optionally
    converted), where it was put, what it cost and its paper reference.
    """

    location_id = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.0001"))
    unit = serializers.CharField(required=False, allow_blank=True, max_length=30)
    conversion_factor = serializers.DecimalField(
        max_digits=14, decimal_places=4, min_value=Decimal("0.0001"), required=False, allow_null=True
    )
    unit_cost = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0.00"), required=False, allow_null=True
    )
    supplier_reference = serializers.CharField(required=False, allow_blank=True, max_length=120)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=500)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=128)


class StockBalanceAdjustmentSerializer(serializers.ModelSerializer):
    """Read-only audit row for one stock-at-hand correction."""

    item_sku = serializers.CharField(source="item.sku", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    location_code = serializers.CharField(source="location.code", read_only=True)
    location_name = serializers.CharField(source="location.name", read_only=True)
    base_unit_label = serializers.SerializerMethodField()
    actor_email = serializers.EmailField(source="actor.email", read_only=True, allow_null=True)
    movement_reference = serializers.CharField(source="movement.reference", read_only=True)
    occurrence = serializers.DateTimeField(source="movement.occurred_at", read_only=True)

    class Meta:
        model = StockBalanceAdjustment
        fields = [
            "id", "balance", "item", "item_sku", "item_name", "location", "location_code", "location_name",
            "previous_quantity", "new_quantity", "quantity_delta", "base_unit", "base_unit_label",
            "reason", "notes", "actor", "actor_email", "movement_reference", "occurrence", "created_at",
        ]
        read_only_fields = fields

    def get_base_unit_label(self, obj):
        return unit_label(obj.base_unit)


class ReorderBalanceSerializer(serializers.Serializer):
    """One store's balance for the reorder dialog (read-only)."""

    location_id = serializers.IntegerField(read_only=True)
    location_code = serializers.CharField(read_only=True)
    location_name = serializers.CharField(read_only=True)
    quantity_on_hand = serializers.DecimalField(max_digits=14, decimal_places=4, read_only=True)
    reorder_level = serializers.DecimalField(max_digits=14, decimal_places=4, read_only=True)
    needs_reorder = serializers.BooleanField(read_only=True)


class ReorderContextSerializer(serializers.Serializer):
    """Everything the reorder modal must show WITHOUT the operator re-typing it.

    Item identity and unit, purchasing references, the current balances and the
    last actual purchase cost — all read-only, assembled server-side so the
    dialog cannot show a stale or an invented figure.
    """

    item = ProcurementItemLookupSerializer(read_only=True)
    balances = ReorderBalanceSerializer(many=True, read_only=True)
    total_on_hand = serializers.DecimalField(max_digits=18, decimal_places=4, read_only=True)
    default_location_id = serializers.IntegerField(read_only=True, allow_null=True)
    last_receipt = serializers.DictField(read_only=True, allow_null=True)
    open_purchase_order_quantity = serializers.DecimalField(max_digits=18, decimal_places=4, read_only=True)


class ManualIngredientIssueLineSerializer(serializers.Serializer):
    item_id = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.0001"))
    unit = serializers.CharField(required=False, allow_blank=True, max_length=30)
    conversion_factor = serializers.DecimalField(
        max_digits=14, decimal_places=4, min_value=Decimal("0.0001"),
        required=False, allow_null=True,
    )
    notes = serializers.CharField(required=False, allow_blank=True, max_length=500)


class ManualIngredientIssueCreateSerializer(serializers.Serializer):
    """One Store Keeper preparation batch for one dish and many ingredients."""

    menu_item_id = serializers.IntegerField(min_value=1)
    location_id = serializers.IntegerField(min_value=1)
    department = serializers.ChoiceField(choices=StockDepartment.choices)
    recipient = serializers.CharField(max_length=120, trim_whitespace=True)
    preparation_on = serializers.DateField(required=False)
    batch_reference = serializers.CharField(required=False, allow_blank=True, max_length=64)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    lines = ManualIngredientIssueLineSerializer(many=True, min_length=1, max_length=100)
    idempotency_key = serializers.CharField(max_length=128)


class StockIssueBatchSerializer(serializers.ModelSerializer):
    menu_item_name = serializers.CharField(source="menu_item.name", read_only=True)
    menu_item_sku = serializers.CharField(source="menu_item.sku", read_only=True)
    location_code = serializers.CharField(source="location.code", read_only=True)
    created_by_email = serializers.EmailField(source="created_by.email", read_only=True, allow_null=True)
    department_label = serializers.SerializerMethodField()
    movements = StockMovementSerializer(many=True, read_only=True)

    class Meta:
        model = StockIssueBatch
        fields = [
            "reference", "menu_item_id", "menu_item_sku", "menu_item_name",
            "location_id", "location_code", "preparation_on", "batch_reference",
            "department", "department_label", "recipient", "consumption_method",
            "notes", "created_by_email", "created_at", "movements",
        ]
        read_only_fields = fields

    def get_department_label(self, obj):
        return dict(StockDepartment.choices).get(obj.department, obj.department)


# ---------------------------------------------------------------------------
# Bar Store daily stock account (bin card)
#
# Read payloads are assembled by ``bar_store_service`` (they combine frozen
# session snapshots with live ledger-derived figures); these serializers
# validate the WRITE inputs at the API boundary exactly like the rest of this
# module. The services validate again at the transaction boundary.
# ---------------------------------------------------------------------------

class BarStoreOpenSessionSerializer(serializers.Serializer):
    session_date = serializers.DateField(required=False, allow_null=True)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=500)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=128)


class BarStoreCloseSessionSerializer(serializers.Serializer):
    class PhysicalCountSerializer(serializers.Serializer):
        item_id = serializers.IntegerField(min_value=1)
        physical_quantity = serializers.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0"))
        reason = serializers.CharField(required=False, allow_blank=True, max_length=500)
        category = serializers.CharField(required=False, allow_blank=True, max_length=16)

    closing_notes = serializers.CharField(required=False, allow_blank=True, max_length=500)
    approved_by_id = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    physical_counts = serializers.ListField(
        child=PhysicalCountSerializer(), required=False, allow_empty=True,
    )


class BarStoreComplementaryCreateSerializer(serializers.Serializer):
    item_id = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(max_digits=14, decimal_places=4)
    recipient = serializers.CharField(max_length=120)
    reason = serializers.CharField(max_length=500)
    approved_by_id = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=500)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=128)


class BarStoreDamageCreateSerializer(serializers.Serializer):
    item_id = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(max_digits=14, decimal_places=4)
    category = serializers.CharField(required=False, allow_blank=True, max_length=16)
    reason = serializers.CharField(max_length=500)
    responsible_staff = serializers.CharField(required=False, allow_blank=True, max_length=120)
    approved_by_id = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=500)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=128)


class BarStoreCorrectionSerializer(serializers.Serializer):
    item_id = serializers.IntegerField(min_value=1)
    new_quantity = serializers.DecimalField(max_digits=14, decimal_places=4)
    reason = serializers.CharField(max_length=500)
    approved_by_id = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=500)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=128)


class StockCategorySerializer(serializers.ModelSerializer):
    """Configurable category display ordering for Inventory & Bar Store."""

    class Meta:
        from .models import StockCategory

        model = StockCategory
        fields = [
            "id", "name", "normalized_name", "service_area",
            "sort_order", "description", "is_active", "created_at", "updated_at",
        ]
        read_only_fields = ["id", "normalized_name", "created_at", "updated_at"]

    def validate_name(self, value):
        clean = " ".join(str(value or "").strip().split())
        if not clean:
            raise serializers.ValidationError("Category name is required.")
        from .models import StockCategory

        qs = StockCategory.objects.filter(normalized_name=clean.lower())
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("A stock category with this name already exists.")
        return clean


class StockCategoryReorderSerializer(serializers.Serializer):
    ordered_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
    )
