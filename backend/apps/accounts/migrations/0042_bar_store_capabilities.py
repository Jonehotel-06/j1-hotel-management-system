"""Seed Bar Store stock-account capabilities and explicit role grants.

The Bar Store daily stock account (bin card) has three authority atoms,
deliberately split like the inventory workspace:

* ``bar_store.view``      — see the stock account, its sessions and history;
* ``bar_store.operate``   — open/close sessions, record complimentary items
                            and damages, post authorised corrections;
* ``bar_store.adjust.approve`` — management authorisation for complimentary
                            items, damages, reconciliations and corrections.

Grants follow the existing matrix (``ROLE_CAPABILITY_CODES``): management
holds all three; the Store Keeper (and its retired alias Inventory Clerk) and
the bar floor (Waiters/Waitresses, retired Bar Manager / Bartender titles)
keep the account running day to day; Procurement sees it read-only like the
rest of inventory. The Administrator receives every capability by
construction and is not seeded here.

This migration grants ADDITIVE permissions only — no existing capability row
is touched, widened or removed.
"""
from django.db import migrations

CAPABILITIES = (
    (
        "bar_store.view",
        "View Bar Store stock account",
        "Bar Store",
        "View the Bar Store daily stock sessions, bin-card figures, stock history and session summaries.",
    ),
    (
        "bar_store.operate",
        "Operate Bar Store stock account",
        "Bar Store",
        "Open and close Bar Store stock sessions and record complimentary items, damages and stock corrections.",
    ),
    (
        "bar_store.adjust.approve",
        "Approve Bar Store stock adjustments",
        "Bar Store",
        "Authorise complimentary items, damages, physical-stock reconciliations and stock corrections.",
    ),
)

#: Which persisted roles receive which codes. Exact, per capability — the
#: approvers' authority is never implied by an operational title.
ROLE_GRANTS = {
    "bar_store.view": (
        "GENERAL_MANAGER", "MANAGER", "STOREKEEPER", "INVENTORY_CLERK",
        "PROCUREMENT_OFFICER", "WAITER", "BAR_MANAGER", "BARTENDER",
    ),
    "bar_store.operate": (
        "GENERAL_MANAGER", "MANAGER", "STOREKEEPER", "INVENTORY_CLERK",
        "WAITER", "BAR_MANAGER", "BARTENDER",
    ),
    "bar_store.adjust.approve": ("GENERAL_MANAGER", "MANAGER"),
}


def seed(apps, schema_editor):
    Capability = apps.get_model("accounts", "Capability")
    RoleCapability = apps.get_model("accounts", "RoleCapability")
    for code, name, category, description in CAPABILITIES:
        capability, _ = Capability.objects.update_or_create(
            code=code,
            defaults={
                "name": name, "category": category,
                "description": description, "is_active": True,
            },
        )
        for role in ROLE_GRANTS[code]:
            RoleCapability.objects.get_or_create(role=role, capability=capability)


def unseed(apps, schema_editor):
    RoleCapability = apps.get_model("accounts", "RoleCapability")
    Capability = apps.get_model("accounts", "Capability")
    codes = [code for code, *_ in CAPABILITIES]
    RoleCapability.objects.filter(capability__code__in=codes).delete()
    Capability.objects.filter(code__in=codes).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0041_rooms_inspection_capabilities"),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
