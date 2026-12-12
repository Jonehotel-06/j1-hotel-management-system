"""Targeted acceptance coverage for critical repair additions."""
from datetime import timedelta
from decimal import Decimal
from django.utils import timezone

from apps.accounts.models import Capability, User, UserCapabilityOverride
from apps.bookings.models import Booking
from apps.core.utils import hotel_today
from apps.inventory.models import StockItem, StockLocation, StockBalance, StockMovement
from apps.inventory.services.inventory_service import record_stock_movement
from apps.inventory.services.stock_valuation_report import build_stock_valuation
from apps.rooms.models import Room, RoomInspectionReport
from apps.staff_operations.models import StaffProfile
from apps.stays.models import Stay, StayRoom
from .base import BaseAPITestCase
from .factories import make_booking, make_guest, make_room, make_room_type, make_staff


class RoomsInspectionSecurityTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.inspector = make_staff("inspection.staff@staff.dev", role=User.Role.HOUSEKEEPING)
        self.other = make_staff("inspection.other@staff.dev", role=User.Role.HOUSEKEEPING)
        StaffProfile.objects.create(user=self.inspector, employee_code="RI-TEST-1", department="HOUSEKEEPING")
        StaffProfile.objects.create(user=self.other, employee_code="RI-TEST-2", department="HOUSEKEEPING")
        self._grant(self.inspector, "rooms_inspection.view", "rooms_inspection.report")
        self.room_type = make_room_type("Inspection room")
        self.room = make_room(self.room_type, "RI-101")
        self.guest = make_guest("inspection.guest@guest.dev")
        today = hotel_today()
        self.booking = make_booking(self.guest, self.room_type, rooms=[self.room], check_in=today,
                                    check_out=today + timedelta(days=1), status=Booking.Status.CHECKED_IN)
        now = timezone.now()
        self.stay = Stay.objects.create(
            reference="STAY-INSPECTION-101", booking=self.booking, guest=self.guest,
            status=Stay.Status.IN_HOUSE, expected_arrival=today, expected_departure=today + timedelta(days=1),
            business_date=today, actual_check_in_at=now,
        )
        StayRoom.objects.create(stay=self.stay, room=self.room, booking_room=self.booking.room_assignments.first(),
                                actual_check_in_at=now, assigned_at=now)

    def _grant(self, user, *codes):
        for code in codes:
            cap = Capability.objects.get(code=code)
            UserCapabilityOverride.objects.create(
                user=user, capability=cap, effect=UserCapabilityOverride.Effect.GRANT,
                reason="Explicitly assigned Rooms Inspection duty",
            )
        user._jone_capability_codes = None

    def test_generic_roles_do_not_imply_inspection_access(self):
        for role in (User.Role.RECEPTIONIST, User.Role.ADMIN, User.Role.GENERAL_MANAGER):
            with self.subTest(role=role):
                self.auth(make_staff(f"no-inspection-{role.lower()}@staff.dev", role=role))
                self.assertEqual(self.client.get("/api/rooms/inspection/occupied/").status_code, 403)
                self.assertEqual(self.client.get("/api/rooms/inspection/reports/mine/").status_code, 403)

    def test_inspector_sees_occupied_room_without_guest_financial_data(self):
        self.auth(self.inspector)
        response = self.client.get("/api/rooms/inspection/occupied/")
        self.assertEqual(response.status_code, 200, response.data)
        payload = response.data["data"]
        self.assertEqual(payload["occupied_room_count"], 1)
        self.assertEqual(payload["rooms"][0]["room_number"], "RI-101")
        self.assertNotIn("guest_name", payload["rooms"][0])
        self.assertNotIn("folio", str(payload).lower())

    def test_inspector_cannot_retrieve_unauthorized_departments_or_mutate_occupancy(self):
        self.auth(self.inspector)
        self.assertEqual(self.client.get("/api/admin/bookings/").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/inventory/items/").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/pos/orders/").status_code, 403)
        before = self.room.status
        response = self.client.post("/api/rooms/inspection/occupied/", {"status": "AVAILABLE"}, format="json")
        self.assertEqual(response.status_code, 405)
        self.room.refresh_from_db()
        self.assertEqual(self.room.status, before)

    def test_report_is_scoped_idempotent_and_management_only_for_review(self):
        self.auth(self.inspector)
        payload = {"room_id": self.room.pk, "inspection_status": "ISSUE", "observations": "Room status disagrees with the live stay.",
                   "suspected_occupancy_discrepancy": True, "idempotency_key": "inspection-key-0001"}
        first = self.client.post("/api/rooms/inspection/reports/mine/", payload, format="json")
        self.assertEqual(first.status_code, 201, first.data)
        retry = self.client.post("/api/rooms/inspection/reports/mine/", payload, format="json")
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(RoomInspectionReport.objects.count(), 1)
        conflict = self.client.post("/api/rooms/inspection/reports/mine/", {**payload, "observations": "different"}, format="json")
        self.assertEqual(conflict.status_code, 400)
        self.assertEqual(self.client.get("/api/rooms/inspection/reports/review/").status_code, 403)
        reviewer = make_staff("inspection-review@staff.dev", role=User.Role.RECEPTIONIST)
        self.auth(reviewer)
        self.assertEqual(self.client.get("/api/rooms/inspection/reports/review/").status_code, 403)
        self.auth(make_staff("inspection-admin@staff.dev", role=User.Role.ADMIN))
        self.assertEqual(self.client.get("/api/rooms/inspection/reports/review/").status_code, 403)
        self.auth(reviewer)
        review_capability = Capability.objects.get(code="rooms_inspection.review")
        UserCapabilityOverride.objects.create(user=reviewer, capability=review_capability,
                                              effect=UserCapabilityOverride.Effect.GRANT,
                                              reason="Explicitly assigned inspection report reviewer")
        reviewer._jone_capability_codes = None
        review = self.client.get("/api/rooms/inspection/reports/review/")
        self.assertEqual(review.status_code, 200, review.data)
        self.assertEqual(review.data["data"][0]["room_number"], "RI-101")
        update = self.client.patch(f"/api/rooms/inspection/reports/review/{first.data['data']['id']}/", {"follow_up_status": "INVESTIGATING"}, format="json")
        self.assertEqual(update.status_code, 200, update.data)
        self.assertEqual(RoomInspectionReport.objects.get().follow_up_status, "INVESTIGATING")

    def test_inspector_reports_are_only_visible_to_their_owner(self):
        report = RoomInspectionReport.objects.create(room=self.room, reporter=self.inspector, inspection_status="CLEAR",
                                                     idempotency_key="private-report-0001")
        self._grant(self.other, "rooms_inspection.report")
        self.auth(self.other)
        response = self.client.get("/api/rooms/inspection/reports/mine/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"], [])


