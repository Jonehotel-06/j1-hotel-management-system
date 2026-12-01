"""Regression tests for Staff Console Enquiries, CORS headers, and schema-drift resilience."""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase

from apps.accounts.models import User
from apps.enquiries.models import Enquiry
from apps.payments.models import Payment, Refund
from apps.payments.schema_compat import (
    clear_refund_schema_cache,
    refund_has_cancellation_request_column,
)

from .base import BaseAPITestCase
from .factories import make_booking, make_guest, make_room, make_room_type, make_staff


class EnquiriesAdminAndSchemaDriftTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        clear_refund_schema_cache()
        self.admin = make_staff(role=User.Role.ADMIN, email="owner-enquiries@example.com")
        self.gm = make_staff(role=User.Role.GENERAL_MANAGER, email="gm-enquiries@example.com")
        self.receptionist = make_staff(role=User.Role.RECEPTIONIST, email="desk-enquiries@example.com")
        self.housekeeper = make_staff(role=User.Role.HOUSEKEEPING, email="hk-enquiries@example.com")

        self.room_type = make_room_type(name="Executive Suite", price="45000.00")
        self.room = make_room(room_type=self.room_type, number="305")
        self.guest = make_guest(email="guest-enq@example.com", first_name="Ada", last_name="Okafor")
        self.booking = make_booking(
            guest=self.guest,
            room_type=self.room_type,
            rooms=[self.room],
            total="45000.00",
            amount_paid="45000.00",
        )
        self.payment = Payment.objects.create(
            booking=self.booking,
            reference="J1P-ENQ-0001",
            provider=Payment.Provider.PAYSTACK,
            amount=Decimal("45000.00"),
            currency="NGN",
            status=Payment.Status.SUCCESS,
            transaction_id="99887766",
        )

    def tearDown(self):
        clear_refund_schema_cache()
        super().tearDown()

    def test_cors_allow_headers_include_device_token_and_department(self):
        allowed = {h.lower() for h in settings.CORS_ALLOW_HEADERS}
        self.assertIn("x-jone-device-token", allowed)
        self.assertIn("x-jone-department", allowed)
        self.assertIn("x-jone-terminal", allowed)
        self.assertIn("x-jone-desktop-key", allowed)

    def test_admin_enquiries_empty_and_populated_list_detail_and_patch(self):
        self.auth(self.admin)
        empty_res = self.client.get("/api/admin/enquiries/")
        self.assertEqual(empty_res.status_code, 200)
        self.assertEqual(empty_res.json()["data"], [])

        # Create a general enquiry with 4-byte emoji/unicode content via public endpoint
        create_res = self.client.post(
            "/api/enquiries/",
            {
                "name": "Chinedu Nwosu",
                "email": "chinedu@example.com",
                "phone": "+2348012345678",
                "subject": "Airport pickup & late arrival 🙏🏽✈️",
                "message": "Hello team, arriving at 11:30 PM from Lagos — can a driver pick us up?",
            },
            format="json",
        )
        self.assertEqual(create_res.status_code, 201)

        # Create a structured cancellation enquiry
        cancel_res = self.client.post(
            "/api/enquiries/",
            {
                "name": "Ada Okafor",
                "email": "guest-enq@example.com",
                "phone": "+2348098765432",
                "subject": "Cancellation / Refund Request",
                "enquiry_type": "CANCELLATION",
                "booking_reference": self.booking.booking_reference,
                "payment_reference": self.payment.reference,
                "cancellation_reason": "Flight rescheduled to next week.",
                "message": "Please help cancel my reservation and process my refund.",
                "refund_requested": True,
            },
            format="json",
        )
        self.assertEqual(cancel_res.status_code, 201)

        # Authorized roles can list enquiries with X-Jone-Department header
        for staff_user, dept in (
            (self.admin, "MANAGEMENT"),
            (self.gm, "MANAGEMENT"),
            (self.receptionist, "RECEPTION"),
        ):
            self.auth(staff_user)
            res = self.client.get(
                "/api/admin/enquiries/?page=1&page_size=25",
                HTTP_X_JONE_DEPARTMENT=dept,
            )
            self.assertEqual(res.status_code, 200)
            payload = res.json()
            self.assertTrue(payload["success"])
            self.assertEqual(len(payload["data"]), 2)
            self.assertIn("pagination", payload)

        # Unauthorized department role receives clean 403, never 500
        self.auth(self.housekeeper)
        denied = self.client.get("/api/admin/enquiries/")
        self.assertEqual(denied.status_code, 403)

        # Detail + PATCH status/notes
        self.auth(self.receptionist)
        general = Enquiry.objects.filter(enquiry_type=Enquiry.EnquiryType.GENERAL).first()
        detail_res = self.client.get(f"/api/admin/enquiries/{general.pk}/")
        self.assertEqual(detail_res.status_code, 200)
        self.assertIn("🙏🏽", detail_res.json()["data"]["subject"])

        patch_res = self.client.patch(
            f"/api/admin/enquiries/{general.pk}/",
            {"status": "IN_PROGRESS", "internal_notes": "Driver notified for 11:30 PM."},
            format="json",
        )
        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(patch_res.json()["data"]["status"], "IN_PROGRESS")
        self.assertEqual(patch_res.json()["data"]["internal_notes"], "Driver notified for 11:30 PM.")

    def test_enquiries_and_refunds_survive_missing_cancellation_request_column(self):
        """Simulate historical payments.0003 fake-migration drift (missing cancellation_request_id)."""
        cancel_enq = Enquiry.objects.create(
            name="Ada Okafor",
            email="guest-enq@example.com",
            subject="Cancellation / Refund Request",
            message="Need to cancel.",
            enquiry_type=Enquiry.EnquiryType.CANCELLATION,
            cancellation_reference="J1C-DRIFT-0001",
            booking_reference=self.booking.booking_reference,
            payment_reference=self.payment.reference,
            related_booking=self.booking,
            related_payment=self.payment,
            refund_requested=True,
        )
        Refund.objects.create(
            booking=self.booking,
            payment=self.payment,
            amount=Decimal("40500.00"),
            currency="NGN",
            status=Refund.Status.PROCESSED,
            paystack_transaction_reference=self.payment.reference,
            paystack_refund_reference="RF-DRIFT-01",
            metadata={"cancellation_reference": "J1C-DRIFT-0001"},
        )

        self.auth(self.admin)
        with patch(
            "apps.payments.schema_compat.refund_has_cancellation_request_column",
            return_value=False,
        ):
            list_res = self.client.get("/api/admin/enquiries/")
            self.assertEqual(list_res.status_code, 200)
            rows = list_res.json()["data"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["refund_detail"]["paystack_refund_reference"], "RF-DRIFT-01")
            self.assertEqual(rows[0]["related_payment_detail"]["refunded_amount"], "40500.00")

            detail_res = self.client.get(f"/api/admin/enquiries/{cancel_enq.pk}/")
            self.assertEqual(detail_res.status_code, 200)
            self.assertEqual(detail_res.json()["data"]["refund_detail"]["status"], "PROCESSED")

            review_res = self.client.post(
                f"/api/admin/enquiries/{cancel_enq.pk}/review/",
                {"notes": "Verified booking and payment."},
                format="json",
            )
            self.assertEqual(review_res.status_code, 200)
            self.assertEqual(review_res.json()["data"]["cancellation_status"], "UNDER_REVIEW")

            refunds_res = self.client.get("/api/admin/payments/refunds/?search=RF-DRIFT-01")
            self.assertEqual(refunds_res.status_code, 200)
            refund_rows = refunds_res.json()["data"]
            self.assertEqual(len(refund_rows), 1)
            self.assertEqual(refund_rows[0]["cancellation_reference"], "J1C-DRIFT-0001")


