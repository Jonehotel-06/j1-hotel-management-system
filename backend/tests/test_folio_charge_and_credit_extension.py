"""Issues 2 and 5 — folio-charged sales settle once, and extensions can be on credit.

Issue 2 (Mini Mart / POS / Room Service sync): a sale billed to a guest's folio
creates no till tender, so the old "net_total - captured tenders" arithmetic
reported it as permanently uncollected money even after the guest paid the
bill. The tests below pin the corrected behaviour: the sale reports the FOLIO's
live settlement, partial payment is reflected, history is preserved, and the
same money is never offered for a second, independent collection at the till.

Issue 5 (extend a stay on credit): the extension charge is posted to the folio
as an unpaid receivable EXACTLY ONCE, no payment row is fabricated, and the
guest's balance reflects it until real money is recorded.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError

from apps.accounts.models import User
from apps.bookings.models import BookingExtension
from apps.bookings.services import extension_service
from apps.core.utils import hotel_today
from apps.finance.models import FinancialTransaction, FolioPosting
from apps.finance.services.folio_charge_status import (
    NOT_CHARGED,
    OUTSTANDING,
    PARTIALLY_SETTLED,
    SETTLED,
    settlement_for_order,
)
from apps.pos.models import PosOrder
from apps.stays.models import Stay

from .base import BaseAPITestCase
from .factories import make_booking, make_guest, make_room, make_room_type, make_staff


class _FakeFolio:
    reference = "FOLIO-TEST-1"


class _FakeOrder:
    """Minimal stand-in exposing the two attributes the resolver reads."""

    def __init__(self, folio_id, reference, pk=4242, charge_transaction_id=None):
        self.folio_id = folio_id
        self.reference = reference
        self.pk = pk
        self.charge_transaction_id = charge_transaction_id
        self.net_total = Decimal("0.00")
        self.folio = _FakeFolio() if folio_id else None


class FolioChargeSettlementTests(BaseAPITestCase):
    """The single source of truth for a folio-charged sale's money."""

    def setUp(self):
        super().setUp()
        self.actor = make_staff(role=User.Role.CASHIER, email="folio-pos@example.test")
        room_type = make_room_type(name="Folio suite", price="20000.00")
        room = make_room(room_type=room_type, number="501")
        booking = make_booking(
            make_guest("folio-guest@example.test"),
            room_type,
            rooms=[room],
            check_in=hotel_today(),
            check_out=hotel_today() + timedelta(days=2),
            total="40000.00",
            amount_paid="0.00",
        )
        self.stay = Stay.objects.create(
            reference=f"STY-{booking.booking_reference}",
            booking=booking,
            guest=booking.guest,
            status=Stay.Status.IN_HOUSE,
            expected_arrival=booking.check_in,
            expected_departure=booking.check_out,
        )

    def _folio_charge(self, amount="5000.00"):
        """Post the kind of folio charge a room-billed sale creates."""
        from apps.finance.models import FinancialLine
        from apps.finance.services import accounting
        from apps.finance.services.folio_service import get_or_create_main_folio_for_stay
        from apps.finance.services.ledger_service import create_posted_transaction

        folio, _ = get_or_create_main_folio_for_stay(stay=self.stay, actor=self.actor)
        transaction_row, _ = create_posted_transaction(
            transaction_type=FinancialTransaction.Type.OTHER_CHARGE,
            source_key="test-minimart-charge",
            idempotency_key="test-minimart-charge",
            actor=self.actor,
            source_reference="MART-TEST-1",
            narrative="Mini Mart room charge",
            currency="NGN",
            business_date=hotel_today(),
            lines=[
                {
                    "account_code": accounting.ACCOUNTS_RECEIVABLE,
                    "direction": FinancialLine.Direction.DEBIT,
                    "amount": Decimal(amount),
                    "folio": folio,
                    "description": "Mini Mart charge",
                },
                {
                    "account_code": accounting.OTHER_OPERATING_REVENUE,
                    "direction": FinancialLine.Direction.CREDIT,
                    "amount": Decimal(amount),
                    "description": "Mini Mart revenue",
                },
            ],
            postings=[
                {
                    "line_index": 0,
                    "folio": folio,
                    "kind": FolioPosting.Kind.CHARGE,
                    "effect": FolioPosting.Effect.DEBIT,
                    "amount": Decimal(amount),
                    "source_reference": "MART-TEST-1",
                    "description": "Mini Mart charge",
                }
            ],
        )
        return folio, transaction_row

    def _order(self, folio, transaction_row, reference="MART-TEST-1"):
        return _FakeOrder(folio.pk, reference, charge_transaction_id=transaction_row.pk)

    def test_an_unpaid_folio_charge_reports_its_outstanding_amount(self):
        folio, charge_transaction = self._folio_charge()
        state = settlement_for_order(self._order(folio, charge_transaction))
        self.assertEqual(state["amount_charged"], Decimal("5000.00"))
        self.assertEqual(state["amount_settled"], Decimal("0.00"))
        self.assertEqual(state["outstanding"], Decimal("5000.00"))
        self.assertEqual(state["settlement_state"], OUTSTANDING)

    def test_a_paid_folio_charge_no_longer_reads_as_uncollected(self):
        """This is the reported bug: paid bill, sale still shown as owed."""
        from apps.finance.models import FinancialLine
        from apps.finance.services import accounting
        from apps.finance.services.ledger_service import create_posted_transaction

        folio, charge_transaction = self._folio_charge()
        create_posted_transaction(
            transaction_type=FinancialTransaction.Type.PAYMENT_COLLECTION,
            source_key="test-folio-payment",
            idempotency_key="test-folio-payment",
            actor=self.actor,
            source_reference="MART-TEST-1",
            narrative="Guest settled the Mini Mart charge",
            currency="NGN",
            business_date=hotel_today(),
            lines=[
                {
                    "account_code": accounting.CASH_ON_HAND,
                    "direction": FinancialLine.Direction.DEBIT,
                    "amount": Decimal("5000.00"),
                    "folio": folio,
                    "description": "Cash received",
                },
                {
                    "account_code": accounting.ACCOUNTS_RECEIVABLE,
                    "direction": FinancialLine.Direction.CREDIT,
                    "amount": Decimal("5000.00"),
                    "folio": folio,
                    "description": "Settled receivable",
                },
            ],
            postings=[
                {
                    # Points at the guest-receivable line, which is what a folio
                    # posting is required to derive from.
                    "line_index": 1,
                    "folio": folio,
                    "kind": FolioPosting.Kind.PAYMENT,
                    "effect": FolioPosting.Effect.CREDIT,
                    "amount": Decimal("5000.00"),
                    "source_reference": "MART-TEST-1",
                    "description": "Settlement of MART-TEST-1",
                }
            ],
        )
        state = settlement_for_order(self._order(folio, charge_transaction))
        self.assertEqual(state["settlement_state"], SETTLED)
        self.assertEqual(state["outstanding"], Decimal("0.00"))

    def test_a_part_payment_reports_the_remainder_not_the_whole_amount(self):
        from apps.finance.models import FinancialLine
        from apps.finance.services import accounting
        from apps.finance.services.ledger_service import create_posted_transaction

        folio, charge_transaction = self._folio_charge()
        create_posted_transaction(
            transaction_type=FinancialTransaction.Type.PAYMENT_COLLECTION,
            source_key="test-part-payment",
            idempotency_key="test-part-payment",
            actor=self.actor,
            source_reference="MART-TEST-1",
            narrative="Part payment",
            currency="NGN",
            business_date=hotel_today(),
            lines=[
                {
                    "account_code": accounting.CASH_ON_HAND,
                    "direction": FinancialLine.Direction.DEBIT,
                    "amount": Decimal("2000.00"),
                    "folio": folio,
                    "description": "Cash received",
                },
                {
                    "account_code": accounting.ACCOUNTS_RECEIVABLE,
                    "direction": FinancialLine.Direction.CREDIT,
                    "amount": Decimal("2000.00"),
                    "folio": folio,
                    "description": "Settled receivable",
                },
            ],
            postings=[
                {
                    # Points at the guest-receivable line, which is what a folio
                    # posting is required to derive from.
                    "line_index": 1,
                    "folio": folio,
                    "kind": FolioPosting.Kind.PAYMENT,
                    "effect": FolioPosting.Effect.CREDIT,
                    "amount": Decimal("2000.00"),
                    "source_reference": "MART-TEST-1",
                    "description": "Part settlement",
                }
            ],
        )
        state = settlement_for_order(self._order(folio, charge_transaction))
        self.assertEqual(state["settlement_state"], PARTIALLY_SETTLED)
        self.assertEqual(state["amount_settled"], Decimal("2000.00"))
        self.assertEqual(state["outstanding"], Decimal("3000.00"))

    def test_a_sale_that_was_never_charged_to_a_folio_is_not_charged(self):
        state = settlement_for_order(_FakeOrder(None, "DIRECT-1"))
        self.assertEqual(state["settlement_state"], NOT_CHARGED)
        self.assertEqual(state["outstanding"], Decimal("0.00"))

    def test_the_charge_posting_is_never_duplicated(self):
        self._folio_charge()
        self._folio_charge()  # same source key on purpose
        rows = FolioPosting.objects.filter(
            kind=FolioPosting.Kind.CHARGE, source_reference="MART-TEST-1"
        )
        self.assertEqual(rows.count(), 1, "history must not gain a second posting")


