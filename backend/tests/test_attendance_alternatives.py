"""Alternative attendance: self / GPS / manager-recorded / corrections + new departments."""
from datetime import timedelta

from django.utils import timezone

from apps.accounts.capabilities import has_capability
from apps.accounts.models import User
from apps.core.utils import hotel_today
from apps.staff_operations.models import AttendanceCorrection, AttendanceRecord, AttendanceSettings
from apps.staff_operations.services.attendance_alternatives_service import (
    correct_attendance, record_manual_attendance, verify_gps,
)

from .base import BaseAPITestCase
from .factories import make_staff


class AttendanceAlternativesTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.manager = make_staff("alt-manager@test.dev", role=User.Role.MANAGER)
        self.worker = make_staff("alt-worker@test.dev", role=User.Role.HOUSEKEEPING)
        self.settings = AttendanceSettings.get_settings()
        self.settings.enable_self_attendance = False
        self.settings.enable_gps = False
        self.settings.enforce_gps_radius = False
        self.settings.enable_manager_record = True
        self.settings.save()

    def test_self_attendance_blocked_until_enabled_then_works(self):
        # Disabled: non-management self clock from a personal device is refused
        # by the Receptionist Desktop rule (original behaviour preserved).
        self.auth(self.worker)
        resp = self.client.post("/api/admin/staff-operations/attendance/clock/", {
            "action": "CLOCK_IN", "idempotency_key": "self-blocked-1",
        }, format="json")
        self.assertEqual(resp.status_code, 403, resp.content)

        # Enabled by admin: the same authenticated self clock succeeds.
        self.settings.enable_self_attendance = True
        self.settings.save()
        resp = self.client.post("/api/admin/staff-operations/attendance/clock/", {
            "action": "CLOCK_IN", "idempotency_key": "self-allowed-1",
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.data["data"]["verification_method"], "SELF")
        # Duplicate check-in is prevented (same open record).
        resp = self.client.post("/api/admin/staff-operations/attendance/clock/", {
            "action": "CLOCK_IN", "idempotency_key": "self-allowed-2",
        }, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_gps_within_and_outside_radius(self):
        self.settings.hotel_latitude = "6.5244"
        self.settings.hotel_longitude = "3.3792"
        self.settings.gps_radius_meters = 500
        self.settings.save()
        inside = verify_gps(latitude="6.5244", longitude="3.3792")
        self.assertTrue(inside["within_radius"])
        outside = verify_gps(latitude="6.6000", longitude="3.5000")
        self.assertFalse(outside["within_radius"])
        self.assertGreater(outside["distance_meters"], 500)

    def test_gps_enforcement_refuses_outside_clock(self):
        self.settings.enable_self_attendance = True
        self.settings.enable_gps = True
        self.settings.enforce_gps_radius = True
        self.settings.hotel_latitude = "6.5244"
        self.settings.hotel_longitude = "3.3792"
        self.settings.gps_radius_meters = 100
        self.settings.save()
        self.auth(self.worker)
        resp = self.client.post("/api/admin/staff-operations/attendance/clock/", {
            "action": "CLOCK_IN", "idempotency_key": "gps-outside-1",
            "latitude": "6.6000", "longitude": "3.5000",
        }, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())

    def test_manager_recorded_attendance_is_flagged_and_audited(self):
        now = timezone.now()
        record, created = record_manual_attendance(
            staff=self.worker, actor=self.manager, action="CLOCK_IN",
            occurred_at=now, reason="Worker phone unavailable at front desk.",
            idempotency_key="manual-1",
        )
        self.assertTrue(created)
        self.assertTrue(record.is_manual)
        self.assertEqual(record.verification_method, "MANUAL")
        self.assertEqual(record.recorded_by, self.manager)
        # Idempotent replay returns the same record.
        again, created2 = record_manual_attendance(
            staff=self.worker, actor=self.manager, action="CLOCK_IN",
            occurred_at=now, reason="Worker phone unavailable at front desk.",
            idempotency_key="manual-1",
        )
        self.assertFalse(created2)
        self.assertEqual(again.pk, record.pk)

    def test_manual_attendance_requires_reason_and_authority(self):
        from django.core.exceptions import ValidationError as DV
        with self.assertRaises(DV):
            record_manual_attendance(
                staff=self.worker, actor=self.manager, action="CLOCK_IN",
                occurred_at=timezone.now(), reason="short", idempotency_key="manual-short",
            )
        # Ordinary staff cannot record for others.
        from django.core.exceptions import PermissionDenied
        other = make_staff("alt-other@test.dev", role=User.Role.HOUSEKEEPING)
        with self.assertRaises(PermissionDenied):
            record_manual_attendance(
                staff=self.worker, actor=other, action="CLOCK_IN",
                occurred_at=timezone.now(), reason="Trying to clock someone else in.",
                idempotency_key="manual-forbidden",
            )

    def test_correction_preserves_original_and_records_who_why(self):
        record, _ = record_manual_attendance(
            staff=self.worker, actor=self.manager, action="CLOCK_IN",
            occurred_at=timezone.now() - timedelta(hours=2),
            reason="Initial manual clock-in for correction test.",
            idempotency_key="corr-base",
        )
        original_in = record.clock_in_at
        correction = correct_attendance(
            record=record, actor=self.manager,
            reason="Worker reported the recorded time was one hour early.",
            clock_in_at=original_in + timedelta(hours=1),
        )
        self.assertEqual(correction.before["clock_in_at"], original_in.isoformat())
        self.assertEqual(correction.after["clock_in_at"], (original_in + timedelta(hours=1)).isoformat())
        self.assertEqual(correction.corrected_by, self.manager)
        self.assertEqual(AttendanceCorrection.objects.filter(record=record).count(), 1)

    def test_supervisor_has_no_admin_privileges(self):
        supervisor = make_staff("alt-supervisor@test.dev", role=User.Role.SUPERVISOR)
        self.assertTrue(has_capability(supervisor, "attendance.manage"))
        self.assertTrue(has_capability(supervisor, "attendance.clock"))
        self.assertFalse(has_capability(supervisor, "shift.manage"))
        self.assertFalse(has_capability(supervisor, "staff.manage"))
        self.assertFalse(has_capability(supervisor, "account.manage"))
        self.assertFalse(has_capability(supervisor, "payroll.approve"))
        self.assertFalse(has_capability(supervisor, "leave.approve"))
        self.assertFalse(has_capability(supervisor, "settings.manage"))

    def test_laundry_can_clock_but_not_manage(self):
        laundry = make_staff("alt-laundry@test.dev", role=User.Role.LAUNDRY)
        self.assertTrue(has_capability(laundry, "attendance.clock"))
        self.assertFalse(has_capability(laundry, "attendance.manage"))
        self.assertFalse(has_capability(laundry, "shift.manage"))

    def test_attendance_settings_admin_only(self):
        self.auth(self.worker)
        resp = self.client.patch("/api/admin/staff-operations/attendance-settings/", {
            "enable_self_attendance": True,
        }, format="json")
        self.assertEqual(resp.status_code, 403, resp.content)
        admin = make_staff("alt-admin@test.dev", role=User.Role.ADMIN)
        self.auth(admin)
        resp = self.client.patch("/api/admin/staff-operations/attendance-settings/", {
            "enable_self_attendance": True, "grace_period_minutes": 15,
        }, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.data["data"]["enable_self_attendance"])
        self.assertEqual(resp.data["data"]["grace_period_minutes"], 15)

    def test_dashboard_reports_schedule_linked_status(self):
        self.auth(self.manager)
        resp = self.client.get("/api/admin/staff-operations/attendance/dashboard/", {
            "date": hotel_today().isoformat(),
        })
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIn("results", resp.data["data"])
        self.assertGreaterEqual(resp.data["data"]["count"], 1)
