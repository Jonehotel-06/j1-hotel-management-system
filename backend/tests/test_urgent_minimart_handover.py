"""Front-desk cross-shift Mini Mart handover and split folio collection."""
from decimal import Decimal
from apps.accounts.models import User
from apps.bookings.models import Booking
from apps.finance.models import CashMovement
from apps.finance.services.cash_session_service import open_cash_session
from apps.finance.services.folio_service import booking_folio_charge_balance
from apps.guest_services.models import MiniMartSale
from apps.pos.models import PosTender
from tests.factories import make_staff
from tests.test_minimart_room_charge import RoomChargeFixtures, MART
from tests.base import BaseAPITestCase


class MiniMartHandoverTests(RoomChargeFixtures, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.room_charge_setup()
        self.booking.status = Booking.Status.CHECKED_IN
        self.booking.amount_paid = self.booking.total_amount
        self.booking.payment_status = Booking.PaymentStatus.PAID
        self.booking.save(update_fields=['status', 'amount_paid', 'payment_status'])
        self.auth(self.staff)

    def test_handover_later_two_payments_settle_folio_without_duplicate_stock(self):
        created = self.client.post(MART + 'checkout/', self.payload(), format='json')
        self.assertEqual(created.status_code, 200, created.content)
        self.assertEqual(booking_folio_charge_balance(booking=self.booking), Decimal('300.00'))
        other = make_staff('next-shift-mart@test.dev', role=User.Role.RECEPTIONIST)
        drawer = open_cash_session(cashier=other, actor=other)
        self.auth(other)
        history = self.client.get(MART + 'sales/')
        self.assertEqual(history.status_code, 200, history.content)
        self.assertEqual(history.data['data']['results'][0]['reference'], MiniMartSale.objects.get().order.reference)
        endpoint = f'/api/admin/bookings/{self.booking.booking_reference}/settle-balance/'
        first = {'amount': '100.00', 'provider': 'CASH',
                 'cash_session_reference': drawer.reference, 'idempotency_key': 'mart-handover-cash', 'include_unbilled': True}
        cash = self.client.post(endpoint, first, format='json')
        self.assertEqual(cash.status_code, 201, cash.content)
        replay = self.client.post(endpoint, first, format='json')
        self.assertEqual(replay.status_code, 201, replay.content)
        self.assertTrue(replay.data['data']['replayed'])
        self.assertEqual(booking_folio_charge_balance(booking=self.booking), Decimal('200.00'))
        bank = self.client.post(endpoint, {'amount': '200.00',
                                'provider': 'BANK_TRANSFER', 'external_reference': 'MART-TRANSFER-001',
                                'idempotency_key': 'mart-handover-transfer', 'include_unbilled': True}, format='json')
        self.assertEqual(bank.status_code, 201, bank.content)
        self.assertEqual(booking_folio_charge_balance(booking=self.booking), Decimal('0.00'))
        drawer.refresh_from_db()
        self.assertEqual(drawer.expected_cash, Decimal('100.00'))
        self.assertEqual(CashMovement.objects.filter(cash_session=drawer).count(), 1)
        self.assertEqual(self.balance(), 3)
        self.assertEqual(MiniMartSale.objects.count(), 1)
        self.assertFalse(PosTender.objects.filter(order=MiniMartSale.objects.get().order).exists())

    def test_checkout_folio_route_accepts_cash_then_transfer(self):
        self.assertEqual(self.client.post(MART + 'checkout/', self.payload(), format='json').status_code, 200)
        ref = self.booking.booking_reference
        endpoint = f'/api/admin/bookings/{ref}/settle-balance/'
        cash = {'amount': '125.00', 'provider': 'CASH', 'cash_session_reference': self.session.reference,
                'idempotency_key': 'mart-folio-cash', 'include_unbilled': True}
        first = self.client.post(endpoint, cash, format='json')
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(Decimal(first.data['data']['folio']['outstanding_balance']), Decimal('175.00'))
        again = self.client.post(endpoint, cash, format='json')
        self.assertTrue(again.data['data']['replayed'])
        second = self.client.post(endpoint, {'amount': '175.00', 'provider': 'BANK_TRANSFER',
                    'external_reference': 'MART-FOLIO-TRANSFER-1', 'idempotency_key': 'mart-folio-bank',
                    'include_unbilled': True}, format='json')
        self.assertEqual(second.status_code, 201, second.content)
        self.assertEqual(Decimal(second.data['data']['folio']['outstanding_balance']), Decimal('0.00'))
        self.session.refresh_from_db()
        self.assertEqual(self.session.expected_cash, Decimal('125.00'))
        self.assertEqual(CashMovement.objects.filter(cash_session=self.session).count(), 1)
