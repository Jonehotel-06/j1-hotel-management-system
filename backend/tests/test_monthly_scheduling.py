"""Monthly scheduling + schedule-linked attendance status (additive feature tests)."""
from datetime import date, time, timedelta

from django.utils import timezone

from apps.accounts.models import User
from apps.core.utils import hotel_today
from apps.staff_operations.models import (
    AttendanceSettings, MonthlySchedule, MonthlyScheduleEntry, PublicHoliday,
    ShiftAssignment, ShiftPattern, ShiftTemplate,
)
from apps.staff_operations.services.monthly_schedule_service import (
    attendance_status_for_day, generate_monthly_schedule, publish_monthly_schedule,
)

from .base import BaseAPITestCase
from .factories import make_staff


class MonthlySchedulingTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.manager = make_staff("sched-manager@test.dev", role=User.Role.MANAGER)
        self.worker = make_staff("sched-worker@test.dev", role=User.Role.HOUSEKEEPING)
        self.template = ShiftTemplate.objects.create(
            code="DAY", name="Day shift", department="HOUSEKEEPING",
            start_time=time(8, 0), end_time=time(17, 0),
        )

    def _schedule(self, year=None, month=None):
        today = hotel_today()
        year = year or today.year
        month = month or today.month
        return MonthlySchedule.objects.create(
            reference=f"MSCH-TEST-{year}-{month:02d}", year=year, month=month,
            department="", created_by=self.manager,
        )

    def test_simple_patterns_expand_correctly(self):
        p21 = ShiftPattern(code="P21", name="2 on 1 off", mode="SIMPLE", work_days=2, rest_days=1)
        self.assertEqual(p21.cycle(), ["WORK", "WORK", "OFF"])
        self.assertTrue(p21.is_work_day(0))
        self.assertTrue(p21.is_work_day(1))
        self.assertFalse(p21.is_work_day(2))
        self.assertTrue(p21.is_work_day(3))

        p52 = ShiftPattern(code="P52", name="5 on 2 off", mode="SIMPLE", work_days=5, rest_days=2)
        self.assertEqual(len(p52.cycle()), 7)
        self.assertFalse(p52.is_work_day(5))
        self.assertFalse(p52.is_work_day(6))
        self.assertTrue(p52.is_work_day(7))

        custom = ShiftPattern(code="CUST", name="Custom", mode="CUSTOM",
                              custom_sequence=["WORK", "OFF", "WORK", "OFF", "OFF"])
        self.assertEqual(custom.cycle(), ["WORK", "OFF", "WORK", "OFF", "OFF"])

    def test_generate_and_publish_materialises_shifts(self):
        schedule = self._schedule()
        pattern = ShiftPattern.objects.create(
            code="P31", name="3 on 1 off", mode="SIMPLE", work_days=3, rest_days=1,
            default_template=self.template,
        )
        summary = generate_monthly_schedule(schedule=schedule, actor=self.manager, patterns=[pattern])
        self.assertGreater(summary["created"], 0)
        work_entries = MonthlyScheduleEntry.objects.filter(schedule=schedule, staff=self.worker, day_type="WORK")
        off_entries = MonthlyScheduleEntry.objects.filter(schedule=schedule, staff=self.worker, day_type="OFF")
        self.assertGreater(work_entries.count(), 0)
        self.assertGreater(off_entries.count(), 0)

        result = publish_monthly_schedule(schedule=schedule, actor=self.manager)
        self.assertEqual(result["conflicts"], [])
        self.assertGreater(result["created"], 0)
        schedule.refresh_from_db()
        self.assertEqual(schedule.status, MonthlySchedule.Status.PUBLISHED)
        self.assertIsNotNone(schedule.published_at)
        # Published WORK days are ordinary ShiftAssignments (attendance/payroll compatible).
        self.assertGreater(
            ShiftAssignment.objects.filter(staff=self.worker, monthly_schedule=schedule, status="SCHEDULED").count(), 0
        )
        # Re-publish is idempotent.
        again = publish_monthly_schedule(schedule=schedule, actor=self.manager)
        self.assertTrue(again["already_published"])

    def test_manual_override_preserved_on_regeneration(self):
        schedule = self._schedule()
        pattern = ShiftPattern.objects.create(
            code="P21B", name="2 on 1 off", mode="SIMPLE", work_days=2, rest_days=1,
            default_template=self.template,
        )
        generate_monthly_schedule(schedule=schedule, actor=self.manager, patterns=[pattern])
        entry = MonthlyScheduleEntry.objects.filter(schedule=schedule, staff=self.worker).order_by("date").first()
        entry.day_type = "OFF"
        entry.is_manual_override = True
        entry.save(update_fields=["day_type", "is_manual_override", "updated_at"])
        manual_date = entry.date

        summary = generate_monthly_schedule(schedule=schedule, actor=self.manager, patterns=[pattern])
        self.assertGreaterEqual(summary["skipped_manual"], 1)
        entry.refresh_from_db()
        self.assertEqual(entry.day_type, "OFF")
        self.assertEqual(entry.date, manual_date)

    def test_holiday_and_leave_marked_not_work(self):
        schedule = self._schedule()
        pattern = ShiftPattern.objects.create(
            code="P61", name="6 on 1 off", mode="SIMPLE", work_days=6, rest_days=1,
            default_template=self.template,
        )
        today = hotel_today()
        PublicHoliday.objects.create(date=today, name="Test Holiday")
        generate_monthly_schedule(schedule=schedule, actor=self.manager, patterns=[pattern])
        holiday_entry = MonthlyScheduleEntry.objects.filter(schedule=schedule, staff=self.worker, date=today).first()
        self.assertIsNotNone(holiday_entry)
        self.assertEqual(holiday_entry.day_type, "HOLIDAY")

    def test_attendance_status_off_day_is_not_absent(self):
        today = hotel_today()
        # No shift scheduled today → off duty, never absent.
        info = attendance_status_for_day(staff=self.worker, day=today, grace_minutes=10)
        self.assertEqual(info["status"], "OFF_DUTY")

    def test_attendance_status_late_vs_present(self):
        from apps.staff_operations.services.staff_operations_service import clock_attendance, create_shift_assignment

        today = hotel_today()
        start = timezone.make_aware(timezone.datetime.combine(today, time(8, 0)))
        shift, _ = create_shift_assignment(
            staff=self.worker, actor=self.manager, planned_start_at=start,
            planned_end_at=start + timedelta(hours=8), idempotency_key="status-shift",
        )
        # Clock in 25 minutes late (grace 10 → LATE).
        from unittest.mock import patch
        late_time = start + timedelta(minutes=25)
        with patch("apps.staff_operations.services.staff_operations_service.timezone.now", return_value=late_time):
            clock_attendance(staff=self.worker, actor=self.worker, action="CLOCK_IN",
                             idempotency_key="status-clock", shift_reference=shift.reference)
        info = attendance_status_for_day(staff=self.worker, day=today, grace_minutes=10)
        self.assertEqual(info["status"], "LATE")
        self.assertEqual(info["late_minutes"], 25)

    def test_api_pattern_create_and_schedule_flow(self):
        self.auth(self.manager)
        resp = self.client.post("/api/admin/staff-operations/shift-patterns/", {
            "code": "API52", "name": "API 5 on 2 off", "mode": "SIMPLE",
            "work_days": 5, "rest_days": 2, "department": "",
        }, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)

        today = hotel_today()
        resp = self.client.post("/api/admin/staff-operations/monthly-schedules/", {
            "year": today.year, "month": today.month, "department": "",
        }, format="json")
        self.assertIn(resp.status_code, (200, 201), resp.content)
        reference = resp.data["data"]["reference"]
        resp = self.client.post(f"/api/admin/staff-operations/monthly-schedules/{reference}/generate/", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        resp = self.client.post(f"/api/admin/staff-operations/monthly-schedules/{reference}/publish/", {}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIn("created", resp.data["data"])
        detail = self.client.get(f"/api/admin/staff-operations/monthly-schedules/{reference}/")
        self.assertEqual(detail.data["data"]["status"], "PUBLISHED")
        resp = self.client.get(f"/api/admin/staff-operations/monthly-schedules/{reference}/calendar/")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIn("days", resp.data["data"])


    # ------------------------------------------------------------------
    # Per-staff pattern assignment + generator overrides (2.1 / 3B)
    # ------------------------------------------------------------------
    def test_staff_profile_pattern_overrides_department_pattern(self):
        """A staff member's own cycle wins over the department default."""
        from apps.staff_operations.models import StaffProfile
        from apps.staff_operations.services import monthly_schedule_service as svc

        dept_pattern = ShiftPattern.objects.create(
            code="DEPT-2-1", name="Dept 2on/1off", mode="SIMPLE", work_days=2, rest_days=1,
        )
        own_pattern = ShiftPattern.objects.create(
            code="OWN-5-2", name="Own 5on/2off", mode="SIMPLE", work_days=5, rest_days=2,
        )
        from apps.staff_operations.services.staff_operations_service import ensure_staff_profile
        profile, _ = ensure_staff_profile(staff=self.worker)
        profile.shift_pattern = own_pattern
        profile.save(update_fields=["shift_pattern", "updated_at"])
        self.worker.refresh_from_db()
        chosen = svc._pattern_for(self.worker, "HOUSEKEEPING", [dept_pattern, own_pattern])
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.pk, own_pattern.pk)

    def test_generate_accepts_pattern_and_template_override(self):
        """generate_monthly_schedule can be told which cycle/shift type to use."""
        schedule = MonthlySchedule.objects.create(
            reference="MSCH-OVR-1", year=2026, month=2, department="HOUSEKEEPING", created_by=self.manager,
        )
        pattern = ShiftPattern.objects.create(
            code="OVR-3-1", name="3on/1off", mode="SIMPLE", work_days=3, rest_days=1,
        )
        tpl = ShiftTemplate.objects.create(
            code="OVR-AM", name="Override AM", department="HOUSEKEEPING",
            start_time=time(7, 0), end_time=time(15, 0), unpaid_break_minutes=30,
        )
        summary = generate_monthly_schedule(
            schedule=schedule, actor=self.manager, staff_ids=[self.worker.pk],
            pattern_id=pattern.pk, template_id=tpl.pk,
        )
        self.assertEqual(summary["created"], 28)  # February 2026
        entries = list(MonthlyScheduleEntry.objects.filter(
            schedule=schedule, staff=self.worker).order_by("date"))
        # 3 on / 1 off anchored to the 1st: days 1-3 work, day 4 off.
        self.assertEqual([e.day_type for e in entries[:5]],
                         ["WORK", "WORK", "WORK", "OFF", "WORK"])
        self.assertTrue(all(e.template_id == tpl.pk for e in entries if e.day_type == "WORK"))

    def test_generate_rejects_unknown_pattern(self):
        from django.core.exceptions import ValidationError as DjangoValidationError

        schedule = self._schedule()
        with self.assertRaises(DjangoValidationError):
            generate_monthly_schedule(schedule=schedule, actor=self.manager, pattern_id=999999)

    def test_department_display_name_is_normalized_and_auto_seeds_defaults(self):
        """Creating a schedule with a display department name ('Housekeeping') matches HOUSEKEEPING staff."""
        self.auth(self.manager)
        today = hotel_today()
        resp = self.client.post("/api/admin/staff-operations/monthly-schedules/", {
            "year": today.year, "month": today.month, "department": "Housekeeping",
        }, format="json")
        self.assertIn(resp.status_code, (200, 201), resp.content)
        reference = resp.data["data"]["reference"]
        self.assertEqual(resp.data["data"]["department"], "HOUSEKEEPING")

        # Even if all shift patterns are deleted first, generate_monthly_schedule auto-seeds defaults
        ShiftPattern.objects.all().delete()
        gen_resp = self.client.post(f"/api/admin/staff-operations/monthly-schedules/{reference}/generate/", {}, format="json")
        self.assertEqual(gen_resp.status_code, 200, gen_resp.content)
        self.assertGreater(gen_resp.data["data"]["created"], 0)

        pub_resp = self.client.post(f"/api/admin/staff-operations/monthly-schedules/{reference}/publish/", {}, format="json")
        self.assertEqual(pub_resp.status_code, 200, pub_resp.content)
        self.assertEqual(pub_resp.data["data"]["conflicts"], [])

        # Worker can view their published schedule via my-schedule
        self.auth(self.worker)
        my_resp = self.client.get("/api/admin/staff-operations/my-schedule/", {"year": today.year, "month": today.month})
        self.assertEqual(my_resp.status_code, 200, my_resp.content)
        self.assertGreater(len(my_resp.data["data"]), 0)

