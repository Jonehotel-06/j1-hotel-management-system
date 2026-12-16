"""Ledger-backed current stock valuation and export projection.

Read-only: balances are the locked current projection and stock movements are
used only to establish weighted receipt cost. This report never posts or edits
inventory. Selling prices are explicit stored prices (stock-item price, Mini
Mart retail price, or configured direct-sale menu price per base unit); no
recipe-derived or name-matched prices are fabricated.
"""
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Q

from apps.guest_services.minimart_models import MiniMartProduct
from apps.inventory.models import StockBalance, StockItem, StockLocation, StockRecipe
from apps.inventory.services.valuation_service import _receipt_cost_basis, ZERO
from apps.inventory.services.stock_routing import location_role

CENT = Decimal("0.01")
QTY = Decimal("0.0001")
CATEGORIES = ("KITCHEN", "BAR", "MINIMART", "OTHER")


def _money(value):
    return None if value is None else Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _category(item, location, minimart_location_ids, recipe_areas):
    if item.pk in minimart_location_ids and minimart_location_ids[item.pk] == location.pk:
        return "MINIMART"
    area = set(recipe_areas.get((item.pk, location.pk), set()))
    if item.direct_sale_menu_item_id and item.direct_sale_location_id == location.pk:
        area.add(item.direct_sale_menu_item.category.service_area)
    if "BAR" in area or "BAR" in (item.category or "").upper():
        return "BAR"
    if "RESTAURANT" in area or location_role(location) == "KITCHEN":
        return "KITCHEN"
    if "KITCHEN" in (item.category or "").upper() or "RECIPE" in (item.category or "").upper():
        return "KITCHEN"
    return "OTHER"


