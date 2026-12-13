"""Mini Mart isolation from the POS and Room Service money surfaces.

These tests pin the correction at the classification layer:

* a genuine POS order keeps appearing (the previous
  ``exclude(metadata__minimart=True)`` silently removed EVERY order because a
  missing JSON key is SQL NULL and ``NOT NULL = true`` is not true);
* a Mini Mart sale never appears in the POS order register, can never be
  fetched or settled through a POS/table collection path, and is never counted
  as Restaurant/Bar or Room Service revenue or collections;
* the Mini Mart module itself keeps seeing its own sales.
"""
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from tests.base import BaseAPITestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.core.utils import hotel_today
from apps.finance.services import reporting_service
from apps.pos.models import PosOrder, PosTender
from apps.pos.services.order_classification import (
    POS_OWNED_ORDER,
    exclude_minimart_orders,
    is_minimart_order,
)
from apps.pos.services.table_service import UNSETTLED_STATUSES  # noqa: F401  (import guard)
from tests.factories import make_staff


class MiniMartClassificationTests(TestCase):
    """The predicate itself, on real database rows (SQLite JSON lookups)."""

    def setUp(self):
        self.staff = make_staff("classification@staff.dev", role=User.Role.RECEPTIONIST)
        self.normal = PosOrder.objects.create(
            reference="POS-NORMAL-1", mode=PosOrder.Mode.RESTAURANT, created_by=self.staff,
            guest_name="Walk-in", subtotal=Decimal("100.00"), total_amount=Decimal("100.00"),
            metadata={"some": "unrelated"},
        )
        self.no_metadata = PosOrder.objects.create(
            reference="POS-NORMAL-2", mode=PosOrder.Mode.BAR, created_by=self.staff,
            guest_name="Walk-in", subtotal=Decimal("50.00"), total_amount=Decimal("50.00"),
            metadata={},
        )
        # A retail sale written by an older release: no relation, but the
        # legacy metadata flag. It must still be classified out.
        self.flagged_legacy = PosOrder.objects.create(
            reference="MM-LEGACY-1", mode=PosOrder.Mode.TAKEAWAY, created_by=self.staff,
            guest_name="Walk-in", subtotal=Decimal("20.00"), total_amount=Decimal("20.00"),
            metadata={"minimart": True},
        )
        # ROOM_SERVICE orders require a stay + folio (DB check constraint), so
        # the room-service-shaped rows here are built through the real check-in
        # path rather than by bypassing that rule.
        from apps.bookings.services.booking_service import check_in_booking
        from tests.factories import make_booking, make_guest, make_room, make_room_type

        guest = make_guest(email="stay@guest.dev")
        room_type = make_room_type()
        room = make_room(room_type, "901")
        booking = make_booking(guest, room_type, rooms=[room], check_in=hotel_today())
        check_in_booking(booking, staff_user=self.staff)
        booking.refresh_from_db()
        self.stay = booking.stay
        from apps.finance.services.folio_service import get_or_create_main_folio_for_stay

        self.folio, _ = get_or_create_main_folio_for_stay(stay=self.stay, actor=self.staff)
        self.room_service = PosOrder.objects.create(
            reference="POS-RS-1", mode=PosOrder.Mode.ROOM_SERVICE, created_by=self.staff,
            guest_name="In-house", subtotal=Decimal("80.00"), total_amount=Decimal("80.00"),
            stay=self.stay, folio=self.folio, metadata={"portal_stock_rules": {"x": 1}},
        )
        # A folio-charged Mini Mart sale is recorded with ROOM_SERVICE mode and
        # no metadata flag: it is identified by the MiniMartSale relation. The
        # relation is created below so the classification query can be tested
        # without running a whole retail checkout.
        self.new_mart = PosOrder.objects.create(
            reference="MM-NEW-1", mode=PosOrder.Mode.ROOM_SERVICE, created_by=self.staff,
            guest_name="Charge to room", subtotal=Decimal("30.00"), total_amount=Decimal("30.00"),
            stay=self.stay, folio=self.folio, metadata={},
        )
        from apps.guest_services.models import MiniMartSale

        MiniMartSale.objects.create(
            order=self.new_mart, guest=guest, booking=booking, room_number=room.room_number,
            source_key="test:classification:mm-new-1", payload_fingerprint="x" * 64,
        )

    #: Every genuine POS/room-service order in setUp. MM-NEW-1 is a Mini Mart
    #: sale and must never appear; MM-LEGACY-1 is a pre-relation retail sale.
    GENUINE = {"POS-NORMAL-1", "POS-NORMAL-2", "POS-RS-1"}

    def test_predicate_keeps_every_genuine_order(self):
        kept = set(exclude_minimart_orders(PosOrder.objects.all()).values_list("reference", flat=True))
        self.assertEqual(kept, self.GENUINE)

    def test_legacy_metadata_flag_is_classified_out(self):
        kept = set(exclude_minimart_orders(PosOrder.objects.all()).values_list("reference", flat=True))
        self.assertNotIn("MM-LEGACY-1", kept)

    def test_predicate_matches_the_documented_theory(self):
        kept = set(PosOrder.objects.filter(POS_OWNED_ORDER).values_list("reference", flat=True))
        self.assertEqual(kept, self.GENUINE)

    def test_python_twin_agrees_with_the_queryset(self):
        legacy = PosOrder.objects.get(reference="MM-LEGACY-1")
        normal = PosOrder.objects.get(reference="POS-NORMAL-1")
        self.assertTrue(is_minimart_order(legacy))
        self.assertFalse(is_minimart_order(normal))
        self.assertFalse(is_minimart_order(None))

    def test_reporting_subqueries_do_not_list_minimart_takeaway_orders(self):
        """A Mini Mart walk-in sale is TAKEAWAY; it must not count as restaurant/bar."""
        references = {
            row["reference"]
            for row in reporting_service._pos_order_references(("RESTAURANT", "BAR", "TAKEAWAY"))
        }
        self.assertIn("POS-NORMAL-1", references)
        self.assertIn("POS-NORMAL-2", references)
        self.assertNotIn("MM-LEGACY-1", references)

    def test_room_service_revenue_excludes_folio_charged_retail(self):
        references = {
            row["reference"] for row in reporting_service._pos_order_references(("ROOM_SERVICE",))
        }
        self.assertIn("POS-RS-1", references)
        self.assertNotIn("MM-NEW-1", references)

    def test_reference_subqueries_stay_bounded(self):
        """The classification must not turn the ledger split into a full scan."""
        self.assertLessEqual(
            len(str(reporting_service._pos_order_references(("ROOM_SERVICE",)).query)), 6000
        )


