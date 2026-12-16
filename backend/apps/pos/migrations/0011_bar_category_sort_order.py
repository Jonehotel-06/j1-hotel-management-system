"""Align existing Bar POS MenuCategory rows with the initial category order.

Does NOT create empty categories — only updates ``sort_order`` on existing
``MenuCategory`` rows whose name matches one of the 8 approved Bar Store
categories (case-insensitive) in the ``BAR`` service area. Safe and idempotent.
"""
from django.db import migrations


INITIAL_BAR_CATEGORY_ORDER = (
    (1, "Beer & Stout"),
    (2, "Malt Drink"),
    (3, "Juices, Yoghurt & Milk"),
    (4, "Soft Drinks & Energy Drinks"),
    (5, "Energy Drinks"),
    (6, "J One Palm Wine"),
    (7, "Wines & Champagne"),
    (8, "Spirits & Liquor"),
)


def apply_bar_category_order(apps, schema_editor):
    MenuCategory = apps.get_model("pos", "MenuCategory")
    for sort_order, name in INITIAL_BAR_CATEGORY_ORDER:
        MenuCategory.objects.filter(
            service_area="BAR",
            name__iexact=name,
        ).update(sort_order=sort_order)


def revert_bar_category_order(apps, schema_editor):
    # Reset only rows matching the exact seeded positions back to neutral 0
    # without touching unrelated POS categories.
    MenuCategory = apps.get_model("pos", "MenuCategory")
    for sort_order, name in INITIAL_BAR_CATEGORY_ORDER:
        MenuCategory.objects.filter(
            service_area="BAR",
            name__iexact=name,
            sort_order=sort_order,
        ).update(sort_order=0)


class Migration(migrations.Migration):

    dependencies = [
        ("pos", "0010_alter_postender_method"),
    ]

    operations = [
        migrations.RunPython(apply_bar_category_order, revert_bar_category_order),
    ]