class ExtensionOnCreditTests(BaseAPITestCase):
    """Issue 5 — extend a stay without collecting money at the desk."""

    def setUp(self):
        super().setUp()
        self.manager = make_staff(role=User.Role.MANAGER, email="ext-manager@example.test")
        room_type = make_room_type(name="Extension suite", price="25000.00")
        room = make_room(room_type=room_type, number="601")
        self.booking = make_booking(
            make_guest("ext-guest@example.test"),
            room_type,
            rooms=[room],
            check_in=hotel_today(),
            check_out=hotel_today() + timedelta(days=1),
            total="25000.00",
            amount_paid="0.00",
        )
        self.stay = Stay.objects.create(
            reference=f"STY-{self.booking.booking_reference}",
            booking=self.booking,
            guest=self.booking.guest,
            status=Stay.Status.IN_HOUSE,
            expected_arrival=self.booking.check_in,
            expected_departure=self.booking.check_out,
        )

    def _extend(self, **overrides):
        values = dict(
            booking=self.booking,
            staff_user=self.manager,
            new_check_out=hotel_today() + timedelta(days=2),
            on_credit=True,
        )
        values.update(overrides)
        return extension_service.extend_booking(**values)

    def test_extension_on_credit_needs_no_payment_and_creates_none(self):
        from apps.payments.models import Payment

        before = Payment.objects.count()
        extension = self._extend()
        self.assertTrue(getattr(extension, "on_credit", False))
        self.assertEqual(extension.amount_paid, Decimal("0.00"))
        self.assertIsNone(extension.payment_id, "no payment may be fabricated")
        self.assertEqual(Payment.objects.count(), before)

        self.booking.refresh_from_db()
        self.assertEqual(
            self.booking.check_out, hotel_today() + timedelta(days=2),
            "the checkout date must move",
        )

    def test_the_extension_charge_lands_on_the_folio_as_an_open_receivable(self):
        extension = self._extend()

        transaction_row = extension.charge_transaction
        self.assertIsNotNone(transaction_row, "the folio receivable must be recorded")
        postings = FolioPosting.objects.filter(
            transaction=transaction_row, kind=FolioPosting.Kind.CHARGE
        )
        self.assertEqual(postings.count(), 1)
        self.assertEqual(postings.first().amount, extension.extension_amount)

        # Nothing on the folio says this money is paid.
        paid = FolioPosting.objects.filter(
            transaction=transaction_row, kind=FolioPosting.Kind.PAYMENT
        )
        self.assertEqual(paid.count(), 0)

    def test_a_repeat_does_not_bill_the_nights_twice(self):
        self._extend()
        count_before = FolioPosting.objects.filter(
            kind=FolioPosting.Kind.CHARGE,
            source_reference__startswith="extension-charge:",
        ).count()
        with self.assertRaises(Exception):
            self._extend()  # same target date: already extended / already charged
        count_after = FolioPosting.objects.filter(
            kind=FolioPosting.Kind.CHARGE,
            source_reference__startswith="extension-charge:",
        ).count()
        self.assertEqual(count_before, count_after, "the guest must not be billed twice")
        self.assertEqual(
            BookingExtension.objects.filter(booking=self.booking).count(), 1
        )

    def test_credit_cannot_be_combined_with_a_payment(self):
        with self.assertRaisesMessage(Exception, "credit"):
            self._extend(amount_paid=Decimal("5000.00"))
        self.booking.refresh_from_db()
        self.assertEqual(
            self.booking.check_out, hotel_today() + timedelta(days=1),
            "a refused request must change nothing",
        )

    def test_a_paid_extension_still_works_as_before(self):
        """Control case: the existing paid workflow is untouched."""
        from apps.payments.models import Payment

        before = Payment.objects.count()
        extension = self._extend(
            on_credit=False, amount_paid=None, provider="CASH"
        )
        self.assertFalse(getattr(extension, "on_credit", False))
        self.assertEqual(Payment.objects.count(), before + 1)
        self.assertGreater(extension.amount_paid, Decimal("0.00"))

    def test_an_extension_charge_of_zero_is_refused(self):
        """A zero-value charge would be a fictitious receivable."""
        from apps.finance.services.extension_charge_service import (
            post_extension_charge_to_folio,
        )

        with self.assertRaises(ValidationError):
            post_extension_charge_to_folio(
                booking=self.booking,
                extension_amount=Decimal("0.00"),
                new_check_out=hotel_today() + timedelta(days=2),
                nights=1,
                actor=self.manager,
            )
