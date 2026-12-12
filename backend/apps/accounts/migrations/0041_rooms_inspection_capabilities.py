"""Seed scoped Rooms Inspection capabilities without a generic staff role."""
from django.db import migrations

CAPABILITIES = (
    ("rooms_inspection.view", "View occupied rooms for inspection", "View room numbers and limited occupancy facts for room checks."),
    ("rooms_inspection.report", "Submit room inspection reports", "Submit append-only inspection and suspected occupancy discrepancy reports."),
    ("rooms_inspection.review", "Review room inspection reports", "Review inspection reports and update follow-up status only; grant explicitly per user."),
)


def seed_capabilities(apps, schema_editor):
    Capability = apps.get_model("accounts", "Capability")
    db = schema_editor.connection.alias
    for code, name, description in CAPABILITIES:
        Capability.objects.using(db).get_or_create(
            code=code,
            defaults={"name": name, "category": "Rooms Inspection", "description": description, "is_active": True},
        )


def preserve_capabilities_on_rollback(apps, schema_editor):
    # Keep capability history and any individual grants; revoking the API
    # change should not silently erase audit-referenced permission records.
    pass


class Migration(migrations.Migration):
    dependencies = [("accounts", "0040_minimart_return_receipt_capabilities")]
    operations = [migrations.RunPython(seed_capabilities, preserve_capabilities_on_rollback)]
