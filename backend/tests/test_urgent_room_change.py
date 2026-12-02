from datetime import timedelta
from unittest.mock import patch
from django.utils import timezone
from apps.accounts.models import User
from apps.bookings.models import Booking
from apps.bookings.services.booking_service import assign_room
from apps.core.utils import hotel_today
from apps.rooms.models import Room
from apps.stays.models import Stay, StayRoom
from tests.base import BaseAPITestCase
from tests.factories import make_staff, make_guest, make_room, make_room_type, make_booking


class UrgentRoomChangeTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.staff = make_staff('urgent-room@example.test', User.Role.RECEPTIONIST)
        self.rt = make_room_type()
        self.old = make_room(self.rt, 'U101')
        self.new = make_room(self.rt, 'U102')
        self.booking = make_booking(make_guest(), self.rt, rooms=[self.old],
                                    check_in=hotel_today(), check_out=hotel_today()+timedelta(days=2))
        self.assignment = self.booking.room_assignments.get()
        self.auth(self.staff)
        self.url = f'/api/admin/bookings/{self.booking.booking_reference}/assign-room/'

    def test_checked_in_move_keeps_history_and_marks_rooms(self):
        self.booking.status = Booking.Status.CHECKED_IN
        self.booking.save(update_fields=['status'])
        now = timezone.now()
        self.assignment.checked_in_at = now
        self.assignment.save(update_fields=['checked_in_at'])
        self.old.status = Room.Status.OCCUPIED
        self.old.save(update_fields=['status'])
        stay = Stay.objects.create(reference='STY-URGENT', booking=self.booking, guest=self.booking.guest,
                                   status=Stay.Status.IN_HOUSE, expected_arrival=self.booking.check_in,
                                   expected_departure=self.booking.check_out)
        previous = StayRoom.objects.create(stay=stay, room=self.old, booking_room=self.assignment, actual_check_in_at=now)
        response = self.client.post(self.url, {'assignment_id': self.assignment.pk, 'room_id': self.new.pk, 'reason':'Guest request'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.old.refresh_from_db(); self.new.refresh_from_db(); self.assignment.refresh_from_db(); previous.refresh_from_db()
        self.assertEqual(self.new.status, Room.Status.OCCUPIED)
        self.assertEqual(self.old.status, Room.Status.AVAILABLE)
        self.assertEqual(self.old.housekeeping_status, Room.HousekeepingStatus.DIRTY)
        self.assertEqual(self.assignment.room_id, self.new.pk)
        self.assertEqual(self.assignment.checked_in_at, now)
        self.assertIsNotNone(previous.released_at)
        current=StayRoom.objects.get(stay=stay, room=self.new, released_at__isnull=True)
        self.assertEqual(current.assignment_reason, 'Guest request')
        self.assertTrue(stay.events.filter(details__reason='Guest request').exists())

    def test_rejects_duplicate_within_same_booking(self):
        from apps.bookings.models import BookingRoom
        BookingRoom.objects.create(booking=self.booking, room=self.new, check_in=self.booking.check_in, check_out=self.booking.check_out)
        response = self.client.post(self.url, {'assignment_id': self.assignment.pk, 'room_id': self.new.pk}, format='json')
        self.assertEqual(response.status_code, 409, response.content)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.room_id, self.old.pk)

    def test_audit_failure_rolls_back_assignment(self):
        with patch('apps.bookings.services.booking_service.log_action', side_effect=RuntimeError('audit unavailable')):
            with self.assertRaises(RuntimeError):
                assign_room(self.assignment, new_room=self.new, staff_user=self.staff)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.room_id, self.old.pk)

    def test_replacement_options_are_suitable_and_permissions_apply(self):
        from apps.bookings.models import BookingRoom
        same_booking_room = make_room(self.rt, 'U103')
        BookingRoom.objects.create(booking=self.booking, room=same_booking_room, check_in=self.booking.check_in, check_out=self.booking.check_out)
        blocked = make_room(self.rt, 'U104')
        make_booking(make_guest('blocked-room@example.test'), self.rt, rooms=[blocked],
                     check_in=self.booking.check_in, check_out=self.booking.check_out)
        dirty = make_room(self.rt, 'U105'); dirty.housekeeping_status=Room.HousekeepingStatus.DIRTY;dirty.save()
        url = f'/api/admin/bookings/{self.booking.booking_reference}/rooms/{self.assignment.pk}/replacement-options/'
        res=self.client.get(url)
        self.assertEqual(res.status_code,200,res.content)
        self.assertEqual([r['id'] for r in res.data['data']['rooms']], [self.new.pk])
        self.auth(make_staff('no-booking-permission@example.test',User.Role.HOUSEKEEPING))
        self.assertEqual(self.client.get(url).status_code,403)

    def test_payment_and_booking_fields_are_unchanged(self):
        from apps.payments.models import Payment
        payment=Payment.objects.create(booking=self.booking,reference='URG-PAYMENT',provider=Payment.Provider.CASH,amount='500.00',status=Payment.Status.SUCCESS)
        before=(self.booking.guest_id,self.booking.check_in,self.booking.check_out,self.booking.amount_paid,self.booking.total_amount)
        res=self.client.post(self.url,{'assignment_id':self.assignment.pk,'room_id':self.new.pk,'reason':'Guest request'},format='json')
        self.assertEqual(res.status_code,200,res.content)
        self.booking.refresh_from_db(); payment.refresh_from_db()
        self.assertEqual(before,(self.booking.guest_id,self.booking.check_in,self.booking.check_out,self.booking.amount_paid,self.booking.total_amount))
        self.assertEqual(payment.booking_id,self.booking.pk)

    def test_unready_occupied_and_incompatible_room_rejected(self):
        for status in (Room.Status.OCCUPIED, Room.Status.OUT_OF_SERVICE, Room.Status.MAINTENANCE):
            self.new.status=status;self.new.save(update_fields=['status'])
            res=self.client.post(self.url,{'assignment_id':self.assignment.pk,'room_id':self.new.pk},format='json')
            self.assertEqual(res.status_code,409,res.content)
        other_type=make_room_type(name='Urgent other',slug='urgent-other')
        wrong=make_room(other_type,'U999')
        res=self.client.post(self.url,{'assignment_id':self.assignment.pk,'room_id':wrong.pk},format='json')
        self.assertEqual(res.status_code,409,res.content)
        self.assignment.refresh_from_db();self.assertEqual(self.assignment.room_id,self.old.pk)

    def test_another_active_stay_keeps_old_room_occupied(self):
        self.booking.status=Booking.Status.CHECKED_IN;self.booking.save(update_fields=['status'])
        self.assignment.checked_in_at=timezone.now();self.assignment.save(update_fields=['checked_in_at'])
        self.old.status=Room.Status.OCCUPIED;self.old.save(update_fields=['status'])
        other=make_booking(make_guest('active-stay@example.test'),self.rt,rooms=[],check_in=self.booking.check_in,check_out=self.booking.check_out,status=Booking.Status.CHECKED_IN)
        stay=Stay.objects.create(reference='STY-OTHER-ACTIVE',booking=other,guest=other.guest,status=Stay.Status.IN_HOUSE,expected_arrival=other.check_in,expected_departure=other.check_out)
        StayRoom.objects.create(stay=stay,room=self.old,actual_check_in_at=timezone.now())
        response=self.client.post(self.url,{'assignment_id':self.assignment.pk,'room_id':self.new.pk},format='json')
        self.assertEqual(response.status_code,200,response.content)
        self.old.refresh_from_db();self.assertEqual(self.old.status,Room.Status.OCCUPIED)
        self.assertEqual(self.old.housekeeping_status,Room.HousekeepingStatus.CLEAN)

    def test_room_history_for_elapsed_nights_survives_a_move(self):
        from apps.finance.services.accommodation_service import occupied_night_components
        today = hotel_today()
        self.booking.check_in = today - timedelta(days=1)
        self.booking.check_out = today + timedelta(days=1)
        self.booking.status = Booking.Status.CHECKED_IN
        self.booking.save(update_fields=['check_in', 'check_out', 'status'])
        arrived = timezone.now() - timedelta(days=1)
        self.assignment.check_in = self.booking.check_in
        self.assignment.check_out = self.booking.check_out
        self.assignment.checked_in_at = arrived
        self.assignment.save(update_fields=['check_in', 'check_out', 'checked_in_at'])
        self.old.status = Room.Status.OCCUPIED
        self.old.save(update_fields=['status'])
        stay = Stay.objects.create(reference='STY-HISTORY', booking=self.booking, guest=self.booking.guest,
                                   status=Stay.Status.IN_HOUSE, expected_arrival=self.booking.check_in,
                                   expected_departure=self.booking.check_out)
        StayRoom.objects.create(stay=stay, room=self.old, booking_room=self.assignment, actual_check_in_at=arrived)
        response = self.client.post(self.url, {'assignment_id': self.assignment.pk, 'room_id': self.new.pk}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        old_amount, old_rooms = occupied_night_components(stay, today - timedelta(days=1))
        new_amount, new_rooms = occupied_night_components(stay, today)
        self.assertEqual(old_amount, new_amount)
        self.assertEqual(old_rooms[0]['room_number'], self.old.room_number)
        self.assertEqual(new_rooms[0]['room_number'], self.new.room_number)

    def test_extension_conflicts_use_actual_assignment_room_type(self):
        from apps.bookings.models import BookingRoom
        from apps.bookings.services.extension_service import _blocked_rooms_for_extension
        other_type = make_room_type(name='Mixed inventory', slug='mixed-inventory')
        mixed_room = make_room(other_type, 'UMIX')
        BookingRoom.objects.create(booking=self.booking, room=mixed_room,
                                   check_in=self.booking.check_in, check_out=self.booking.check_out)
        make_booking(make_guest('mixed-conflict@example.test'), other_type, rooms=[mixed_room],
                     check_in=self.booking.check_out, check_out=self.booking.check_out + timedelta(days=2))
        blocked, unavailable = _blocked_rooms_for_extension(
            booking=self.booking, previous_check_out=self.booking.check_out,
            new_check_out=self.booking.check_out + timedelta(days=1))
        self.assertEqual([room.pk for room in blocked], [mixed_room.pk])
        self.assertEqual(unavailable, [])
