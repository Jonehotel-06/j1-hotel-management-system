"""Issue 4 — only genuinely checked-in guests may be billed to a room.

The Mini Mart, POS and Room Service guest pickers were listing every booking
that merely had a status, so a guest who had not arrived (or had already left)
could be charged. Hiding those rows in the browser is not a fix: the write
endpoints must refuse them too, which is what these tests cover.

Eligibility rule under test (``apps.bookings.services.guest_eligibility``):
    eligible  <=>  stay IN_HOUSE
                   AND booking not CANCELLED/NO_SHOW/EXPIRED/CHECKED_OUT
                   AND departure not older than the 1-day grace window
                   AND no fully-released occupancy rows
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError

from apps.accounts.models import User
from apps.bookings.models import Booking
from apps.bookings.services import guest_eligibility
from apps.core.utils import hotel_today
from apps.stays.models import Stay

from .base import BaseAPITestCase
from .factories import make_booking, make_guest, make_room, make_room_type, make_staff


def _first_stay(booking):
    """The operational Stay of a booking (is_eligible_stay takes a Stay)."""
    return Stay.objects.filter(booking=booking).first()


def make_stay(booking, status, departure=None):
    return Stay.objects.create(
        booking=booking,
        guest=booking.guest,
        reference=f"ST-{booking.booking_reference}",
        status=status,
        expected_arrival=booking.check_in,
        expected_departure=departure or booking.check_out,
    )


class GuestEligibilityRuleTests(BaseAPITestCase):
    def setUp(self):
        self.room_type = make_room_type()
        self.room = make_room(room_type=self.room_type, number="401")
        self.guest = make_guest(email="stay-guest@example.test")

    def _booking(self, **kwargs):
        values = dict(
            guest=self.guest,
            room_type=self.room_type,
            rooms=[self.room],
            check_in=hotel_today(),
            check_out=hotel_today() + timedelta(days=2),
        )
        values.update(kwargs)
        return make_booking(**values)

    def test_checked_in_stay_is_eligible(self):
        booking = self._booking()
        stay = make_stay(booking, Stay.Status.IN_HOUSE)
        self.assertTrue(guest_eligibility.is_eligible_stay(stay)[0],
                        guest_eligibility.is_eligible_stay(stay)[1])

    def test_expected_stay_is_not_eligible_before_arrival(self):
        booking = self._booking()
        make_stay(booking, Stay.Status.EXPECTED)
        self.assertFalse(guest_eligibility.is_eligible_stay(_first_stay(booking))[0])

    def test_checked_out_stay_is_not_eligible(self):
        booking = self._booking()
        make_stay(booking, Stay.Status.CHECKED_OUT)
        self.assertFalse(guest_eligibility.is_eligible_stay(_first_stay(booking))[0])

    def test_cancelled_booking_is_not_eligible_even_with_an_in_house_stay(self):
        booking = self._booking(status=Booking.Status.CANCELLED)
        stay = make_stay(booking, Stay.Status.IN_HOUSE)
        stay.booking.status = Booking.Status.CANCELLED
        stay.booking.save(update_fields=["status"])
        self.assertFalse(guest_eligibility.is_eligible_stay(_first_stay(booking))[0])

    def test_no_show_booking_is_not_eligible(self):
        booking = self._booking(status=Booking.Status.NO_SHOW)
        make_stay(booking, Stay.Status.IN_HOUSE)
        self.assertFalse(guest_eligibility.is_eligible_stay(_first_stay(booking))[0])

    def test_stay_past_the_grace_window_is_not_eligible(self):
        # Arrived long ago and still marked in-house: a forgotten checkout. The
        # departure must stay after the arrival (a DB constraint enforces it),
        # so both dates move back together.
        stale = hotel_today() - timedelta(days=guest_eligibility.STALE_GRACE_DAYS + 4)
        room = make_room(room_type=self.room_type, number="409")
        booking = make_booking(
            guest=self.guest,
            room_type=self.room_type,
            rooms=[room],
            check_in=stale - timedelta(days=2),
            check_out=stale,
        )
        make_stay(booking, Stay.Status.IN_HOUSE, departure=stale)
        self.assertFalse(guest_eligibility.is_eligible_stay(_first_stay(booking))[0])

    def test_fully_released_occupancy_makes_the_stay_ineligible(self):
        booking = self._booking()
        stay = make_stay(booking, Stay.Status.IN_HOUSE)
        from apps.stays.models import StayRoom

        StayRoom.objects.create(
            stay=stay,
            room=self.room,
            released_at=hotel_today(),
            actual_check_out_at=hotel_today(),
        )
        self.assertFalse(guest_eligibility.is_eligible_stay(_first_stay(booking))[0])


class GuestPickerScopeTests(BaseAPITestCase):
    """The picker endpoints must answer with the eligible set only."""

    def setUp(self):
        self.staff = make_staff(role=User.Role.RECEPTIONIST, email="desk-scope@example.test")
        self.auth(self.staff)
        self.room_type = make_room_type()
        self.guest = make_guest(email="scope-guest@example.test")

    def _booking(self, number, **kwargs):
        room = make_room(room_type=self.room_type, number=number)
        values = dict(
            guest=self.guest,
            room_type=self.room_type,
            rooms=[room],
            check_in=hotel_today(),
            check_out=hotel_today() + timedelta(days=2),
        )
        values.update(kwargs)
        booking = make_booking(**values)
        return booking, room

    def test_reception_picker_scope_inhouse_excludes_non_checked_in_guests(self):
        arrived, _ = self._booking("411")
        make_stay(arrived, Stay.Status.IN_HOUSE)
        not_arrived, _ = self._booking("412")
        make_stay(not_arrived, Stay.Status.EXPECTED)
        departed, _ = self._booking("413")
        make_stay(departed, Stay.Status.CHECKED_OUT)

        response = self.client.get(
            "/api/admin/service-requests/reception/guests/", {"scope": "inhouse"}
        )
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data["data"]["results"]
        # One row per checked-in guest, carrying that guest's eligible stays.
        offered_bookings = set()
        for row in rows:
            for booking in row.get("bookings") or []:
                offered_bookings.add(booking.get("id"))
        self.assertIn(arrived.pk, offered_bookings)
        self.assertNotIn(not_arrived.pk, offered_bookings)
        self.assertNotIn(departed.pk, offered_bookings)

    def test_pos_room_service_picker_excludes_non_checked_in_guests(self):
        arrived, _ = self._booking("421")
        make_stay(arrived, Stay.Status.IN_HOUSE)
        not_arrived, _ = self._booking("422")
        make_stay(not_arrived, Stay.Status.EXPECTED)

        response = self.client.get("/api/admin/pos/room-service-stays/")
        self.assertEqual(response.status_code, 200, response.data)
        payload = response.data["data"]
        rows = payload["results"] if isinstance(payload, dict) and "results" in payload else payload
        # The POS picker is keyed by STAY (that is what a room order posts to),
        # so compare the stay references it carries.
        references = {row.get("reference") for row in rows}
        self.assertIn(f"ST-{arrived.booking_reference}", references)
        self.assertNotIn(f"ST-{not_arrived.booking_reference}", references)


class GuestWritePathRejectionTests(BaseAPITestCase):
    """Charging to the room must fail at the write path, not just in the UI.

    Exercised through the POS order service (the same code the HTTP endpoint
    calls) so the rule is proven where the money is posted, matching how
    ``tests/test_pos.py`` covers the room-service workflow.
    """

    def setUp(self):
        super().setUp()
        from apps.pos.models import MenuCategory, MenuItem

        self.actor = make_staff(role=User.Role.CASHIER, email="pos-staff@example.test")
        self.room_type = make_room_type(name="Eligibility suite", price="12000.00")
        self.room = make_room(room_type=self.room_type, number="431")
        self.guest = make_guest(email="write-guest@example.test")
        category = MenuCategory.objects.create(name="Kitchen", slug="kitchen")
        self.item = MenuItem.objects.create(
            category=category,
            name="Jollof Rice",
            sku="FOOD-JOLLOF",
            base_price=Decimal("2500.00"),
            tax_rate_percent=Decimal("7.50"),
        )

    def _line(self):
        return {"menu_item_id": self.item.pk, "quantity": 1}

    def _live_stay(self, status):
        booking = make_booking(
            guest=self.guest,
            room_type=self.room_type,
            rooms=[self.room],
            check_in=hotel_today(),
            check_out=hotel_today() + timedelta(days=2),
        )
        return make_stay(booking, status)

    def test_room_service_order_for_a_guest_who_has_not_arrived_is_refused(self):
        from apps.pos.models import PosOrder
        from apps.pos.services.order_service import create_order

        stay = self._live_stay(Stay.Status.EXPECTED)
        with self.assertRaisesMessage(ValidationError, "in-house"):
            create_order(
                mode=PosOrder.Mode.ROOM_SERVICE,
                stay=stay,
                actor=self.actor,
                lines=[self._line()],
            )
        self.assertEqual(PosOrder.objects.count(), 0)

    def test_room_service_order_for_a_departed_guest_is_refused(self):
        from apps.pos.models import PosOrder
        from apps.pos.services.order_service import create_order

        stay = self._live_stay(Stay.Status.CHECKED_OUT)
        with self.assertRaisesMessage(ValidationError, "in-house"):
            create_order(
                mode=PosOrder.Mode.ROOM_SERVICE,
                stay=stay,
                actor=self.actor,
                lines=[self._line()],
            )
        self.assertEqual(PosOrder.objects.count(), 0)

    def test_room_service_order_for_a_cancelled_booking_is_refused(self):
        from apps.pos.models import PosOrder
        from apps.pos.services.order_service import create_order

        stay = self._live_stay(Stay.Status.IN_HOUSE)
        Booking.objects.filter(pk=stay.booking_id).update(status=Booking.Status.CANCELLED)
        stay.refresh_from_db()
        with self.assertRaises(ValidationError):
            create_order(
                mode=PosOrder.Mode.ROOM_SERVICE,
                stay=stay,
                actor=self.actor,
                lines=[self._line()],
            )
        self.assertEqual(PosOrder.objects.count(), 0)

    def test_a_genuinely_checked_in_guest_can_still_be_charged(self):
        """The control case: the fix must not block the normal workflow."""
        from apps.pos.models import PosOrder
        from apps.pos.services.order_service import create_order

        stay = self._live_stay(Stay.Status.IN_HOUSE)
        result = create_order(
            mode=PosOrder.Mode.ROOM_SERVICE,
            stay=stay,
            actor=self.actor,
            lines=[self._line()],
        )
        order = result[0] if isinstance(result, tuple) else result
        self.assertEqual(order.stay_id, stay.pk)
