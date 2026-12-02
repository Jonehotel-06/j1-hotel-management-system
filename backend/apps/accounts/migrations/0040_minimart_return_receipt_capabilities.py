"""Seed Mini Mart return/refund/receipt capabilities and explicit role grants.

Mini Mart is a reception retail surface, not the bar/restaurant POS.  Its
return authority therefore gets its own capability atoms and is granted to
the same roles that may use the Mini Mart till.  Crucially, this migration
does NOT grant ``pos.return.record`` or ``pos.return.refund``: the existing
bar/restaurant return API keeps its current management/POS-only boundary.
"""
from django.db import migrations

CAPABILITIES = (
    (
        "minimart.return.record",
        "Record Mini Mart returns",
        "Mini Mart",
        "Record stock and bill corrections for goods returned against a Mini Mart sale.",
    ),
    (
        "minimart.return.refund",
        "Refund Mini Mart returns",
        "Mini Mart",
        "Pay a Mini Mart return refund through the controlled cash/provider workflow.",
    ),
    (
        "minimart.receipt.print",
        "Print Mini Mart receipts",
        "Mini Mart",
        "Issue an authoritative thermal receipt for a Mini Mart sale.",
    ),
)

ROLES = ("GENERAL_MANAGER", "MANAGER", "RECEPTIONIST")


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
        for role in ROLES:
            RoleCapability.objects.get_or_create(role=role, capability=capability)


def unseed(apps, schema_editor):
    RoleCapability = apps.get_model("accounts", "RoleCapability")
    Capability = apps.get_model("accounts", "Capability")
    codes = [code for code, *_ in CAPABILITIES]
    RoleCapability.objects.filter(capability__code__in=codes).delete()
    Capability.objects.filter(code__in=codes).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0039_add_supervisor_laundry_roles"),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