class RefundSchemaRepairMigrationTests(TransactionTestCase):
    def test_migration_0005_repairs_dropped_cancellation_request_column(self):
        from importlib import import_module
        from django.apps import apps as django_apps

        mig = import_module(
            "apps.payments.migrations.0005_ensure_refund_cancellation_request_schema"
        )
        clear_refund_schema_cache()
        self.assertTrue(refund_has_cancellation_request_column())

        with connection.cursor() as cursor:
            cursor.execute("DROP INDEX IF EXISTS unique_refund_per_cancellation_request")
            # Drop auto-created FK index on SQLite before dropping column
            cursor.execute("PRAGMA index_list('payments_refund')")
            for idx in cursor.fetchall():
                idx_name = idx[1]
                cursor.execute(f"PRAGMA index_info('{idx_name}')")
                cols = [r[2] for r in cursor.fetchall()]
                if "cancellation_request_id" in cols:
                    cursor.execute(f'DROP INDEX IF EXISTS "{idx_name}"')
            cursor.execute("ALTER TABLE payments_refund DROP COLUMN cancellation_request_id")

        clear_refund_schema_cache()
        self.assertFalse(refund_has_cancellation_request_column())

        with connection.schema_editor() as schema_editor:
            mig.ensure_refund_cancellation_request_schema(django_apps, schema_editor)

        clear_refund_schema_cache()
        self.assertTrue(refund_has_cancellation_request_column())
