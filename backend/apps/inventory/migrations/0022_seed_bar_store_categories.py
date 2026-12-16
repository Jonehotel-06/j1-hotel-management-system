"""Seed the initial configurable Bar Store category order.

Idempotent: uses ``get_or_create`` keyed by ``normalized_name`` so running this
migration on a database where an administrator has already configured or renamed
categories will not overwrite custom order values.

Keep "Soft Drinks & Energy Drinks" (4) and "Energy Drinks" (5) separate as
required by hotel operations.
"""
from django.db import migrations


INITIAL_BAR_STORE_CATEGORIES = (
    (1, "Beer & Stout"),
    (2, "Malt Drink"),
    (3, "Juices, Yoghurt & Milk"),
    (4, "Soft Drinks & Energy Drinks"),
    (5, "Energy Drinks"),
    (6, "J One Palm Wine"),
    (7, "Wines & Champagne"),
    (8, "Spirits & Liquor"),
)


def seed_categories(apps, schema_editor):
    StockCategory = apps.get_model("inventory", "StockCategory")
    for sort_order, name in INITIAL_BAR_STORE_CATEGORIES:
        normalized = " ".join(name.strip().split()).lower()
        StockCategory.objects.get_or_create(
            normalized_name=normalized,
            defaults={
                "name": name,
                "service_area": "BAR",
                "sort_order": sort_order,
                "is_active": True,
                "description": "Default Bar Store category order.",
            },
        )


def unseed_categories(apps, schema_editor):
    StockCategory = apps.get_model("inventory", "StockCategory")
    normalized_names = [
        " ".join(name.strip().split()).lower()
        for _, name in INITIAL_BAR_STORE_CATEGORIES
    ]
    StockCategory.objects.filter(
        normalized_name__in=normalized_names,
        description="Default Bar Store category order.",
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0021_stockcategory"),
    ]

    operations = [
        migrations.RunPython(seed_categories, unseed_categories),
    ]
