from decimal import Decimal
from apps.accounts.models import User
from apps.bookings.models import BookingExtension
from apps.finance.models import CashMovement
from apps.finance.services.cash_session_service import open_cash_session
from apps.payments.models import Payment
from tests.factories import make_staff
from tests.test_stay_extension import StayExtensionTestBase


class ExtensionDrawerTests(StayExtensionTestBase):
    def test_cash_extension_posts_once_and_replays(self):
        booking = self.in_house()
        drawer = open_cash_session(cashier=self.rec, actor=self.rec)
        payload = {'additional_nights': 1, 'amount_paid': '10000.00', 'provider': 'CASH',
                   'cash_session_reference': drawer.reference, 'idempotency_key': 'ext-cash-1'}
        first = self.confirm(booking, payload)
        self.assertEqual(first.status_code, 200, first.content)
        replay = self.confirm(booking, payload)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.data['data']['idempotent'])
        drawer.refresh_from_db(); booking.refresh_from_db()
        self.assertEqual(drawer.expected_cash, Decimal('10000.00'))
        self.assertEqual(booking.amount_paid, Decimal('50000.00'))
        self.assertEqual(CashMovement.objects.filter(cash_session=drawer).count(), 1)
        self.assertEqual(Payment.objects.filter(booking=booking).count(), 1)
        self.assertEqual(BookingExtension.objects.filter(booking=booking).count(), 1)

    def test_other_cashiers_drawer_rolls_back_everything(self):
        booking = self.in_house(); previous = booking.check_out
        other = make_staff('extension-other@example.test', role=User.Role.RECEPTIONIST)
        drawer = open_cash_session(cashier=other, actor=other)
        response = self.confirm(booking, {'additional_nights': 1, 'amount_paid': '5000',
                              'cash_session_reference': drawer.reference, 'idempotency_key': 'ext-wrong-drawer'})
        self.assertIn(response.status_code, (400, 403), response.content)
        booking.refresh_from_db(); drawer.refresh_from_db()
        self.assertEqual(booking.check_out, previous)
        self.assertEqual(drawer.expected_cash, Decimal('0.00'))
        self.assertFalse(booking.extensions.exists())
        self.assertFalse(booking.payments.exists())

    def test_closed_drawer_and_missing_retry_key_rejected_without_extension(self):
        booking = self.in_house(); previous = booking.check_out
        drawer = open_cash_session(cashier=self.rec, actor=self.rec)
        res = self.confirm(booking, {'additional_nights': 1, 'amount_paid': '5000',
                                     'cash_session_reference': drawer.reference})
        self.assertEqual(res.status_code, 400, res.content)
        from apps.finance.models import CashSession
        CashSession.objects.filter(pk=drawer.pk).update(status=CashSession.Status.CLOSED)
        res = self.confirm(booking, {'additional_nights': 1, 'amount_paid': '5000',
                                     'cash_session_reference': drawer.reference, 'idempotency_key': 'closed-ext'})
        self.assertIn(res.status_code, (400, 403), res.content)
        booking.refresh_from_db()
        self.assertEqual(booking.check_out, previous)
        self.assertFalse(booking.extensions.exists())
        self.assertFalse(booking.payments.exists())
