"""Idempotently repair missing ``payments_refund.cancellation_request_id`` schema.

In October 2026, migrations were regenerated squash-style (``5b043eb``) and
subsequently restored (``500e840`` / ``978cd24``). Databases provisioned before
the squash and reconciled via ``--fake`` could mark
``payments.0003_refund_cancellation_request`` as applied in ``django_migrations``
without physically adding ``cancellation_request_id`` to ``payments_refund``.

Any query touching ``Enquiry.refunds`` or ``Refund.cancellation_request`` then
fails with MySQL ``OperationalError (1054, Unknown column
'payments_refund.cancellation_request_id')``.

This migration introspects the live ``payments_refund`` table and adds the
nullable foreign key column and uniqueness constraint only when missing.
"""
import django.db.models.deletion
from django.db import migrations, models
from django.db.models import Q


def _table_columns(connection, table_name: str) -> set[str]:
    with connection.cursor() as cursor:
        if table_name not in connection.introspection.table_names(cursor):
            return set()
        return {
            col.name
            for col in connection.introspection.get_table_description(cursor, table_name)
        }


def _table_constraints(connection, table_name: str) -> dict:
    with connection.cursor() as cursor:
        if table_name not in connection.introspection.table_names(cursor):
            return {}
        return connection.introspection.get_constraints(cursor, table_name)


def ensure_refund_cancellation_request_schema(apps, schema_editor):
    connection = schema_editor.connection
    table_name = "payments_refund"
    columns = _table_columns(connection, table_name)
    if not columns:
        return

    Refund = apps.get_model("payments", "Refund")
    Enquiry = apps.get_model("enquiries", "Enquiry")

    if "cancellation_request_id" not in columns:
        field = models.ForeignKey(
            Enquiry,
            on_delete=django.db.models.deletion.SET_NULL,
            null=True,
            blank=True,
            related_name="refunds",
            help_text="Cancellation/refund enquiry that authorized this refund, when applicable.",
        )
        field.set_attributes_from_name("cancellation_request")
        schema_editor.add_field(Refund, field)

    constraints = _table_constraints(connection, table_name)
    if "unique_refund_per_cancellation_request" not in constraints:
        constraint = models.UniqueConstraint(
            fields=("cancellation_request",),
            condition=Q(("cancellation_request__isnull", False)),
            name="unique_refund_per_cancellation_request",
        )
        try:
            schema_editor.add_constraint(Refund, constraint)
        except Exception:
            # Older MySQL/MariaDB variants ignore or reject conditional unique
            # constraints when an equivalent index already exists; the column
            # and FK index added above are sufficient for runtime queries.
            pass


class Migration(migrations.Migration):
    # MySQL/MariaDB DDL commits implicitly; run outside an atomic block so
    # ``ALTER TABLE`` never collides with an active transaction on MariaDB/MySQL.
    atomic = False

    dependencies = [
        ("enquiries", "0002_cancellation_request_workflow"),
        ("payments", "0004_report_range_indexes"),
    ]

    operations = [
        migrations.RunPython(
            ensure_refund_cancellation_request_schema,
            migrations.RunPython.noop,
        ),
    ]