class StockValuationReportTests(BaseAPITestCase):
    def test_current_balance_prices_category_totals_and_missing_price_flags(self):
        kitchen = StockLocation.objects.create(code="VAL-KITCHEN", name="Valuation Kitchen", operational_role="KITCHEN")
        item = StockItem.objects.create(sku="VAL-RICE", name="Rice", category="Kitchen", base_unit="KG",
                                        standard_cost=Decimal("0.00"), unit_selling_price=Decimal("9.00"))
        record_stock_movement(item=item, location=kitchen, movement_type=StockMovement.Type.RECEIPT,
                              quantity_delta=Decimal("10.0000"), unit_cost=Decimal("5.00"), source_key="valuation-receipt-1")
        record_stock_movement(item=item, location=kitchen, movement_type=StockMovement.Type.ISSUE,
                              quantity_delta=Decimal("-2.0000"), source_key="valuation-issue-1")
        record_stock_movement(item=item, location=kitchen, movement_type=StockMovement.Type.POS_RETURN,
                              quantity_delta=Decimal("1.0000"), source_key="valuation-return-1")
        report = build_stock_valuation("KITCHEN")
        self.assertEqual(len(report["rows"]), 1)
        row = report["rows"][0]
        self.assertEqual(row["quantity"], Decimal("9.0000"))
        self.assertEqual(row["total_cost_value"], Decimal("45.00"))
        self.assertEqual(row["total_expected_selling_value"], Decimal("81.00"))
        self.assertEqual(row["expected_gross_profit"], Decimal("36.00"))
        self.assertEqual(report["grand_totals"]["expected_gross_profit"], Decimal("36.00"))

    def test_negative_stock_and_missing_selling_price_remain_visible(self):
        store = StockLocation.objects.create(code="VAL-GENERAL", name="Valuation General")
        item = StockItem.objects.create(sku="VAL-UNKNOWN", name="Unknown price", base_unit="EACH", standard_cost=Decimal("4.00"))
        record_stock_movement(item=item, location=store, movement_type=StockMovement.Type.OPENING,
                              quantity_delta=Decimal("2"), source_key="valuation-opening-2")
        record_stock_movement(item=item, location=store, movement_type=StockMovement.Type.ISSUE,
                              quantity_delta=Decimal("-3"), source_key="valuation-issue-2", allow_negative=True)
        report = build_stock_valuation("ALL")
        row = next(r for r in report["rows"] if r["sku"] == "VAL-UNKNOWN")
        self.assertEqual(row["quantity"], Decimal("-1.0000"))
        self.assertIn("NEGATIVE_STOCK", row["integrity_flags"])
        self.assertIsNone(row["unit_selling_price"])
        self.assertTrue(report["grand_totals"]["totals_are_partial"])

    def test_pdf_export_is_a_real_pdf_for_consolidated_and_category_reports(self):
        administrator = make_staff("valuation-report-admin@staff.dev", role=User.Role.ADMIN)
        self.auth(administrator)
        for category in ("ALL", "KITCHEN", "BAR", "MINIMART"):
            response = self.client.get("/api/admin/inventory/valuation-report/", {"category": category, "export": "pdf"})
            self.assertEqual(response.status_code, 200, response.content[:200])
            self.assertEqual(response["Content-Type"], "application/pdf")
            self.assertTrue(response.content.startswith(b"%PDF-"))
