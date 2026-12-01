"""Idempotently repair ``enquiries_enquiry`` schema drift and ensure utf8mb4 on MySQL.

1. If ``enquiries.0002_cancellation_request_workflow`` was previously marked as
   applied via ``--fake`` during the October 2026 migration squash/restore, any
   missing cancellation/refund workflow columns and indexes are added safely.
2. On MySQL/MariaDB databases originally created with 3-byte ``utf8mb3`` table
   defaults, ``enquiries_enquiry`` is converted to ``utf8mb4`` so guest names,
   WhatsApp messages, emojis, and staff notes never fail with MySQL 1366.
"""
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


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


def ensure_enquiry_schema_and_utf8mb4(apps, schema_editor):
    connection = schema_editor.connection
    table_name = "enquiries_enquiry"
    columns = _table_columns(connection, table_name)
    if not columns:
        return

    Enquiry = apps.get_model("enquiries", "Enquiry")
    Booking = apps.get_model("bookings", "Booking")
    Payment = apps.get_model("payments", "Payment")
    app_label, model_name = settings.AUTH_USER_MODEL.split(".")
    UserModel = apps.get_model(app_label, model_name)

    expected_fields = [
        (
            "enquiry_type",
            "enquiry_type",
            models.CharField(db_index=True, default="GENERAL", max_length=20),
        ),
        (
            "cancellation_reference",
            "cancellation_reference",
            models.CharField(blank=True, db_index=True, max_length=60, null=True, unique=True),
        ),
        (
            "public_access_token_hash",
            "public_access_token_hash",
            models.CharField(blank=True, db_index=True, default="", max_length=128),
        ),
        (
            "public_access_expires_at",
            "public_access_expires_at",
            models.DateTimeField(blank=True, null=True),
        ),
        (
            "booking_reference",
            "booking_reference",
            models.CharField(blank=True, db_index=True, default="", max_length=60),
        ),
        (
            "payment_reference",
            "payment_reference",
            models.CharField(blank=True, db_index=True, default="", max_length=80),
        ),
        (
            "receipt_reference",
            "receipt_reference",
            models.CharField(blank=True, default="", max_length=80),
        ),
        (
            "cancellation_reason",
            "cancellation_reason",
            models.TextField(blank=True, default=""),
        ),
        (
            "preferred_contact_method",
            "preferred_contact_method",
            models.CharField(blank=True, default="", max_length=20),
        ),
        (
            "refund_requested",
            "refund_requested",
            models.BooleanField(default=False),
        ),
        (
            "related_booking",
            "related_booking_id",
            models.ForeignKey(
                Booking,
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="cancellation_enquiries",
            ),
        ),
        (
            "related_payment",
            "related_payment_id",
            models.ForeignKey(
                Payment,
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="cancellation_enquiries",
            ),
        ),
        (
            "cancellation_status",
            "cancellation_status",
            models.CharField(db_index=True, default="NEW", max_length=30),
        ),
        (
            "refund_status",
            "refund_status",
            models.CharField(db_index=True, default="NONE", max_length=30),
        ),
        (
            "calculated_cancellation_fee",
            "calculated_cancellation_fee",
            models.DecimalField(decimal_places=2, default=0, max_digits=12),
        ),
        (
            "calculated_refund_amount",
            "calculated_refund_amount",
            models.DecimalField(decimal_places=2, default=0, max_digits=12),
        ),
        (
            "paystack_refund_reference",
            "paystack_refund_reference",
            models.CharField(blank=True, db_index=True, default="", max_length=100),
        ),
        (
            "processed_by",
            "processed_by_id",
            models.ForeignKey(
                UserModel,
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="processed_enquiries",
            ),
        ),
        (
            "processed_at",
            "processed_at",
            models.DateTimeField(blank=True, null=True),
        ),
        (
            "resolution",
            "resolution",
            models.TextField(blank=True, default=""),
        ),
        (
            "metadata",
            "metadata",
            models.JSONField(blank=True, default=dict),
        ),
        (
            "email_events",
            "email_events",
            models.JSONField(blank=True, default=dict),
        ),
    ]

    for attr_name, col_name, field in expected_fields:
        if col_name not in columns:
            field.set_attributes_from_name(attr_name)
            schema_editor.add_field(Enquiry, field)

    constraints = _table_constraints(connection, table_name)
    expected_indexes = [
        models.Index(fields=["enquiry_type", "status"], name="enquiries_e_enquiry_5d4994_idx"),
        models.Index(fields=["cancellation_status", "refund_status"], name="enquiries_e_cancell_3fb2ee_idx"),
        models.Index(fields=["booking_reference"], name="enquiries_e_booking_09324e_idx"),
        models.Index(fields=["payment_reference"], name="enquiries_e_payment_0e8fec_idx"),
    ]
    for index in expected_indexes:
        if index.name not in constraints:
            try:
                schema_editor.add_index(Enquiry, index)
            except Exception:
                pass

    if connection.vendor == "mysql":
        schema_editor.execute(
            "ALTER TABLE `enquiries_enquiry` "
            "CONVERT TO CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
        )


def reverse_utf8mb4(apps, schema_editor):
    if schema_editor.connection.vendor != "mysql":
        return
    schema_editor.execute(
        "ALTER TABLE `enquiries_enquiry` "
        "CONVERT TO CHARACTER SET utf8mb3 COLLATE utf8mb3_unicode_ci"
    )


class Migration(migrations.Migration):
    # MySQL/MariaDB DDL commits implicitly and cannot run inside an atomic block.
    atomic = False

    dependencies = [
        ("bookings", "0002_guest_access_token"),
        ("payments", "0002_refunds_and_partial_refund_status"),
        ("enquiries", "0002_cancellation_request_workflow"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(ensure_enquiry_schema_and_utf8mb4, reverse_utf8mb4),
    ]
