"""Shared, configurable category ordering for Inventory and the Bar Store.

The ordering is database-backed via :class:`~apps.inventory.models.StockCategory`
so administrators and storekeepers can reorder or add categories without code
changes. Items whose free-text ``category`` has no configured entry sort
alphabetically after all configured categories; uncategorized items sort last.
"""
from __future__ import annotations

from django.db.models import Case, IntegerField, Value, When
from django.db.models.functions import Lower, Trim

# Authoritative initial Bar Store category sequence requested by operations.
# Keep "Soft Drinks & Energy Drinks" and "Energy Drinks" as separate entries.
INITIAL_BAR_STORE_CATEGORIES: tuple[str, ...] = (
    "Beer & Stout",
    "Malt Drink",
    "Juices, Yoghurt & Milk",
    "Soft Drinks & Energy Drinks",
    "Energy Drinks",
    "J One Palm Wine",
    "Wines & Champagne",
    "Spirits & Liquor",
)

UNCONFIGURED_RANK = 10000
UNCATEGORIZED_RANK = 20000


def normalize_category_name(value: str | None) -> str:
    """Case-insensitive canonical key for matching free-text StockItem categories."""
    return " ".join(str(value or "").strip().split()).lower()


def category_rank_map(*, include_inactive: bool = False) -> dict[str, int]:
    """Return ``{normalized_name: sort_order}`` from ``StockCategory``."""
    from apps.inventory.models import StockCategory

    qs = StockCategory.objects.all()
    if not include_inactive:
        qs = qs.filter(is_active=True)
    ranks: dict[str, int] = {}
    for row in qs.order_by("sort_order", "name", "pk").values("normalized_name", "sort_order"):
        key = row["normalized_name"]
        if key and key not in ranks:
            ranks[key] = int(row["sort_order"])
    return ranks


def category_sort_key(category_name: str | None, rank_map: dict[str, int] | None = None) -> tuple[int, int, str]:
    """Return a stable Python sort key respecting configured ``sort_order``."""
    key = normalize_category_name(category_name)
    if not key:
        return (2, UNCATEGORIZED_RANK, "")
    ranks = category_rank_map() if rank_map is None else rank_map
    if key in ranks:
        return (0, ranks[key], key)
    return (1, UNCONFIGURED_RANK, key)


def category_order_expression(field_name: str = "category", rank_map: dict[str, int] | None = None):
    """Build a Django ``Case`` expression ordering a free-text category field."""
    ranks = category_rank_map() if rank_map is None else rank_map
    norm_alias = Lower(Trim(field_name))
    whens = [When(**{f"{field_name}__iexact": key}, then=Value(rank)) for key, rank in ranks.items()]
    whens.append(When(**{f"{field_name}__exact": ""}, then=Value(UNCATEGORIZED_RANK)))
    whens.append(When(**{f"{field_name}__isnull": True}, then=Value(UNCATEGORIZED_RANK)))
    return Case(*whens, default=Value(UNCONFIGURED_RANK), output_field=IntegerField()), norm_alias