def build_stock_valuation(category="ALL"):
    category = str(category or "ALL").upper()
    if category not in {"ALL", *CATEGORIES}:
        raise ValueError("category must be ALL, KITCHEN, BAR, or MINIMART")

    balances = list(StockBalance.objects.select_related(
        "item", "location", "item__direct_sale_menu_item__category"
    ).order_by("location__name", "item__category", "item__name", "item_id"))
    item_ids = {balance.item_id for balance in balances}
    weighted_costs, _latest = _receipt_cost_basis(item_ids)

    minimart_products = {p.item_id: p for p in MiniMartProduct.objects.select_related("location").all()}
    minimart_locations = {item_id: product.location_id for item_id, product in minimart_products.items()}
    recipe_areas = {}
    recipes = StockRecipe.objects.filter(
        is_active=True, lines__item_id__in=item_ids
    ).select_related("menu_item__category", "location").prefetch_related("lines")
    for recipe in recipes:
        if not recipe.menu_item.category_id:
            continue
        area = recipe.menu_item.category.service_area
        for line in recipe.lines.all():
            recipe_areas.setdefault((line.item_id, recipe.location_id), set()).add(area)

    rows = []
    totals = {key: {"cost_value": ZERO, "expected_selling_value": ZERO, "expected_gross_profit": ZERO,
                    "quantity": ZERO, "item_count": 0, "missing_cost_count": 0,
                    "missing_selling_price_count": 0, "negative_quantity_count": 0}
              for key in CATEGORIES}
    for balance in balances:
        item, location = balance.item, balance.location
        qty = Decimal(balance.quantity_on_hand)
        category_code = _category(item, location, minimart_locations, recipe_areas)
        if category != "ALL" and category_code != category:
            continue
        currency = str(item.currency or "NGN").upper()
        supported_currency = currency == "NGN"
        cost = weighted_costs.get((item.pk, location.pk))
        cost_basis = "WEIGHTED_RECEIPT" if cost is not None else "STANDARD_COST" if item.standard_cost and item.standard_cost > ZERO else "MISSING"
        if cost is None and cost_basis == "STANDARD_COST":
            cost = Decimal(item.standard_cost)
        sell = item.unit_selling_price
        price_basis = "STOCK_ITEM" if sell is not None else ""
        if sell is None and category_code == "MINIMART":
            product = minimart_products.get(item.pk)
            if product and product.location_id == location.pk:
                sell, price_basis = product.selling_price, "MINIMART_RETAIL"
        if sell is None and item.is_direct_sale_configured and item.direct_sale_location_id == location.pk:
            sell = item.direct_sale_menu_item.base_price / item.direct_sale_quantity
            price_basis = "DIRECT_SALE_MENU_PER_BASE_UNIT"
        if not supported_currency:
            cost = sell = None
            cost_basis = "UNSUPPORTED_CURRENCY"
            price_basis = "UNSUPPORTED_CURRENCY"
        cost_value = qty * cost if cost is not None else None
        selling_value = qty * sell if sell is not None else None
        profit = selling_value - cost_value if selling_value is not None and cost_value is not None else None
        flags = []
        if qty < ZERO:
            flags.append("NEGATIVE_STOCK")
        if cost is None:
            flags.append("MISSING_COST_PRICE")
        if sell is None:
            flags.append("MISSING_SELLING_PRICE")
        if not supported_currency:
            flags.append("UNSUPPORTED_CURRENCY_" + currency)
        row = {
            "item_id": item.pk, "sku": item.sku, "item_name": item.name,
            "stock_category": category_code, "location_code": location.code,
            "location_name": location.name, "quantity": qty.quantize(QTY),
            "unit": item.base_unit, "item_currency": currency, "unit_cost_price": _money(cost),
            "total_cost_value": _money(cost_value), "unit_selling_price": _money(sell),
            "total_expected_selling_value": _money(selling_value),
            "expected_gross_profit": _money(profit), "cost_basis": cost_basis,
            "selling_price_basis": price_basis or "MISSING", "integrity_flags": flags,
        }
        rows.append(row)
        bucket = totals[category_code]
        bucket["quantity"] += qty
        bucket["item_count"] += 1
        if cost_value is not None:
            bucket["cost_value"] += cost_value
        else:
            bucket["missing_cost_count"] += 1
        if selling_value is not None:
            bucket["expected_selling_value"] += selling_value
        else:
            bucket["missing_selling_price_count"] += 1
        if profit is not None:
            bucket["expected_gross_profit"] += profit
        if qty < ZERO:
            bucket["negative_quantity_count"] += 1

    # Catalog items with no balance row still appear at an explicit zero
    # quantity. They cannot be assigned to a store without a stored location,
    # so the report uses the configured direct-sale / Mini Mart location when
    # present, and otherwise labels the location as unassigned.
    for item in StockItem.objects.filter(balances__isnull=True).select_related(
        "direct_sale_menu_item__category", "direct_sale_location"
    ).order_by("category", "name"):
        minimart = minimart_products.get(item.pk)
        location = (minimart.location if minimart else item.direct_sale_location)
        if minimart and location:
            row_category = "MINIMART"
        elif item.direct_sale_menu_item_id:
            row_category = "BAR" if item.direct_sale_menu_item.category.service_area == "BAR" else "KITCHEN"
        elif "BAR" in (item.category or "").upper():
            row_category = "BAR"
        elif "KITCHEN" in (item.category or "").upper() or "RECIPE" in (item.category or "").upper():
            row_category = "KITCHEN"
        else:
            row_category = "OTHER"
        if category != "ALL" and row_category != category:
            continue
        currency = str(item.currency or "NGN").upper()
        supported_currency = currency == "NGN"
        cost = Decimal(item.standard_cost) if item.standard_cost and item.standard_cost > ZERO else None
        sell = item.unit_selling_price
        price_basis = "STOCK_ITEM" if sell is not None else ""
        if sell is None and minimart and location and minimart.location_id == location.pk:
            sell, price_basis = minimart.selling_price, "MINIMART_RETAIL"
        if sell is None and item.is_direct_sale_configured and location and item.direct_sale_location_id == location.pk:
            sell = item.direct_sale_menu_item.base_price / item.direct_sale_quantity
            price_basis = "DIRECT_SALE_MENU_PER_BASE_UNIT"
        flags = []
        if cost is None: flags.append("MISSING_COST_PRICE")
        if sell is None: flags.append("MISSING_SELLING_PRICE")
        if not supported_currency:
            flags.append("UNSUPPORTED_CURRENCY_" + currency)
            cost = sell = None
        row = {
            "item_id": item.pk, "sku": item.sku, "item_name": item.name,
            "stock_category": row_category, "location_code": location.code if location else "UNASSIGNED",
            "location_name": location.name if location else "Unassigned",
            "quantity": ZERO.quantize(QTY), "unit": item.base_unit, "item_currency": currency,
            "unit_cost_price": _money(cost), "total_cost_value": _money(ZERO if cost is not None else None),
            "unit_selling_price": _money(sell),
            "total_expected_selling_value": _money(ZERO if sell is not None else None),
            "expected_gross_profit": _money(ZERO if cost is not None and sell is not None else None),
            "cost_basis": "STANDARD_COST" if cost is not None else "MISSING",
            "selling_price_basis": price_basis or "MISSING", "integrity_flags": flags,
        }
        rows.append(row)
        bucket = totals[row_category]
        bucket["item_count"] += 1
        if cost is None: bucket["missing_cost_count"] += 1
        if sell is None: bucket["missing_selling_price_count"] += 1

    category_totals = {}
    for name, total in totals.items():
        category_totals[name] = {
            **total,
            "cost_value": _money(total["cost_value"]),
            "expected_selling_value": _money(total["expected_selling_value"]),
            "expected_gross_profit": _money(total["expected_gross_profit"]),
            "quantity": total["quantity"].quantize(QTY),
            "totals_are_partial": bool(total["missing_cost_count"] or total["missing_selling_price_count"]),
        }
    selected = rows
    grand = {
        "cost_value": _money(sum((r["total_cost_value"] or ZERO for r in selected), ZERO)),
        "expected_selling_value": _money(sum((r["total_expected_selling_value"] or ZERO for r in selected), ZERO)),
        "expected_gross_profit": _money(sum((r["expected_gross_profit"] or ZERO for r in selected), ZERO)),
        "quantity": sum((r["quantity"] for r in selected), ZERO).quantize(QTY),
        "item_count": len(selected),
        "missing_cost_count": sum(1 for r in selected if r["unit_cost_price"] is None),
        "missing_selling_price_count": sum(1 for r in selected if r["unit_selling_price"] is None),
        "negative_quantity_count": sum(1 for r in selected if "NEGATIVE_STOCK" in r["integrity_flags"]),
        "unsupported_currency_count": sum(1 for r in selected if any(flag.startswith("UNSUPPORTED_CURRENCY_") for flag in r["integrity_flags"])),
    }
    grand["totals_are_partial"] = bool(grand["missing_cost_count"] or grand["missing_selling_price_count"])
    from .category_ordering import category_rank_map, category_sort_key

    item_categories = dict(
        StockItem.objects.filter(pk__in=[r["item_id"] for r in rows]).values_list("pk", "category")
    )
    rank_map = category_rank_map()
    rows.sort(
        key=lambda r: (
            str(r.get("location_name") or "").lower(),
            category_sort_key(item_categories.get(r["item_id"], ""), rank_map),
            str(r.get("item_name") or "").lower(),
            r["item_id"],
        )
    )
    return {"category": category, "currency": "NGN", "rows": rows,
            "category_totals": category_totals, "grand_totals": grand}