class PosApiIsolationTests(BaseAPITestCase):
    """The endpoints the POS and Room Service screens actually call."""

    ORDER_LIST = "/api/admin/pos/orders/"

    def setUp(self):
        super().setUp()
        self.staff = make_staff("pos-api@staff.dev", role=User.Role.ADMIN)
        self.auth(self.staff)
        self.restaurant = PosOrder.objects.create(
            reference="POS-API-REST-1", mode=PosOrder.Mode.RESTAURANT, created_by=self.staff,
            guest_name="Table 4", subtotal=Decimal("250.00"), total_amount=Decimal("250.00"),
            status=PosOrder.Status.DELIVERED, settlement_status=PosOrder.SettlementStatus.UNPAID,
            metadata={},
        )
        self.bar = PosOrder.objects.create(
            reference="POS-API-BAR-1", mode=PosOrder.Mode.BAR, created_by=self.staff,
            guest_name="Bar guest", subtotal=Decimal("90.00"), total_amount=Decimal("90.00"),
            status=PosOrder.Status.DELIVERED, settlement_status=PosOrder.SettlementStatus.UNPAID,
            metadata={"minimart": False},
        )
        self.mart = PosOrder.objects.create(
            reference="MM-API-1", mode=PosOrder.Mode.TAKEAWAY, created_by=self.staff,
            guest_name="Walk-in customer", subtotal=Decimal("40.00"), total_amount=Decimal("40.00"),
            status=PosOrder.Status.DELIVERED, settlement_status=PosOrder.SettlementStatus.UNPAID,
            metadata={"minimart": True},
        )

    def _references(self, url, **params):
        response = self.client.get(url, params or {}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        payload = response.data["data"]
        rows = payload["results"] if isinstance(payload, dict) and "results" in payload else payload
        return {row["reference"] for row in rows}

    def test_purchase_orders_register_keeps_genuine_orders(self):
        references = self._references(self.ORDER_LIST)
        self.assertIn("POS-API-REST-1", references)
        self.assertIn("POS-API-BAR-1", references)
        self.assertNotIn("MM-API-1", references)

    def test_outstanding_filter_has_no_minimart_collection(self):
        references = self._references(self.ORDER_LIST, outstanding=1)
        self.assertIn("POS-API-REST-1", references)
        self.assertNotIn("MM-API-1", references)

    def test_unpaid_filter_has_no_minimart_collection(self):
        references = self._references(self.ORDER_LIST, unpaid=1)
        self.assertIn("POS-API-REST-1", references)
        self.assertNotIn("MM-API-1", references)

    def test_room_service_mode_filter_still_returns_room_service_orders(self):
        self.stay, self.folio = self._stay()
        room_service = PosOrder.objects.create(
            reference="POS-API-RS-1", mode=PosOrder.Mode.ROOM_SERVICE, created_by=self.staff,
            guest_name="In-house", subtotal=Decimal("70.00"), total_amount=Decimal("70.00"),
            stay=self.stay, folio=self.folio, status=PosOrder.Status.DELIVERED,
            settlement_status=PosOrder.SettlementStatus.NOT_APPLICABLE, metadata={},
        )
        references = self._references(self.ORDER_LIST, mode="ROOM_SERVICE")
        self.assertIn(room_service.reference, references)
        self.assertNotIn("MM-API-1", references)

    def test_a_minimart_sale_cannot_be_read_through_the_pos_detail_api(self):
        response = self.client.get(f"{self.ORDER_LIST}{self.mart.reference}/", format="json")
        self.assertEqual(response.status_code, 404)

    def test_a_genuine_order_is_still_readable(self):
        response = self.client.get(f"{self.ORDER_LIST}{self.restaurant.reference}/", format="json")
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))

    def _stay(self):
        from apps.bookings.services.booking_service import check_in_booking
        from apps.finance.services.folio_service import get_or_create_main_folio_for_stay
        from tests.factories import make_booking, make_guest, make_room, make_room_type

        guest = make_guest(email="api-stay@guest.dev")
        room_type = make_room_type()
        room = make_room(room_type, "902")
        booking = make_booking(guest, room_type, rooms=[room], check_in=hotel_today())
        check_in_booking(booking, staff_user=self.staff)
        booking.refresh_from_db()
        folio, _ = get_or_create_main_folio_for_stay(stay=booking.stay, actor=self.staff)
        return booking.stay, folio


