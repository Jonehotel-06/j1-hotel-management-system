"""Grant accountants their own cash drawer (cash_session.open / close).

WHY THIS MIGRATION EXISTS
=========================
``ACCOUNTANT`` holds ``payment.capture``, ``expense.manage``, and
``payroll.manage``, all of which enforce that cash movements land in the
acting staff member's *own* ``OPEN`` ``CashSession`` (checked against
``cashier_id == actor.pk``). Previously ``ACCOUNTS_MANAGER`` held
``cash_session.open`` and ``cash_session.close``, while ``ACCOUNTANT`` did
not — so an accountant could not open their own drawer on Payments,
Accounting, or Payroll.

The grants added here are strictly the accountant's own drawer operations:

* ``cash_session.open`` / ``cash_session.close`` remain bound to
  ``cashier == request.user`` in ``cash_session_service``;
* variance review stays separate under ``payment.refund.approve``;
* no existing grant is revoked.

The reverse deletes ONLY the grants created by this migration, tracked through
an audit marker.
"""
from django.db import migrations

ACTION = "ACCOUNTANT_CASH_SESSION_CAPABILITY_0039"
CAPABILITY_CODES = ("cash_session.open", "cash_session.close")
ROLES = ("ACCOUNTANT",)


def forwards(apps, schema_editor):
    Capability = apps.get_model("accounts", "Capability")
    RoleCapability = apps.get_model("accounts", "RoleCapability")
    AuditLog = apps.get_model("audit", "AuditLog")
    db = schema_editor.connection.alias

    created_pks = []
    missing_capabilities = []
    for code in CAPABILITY_CODES:
        capability = Capability.objects.using(db).filter(code=code).first()
        if capability is None:
            missing_capabilities.append(code)
            continue
        for role in ROLES:
            grant, created = RoleCapability.objects.using(db).get_or_create(
                role=role, capability=capability,
            )
            if created:
                created_pks.append(grant.pk)

    AuditLog.objects.using(db).create(
        action=ACTION,
        object_type="accounts.rolecapability",
        object_id=",".join(str(pk) for pk in created_pks),
        metadata={
            "capabilities": list(CAPABILITY_CODES),
            "roles": list(ROLES),
            "created_pks": created_pks,
            "missing_capabilities": missing_capabilities,
            "reason": "Accountants must be able to open and close their own cash drawer for cash collections, expenses, and payroll.",
        },
    )


def backwards(apps, schema_editor):
    RoleCapability = apps.get_model("accounts", "RoleCapability")
    AuditLog = apps.get_model("audit", "AuditLog")
    db = schema_editor.connection.alias

    marker = AuditLog.objects.using(db).filter(action=ACTION).order_by("-pk").first()
    created_pks = []
    if marker:
        raw = (marker.metadata or {}).get("created_pks") or []
        created_pks = [int(pk) for pk in raw if str(pk).isdigit()]
    if created_pks:
        RoleCapability.objects.using(db).filter(pk__in=created_pks).delete()
    if marker:
        marker.delete()


class Migration(migrations.Migration):
    dependencies = [("accounts", "0038_management_tier_guest_amenity_breakfast")]

    operations = [migrations.RunPython(forwards, backwards)]
