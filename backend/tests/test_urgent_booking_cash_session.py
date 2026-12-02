"""Booking cash payments are linked to the cashier's own drawer."""
from decimal import Decimal
from apps.accounts.models import User
from apps.finance.models import CashMovement
from apps.finance.services.cash_session_service import open_cash_session
from tests.base import BaseAPITestCase
from tests.factories import make_booking, make_guest, make_room, make_room_type, make_staff

class BookingCashSessionTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.cashier=make_staff('booking-cashier@example.test', User.Role.RECEPTIONIST)
        self.rt=make_room_type()
        self.booking=make_booking(make_guest(),self.rt,rooms=[make_room(self.rt,'C101')],total='15000.00')
        self.session=open_cash_session(cashier=self.cashier,actor=self.cashier,opening_float='500.00')
        self.auth(self.cashier)
        self.body={'booking_reference':self.booking.booking_reference,'amount':'15000.00','provider':'CASH',
                   'cash_session_reference':self.session.reference,'stay_only':True,'include_unbilled':False,
                   'idempotency_key':'cash-browser-attempt-123'}

    def test_full_payment_updates_own_drawer_and_retry_is_idempotent(self):
        response=self.client.post('/api/admin/payments/record/',self.body,format='json')
        self.assertEqual(response.status_code,201,response.content)
        self.session.refresh_from_db();self.booking.refresh_from_db()
        self.assertEqual(self.session.expected_cash,Decimal('15500.00'))
        self.assertEqual(self.booking.amount_paid,Decimal('15000.00'))
        self.assertEqual(CashMovement.objects.filter(cash_session=self.session,type=CashMovement.Type.COLLECTION).count(),1)
        replay=self.client.post('/api/admin/payments/record/',self.body,format='json')
        self.assertEqual(replay.status_code,201,replay.content)
        self.assertTrue(replay.data['data']['replayed'])
        self.session.refresh_from_db();self.assertEqual(self.session.expected_cash,Decimal('15500.00'))
        self.assertEqual(self.booking.payments.count(),1)

    def test_wrong_cashier_no_session_and_overpayment_rejected(self):
        other=make_staff('different-cashier@example.test',User.Role.RECEPTIONIST)
        self.auth(other)
        res=self.client.post('/api/admin/payments/record/',self.body,format='json')
        self.assertEqual(res.status_code,403,res.content)
        self.auth(self.cashier)
        body={**self.body,'cash_session_reference':''}
        res=self.client.post('/api/admin/payments/record/',body,format='json')
        self.assertEqual(res.status_code,400,res.content)
        body={**self.body,'amount':'16000'}
        res=self.client.post('/api/admin/payments/record/',body,format='json')
        self.assertEqual(res.status_code,400,res.content)
        self.session.refresh_from_db();self.assertEqual(self.session.expected_cash,Decimal('500.00'))
        self.assertEqual(self.booking.payments.count(),0)