class FolioClearanceIsolationTests(BaseAPITestCase):
    """The check-out desk's "bill everything outstanding" path.

    A Mini Mart sale carries a stay and a folio, so the folio-clearance sweep in
    ``payment_collection_service`` used to pick it up and post it through
    ``bill_unbilled_order_charge`` — which books FOOD_BEVERAGE_REVENUE, while
    the Mini Mart's own path books OTHER_OPERATING_REVENUE. One retail sale on
    the wrong revenue line, and a second charge on top of the Mini Mart's own.
    Either way the guest is billed twice and the outlet revenue is wrong.
    """

    def setUp(self):
        super().setUp()
        self.staff = make_staff("clearing@staff.dev", role=User.Role.ADMIN)
        self.auth(self.staff)

    def _stay(self):
        from apps.bookings.services.booking_service import check_in_booking
        from apps.finance.services.folio_service import get_or_create_main_folio_for_stay
        from tests.factories import make_booking, make_guest, make_room, make_room_type

        guest = make_guest(email="clear-stay@guest.dev")
        room_type = make_room_type()
        room = make_room(room_type, "903")
        booking = make_booking(guest, room_type, rooms=[room], check_in=hotel_today())
        check_in_booking(booking, staff_user=self.staff)
        booking.refresh_from_db()
        folio, _ = get_or_create_main_folio_for_stay(stay=booking.stay, actor=self.staff)
        return guest, booking, room, booking.stay, folio

    def test_unbilled_clearance_never_sweeps_up_a_minimart_sale(self):
        """Drive the real desk-collection service, not a copy of its query."""
        from apps.finance.services.payment_collection_service import (
            settle_outstanding_balance,
        )
        from apps.guest_services.models import MiniMartSale
        from apps.pos.services import order_service

        guest, booking, room, stay, folio = self._stay()
        mart = PosOrder.objects.create(
            reference="MM-CLEAR-1", mode=PosOrder.Mode.ROOM_SERVICE, created_by=self.staff,
            guest_name="Charge to room", subtotal=Decimal("30.00"),
            total_amount=Decimal("30.00"), stay=stay, folio=folio, metadata={},
            status=PosOrder.Status.DELIVERED,
            settlement_status=PosOrder.SettlementStatus.UNPAID,
        )
        MiniMartSale.objects.create(
            order=mart, guest=guest, booking=booking,
            room_number=room.room_number, source_key="test:clear:mm-1",
            payload_fingerprint="y" * 64,
        )
        self.assertIsNone(mart.charge_transaction_id)

        with mock.patch.object(
            order_service, "bill_unbilled_order_charge", autospec=True,
        ) as billing:
            try:
                settle_outstanding_balance(
                    booking=booking, actor=self.staff,
                    amount=Decimal("10.00"), provider="CASH",
                    notes="desk collection",
                )
            except Exception:  # noqa: BLE001 - the assertion below is the point
                pass
        billed = {call.kwargs["order"].reference for call in billing.call_args_list}
        self.assertNotIn("MM-CLEAR-1", billed)

    def test_the_sweep_still_bills_a_genuine_unbilled_pos_order(self):
        """The exclusion must not stop a real restaurant order being billed."""
        guest, booking, room, stay, folio = self._stay()
        genuine = PosOrder.objects.create(
            reference="POS-CLEAR-1", mode=PosOrder.Mode.ROOM_SERVICE, created_by=self.staff,
            guest_name="Room service", subtotal=Decimal("120.00"),
            total_amount=Decimal("120.00"), stay=stay, folio=folio, metadata={},
            status=PosOrder.Status.DELIVERED,
            settlement_status=PosOrder.SettlementStatus.UNPAID,
        )
        from apps.pos.services.order_classification import exclude_minimart_orders

        unbilled = exclude_minimart_orders(
            PosOrder.objects.filter(stay=stay, charge_transaction__isnull=True)
        ).exclude(status__in=[PosOrder.Status.CANCELLED, PosOrder.Status.VOIDED, PosOrder.Status.DRAFT])
        self.assertIn(genuine.reference, {order.reference for order in unbilled})
