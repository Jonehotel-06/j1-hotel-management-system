"""Financial-reporting acceptance tests for Bar Store stock sessions.

These tests exercise the existing POS charge/tender/refund workflows and the
existing BarStoreSession API. They do not create a parallel sales or payment
ledger.
"""
from datetime import timedelta
from decimal import Decimal

from apps.finance.models import FinancialControlPolicy, FinancialLine, FinancialTransaction
from apps.finance.services.cash_session_service import open_cash_session
from apps.finance.services.ledger_service import create_posted_transaction
from apps.inventory.services import bar_store_service
from apps.pos.models import MenuCategory, MenuItem, PosOrder, PosOrderReturn, PosTender
from apps.pos.services.order_service import (
    capture_direct_tender, create_order, submit_order, transition_order,
)
from apps.pos.services.return_service import confirm_return_refund, record_unopened_return

from .base import BaseAPITestCase
from .test_bar_store_bin_card import BarStoreFixtureMixin, D


BASE = "/api/admin/inventory/bar-store"


class BarStoreSessionFinancialSummaryTests(BarStoreFixtureMixin, BaseAPITestCase):
    """Actual bar orders, captured tenders and posted refunds by stock window."""

    def setUp(self):
        super().setUp()
        self.build_fixture(suffix="financial")
        self.open_stock(self.star_stock, self.bar_store, "1000", "financial-bar-opening")
        self.cash_session = None

    def _sell_total(self, amount):
        self.star.base_price = Decimal(str(amount)).quantize(Decimal("0.01"))
        self.star.save(update_fields=["base_price", "updated_at"])
        order = self.sell(1, actor=self.waiter)
        order.refresh_from_db()
        return order

    def _cash_drawer(self):
        if self.cash_session is None:
            self.cash_session = open_cash_session(
                cashier=self.cashier,
                actor=self.cashier,
                opening_float="0.00",
                location="Bar Store",
                terminal="Bar till",
            )
        return self.cash_session

    def _pay(self, order, method, amount):
        return capture_direct_tender(
            order=order,
            method=method,
            amount=Decimal(str(amount)),
            actor=self.cashier,
            cash_session=self._cash_drawer() if method == PosTender.Method.CASH else None,
            external_reference=f"FIN-{order.reference}-{method}",
        )

    def _summary(self, session):
        response = self.get(f"{BASE}/sessions/{session.reference}/")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["data"]["summary"]["financial_summary"]

    def _reverse_transaction(self, original, *, source_key):
        reversal_lines = []
        for line in original.lines.order_by("pk"):
            reversal_lines.append({
                "account_code": line.account_code,
                "direction": (
                    FinancialLine.Direction.CREDIT
                    if line.direction == FinancialLine.Direction.DEBIT
                    else FinancialLine.Direction.DEBIT
                ),
                "amount": line.amount,
                "description": f"Acceptance-test reversal of {original.reference}",
            })
        return create_posted_transaction(
            transaction_type=FinancialTransaction.Type.VOID,
            source_key=source_key,
            idempotency_key=source_key,
            actor=self.manager,
            source_reference=original.reference,
            narrative=f"Acceptance-test reversal of {original.reference}",
            currency=original.currency,
            reversal_of=original,
            lines=reversal_lines,
        )[0]

    def test_cash_only_session_uses_actual_captured_tender(self):
        session = self.open_session()
        order = self._sell_total("20000.00")
        self._pay(order, PosTender.Method.CASH, "20000.00")

        summary = self._summary(session)
        self.assertEqual(D(summary["cash_received"]), Decimal("20000.00"))
        self.assertEqual(D(summary["pos_card_received"]), Decimal("0.00"))
        self.assertEqual(D(summary["bank_transfer_received"]), Decimal("0.00"))
        self.assertEqual(D(summary["total_amount_sold"]), Decimal("20000.00"))
        self.assertEqual(D(summary["total_received"]), Decimal("20000.00"))
        self.assertEqual(D(summary["outstanding_balance"]), Decimal("0.00"))

    def test_split_payment_is_distributed_by_tender_method(self):
        session = self.open_session()
        order = self._sell_total("50000.00")
        self._pay(order, PosTender.Method.CASH, "20000.00")
        self._pay(order, PosTender.Method.CARD, "15000.00")
        self._pay(order, PosTender.Method.BANK_TRANSFER, "15000.00")

        # A restaurant collection in the same time window must not leak into
        # this Bar Store session's POS/Card total.
        restaurant_category = MenuCategory.objects.create(
            name="Financial test restaurant", slug="financial-test-restaurant",
            service_area=MenuCategory.ServiceArea.RESTAURANT,
        )
        restaurant_item = MenuItem.objects.create(
            category=restaurant_category, name="Restaurant item", sku="FIN-RESTAURANT-ITEM",
            base_price=Decimal("7000.00"),
        )
        restaurant_order, _created = create_order(
            mode=PosOrder.Mode.RESTAURANT,
            actor=self.waiter,
            lines=[{"menu_item_id": restaurant_item.pk, "quantity": 1}],
        )
        submit_order(order=restaurant_order, actor=self.waiter)
        transition_order(
            order=restaurant_order, target_status=PosOrder.Status.DELIVERED, actor=self.waiter,
        )
        capture_direct_tender(
            order=restaurant_order,
            method=PosTender.Method.CARD,
            amount=Decimal("7000.00"),
            actor=self.cashier,
            external_reference="FIN-RESTAURANT-CARD",
        )

        summary = self._summary(session)
        self.assertEqual(D(summary["cash_received"]), Decimal("20000.00"))
        self.assertEqual(D(summary["pos_card_received"]), Decimal("15000.00"))
        self.assertEqual(D(summary["bank_transfer_received"]), Decimal("15000.00"))
        self.assertEqual(D(summary["total_received"]), Decimal("50000.00"))
        self.assertEqual(D(summary["total_amount_sold"]), Decimal("50000.00"))
        self.assertEqual(summary["captured_tender_count"], 3)
        self.assertEqual(D(summary["outstanding_balance"]), Decimal("0.00"))

    def test_other_recorded_tender_methods_remain_separately_classified(self):
        session = self.open_session()
        order = self._sell_total("10000.00")
        self._pay(order, PosTender.Method.PAYSTACK, "2500.00")

        summary = self._summary(session)
        self.assertEqual(D(summary["cash_received"]), Decimal("0.00"))
        self.assertEqual(D(summary["pos_card_received"]), Decimal("0.00"))
        self.assertEqual(D(summary["bank_transfer_received"]), Decimal("0.00"))
        self.assertEqual(D(summary["other_received"]), Decimal("2500.00"))
        self.assertEqual(D(summary["total_received"]), Decimal("2500.00"))
        self.assertEqual(D(summary["outstanding_balance"]), Decimal("7500.00"))

    def test_unpaid_sale_is_not_included_in_any_received_method(self):
        session = self.open_session()
        self._sell_total("12000.00")

        summary = self._summary(session)
        self.assertEqual(D(summary["total_amount_sold"]), Decimal("12000.00"))
        self.assertEqual(D(summary["cash_received"]), Decimal("0.00"))
        self.assertEqual(D(summary["pos_card_received"]), Decimal("0.00"))
        self.assertEqual(D(summary["bank_transfer_received"]), Decimal("0.00"))
        self.assertEqual(D(summary["total_received"]), Decimal("0.00"))
        self.assertEqual(D(summary["outstanding_balance"]), Decimal("12000.00"))

    def test_partially_paid_sale_keeps_full_sales_value_and_shows_balance_due(self):
        session = self.open_session()
        order = self._sell_total("30000.00")
        self._pay(order, PosTender.Method.CASH, "10000.00")
        self._pay(order, PosTender.Method.CARD, "10000.00")
        self._pay(order, PosTender.Method.BANK_TRANSFER, "5000.00")

        summary = self._summary(session)
        self.assertEqual(D(summary["total_amount_sold"]), Decimal("30000.00"))
        self.assertEqual(D(summary["cash_received"]), Decimal("10000.00"))
        self.assertEqual(D(summary["pos_card_received"]), Decimal("10000.00"))
        self.assertEqual(D(summary["bank_transfer_received"]), Decimal("5000.00"))
        self.assertEqual(D(summary["total_received"]), Decimal("25000.00"))
        self.assertEqual(D(summary["outstanding_balance"]), Decimal("5000.00"))

    def test_closed_session_keeps_its_snapshot_when_a_later_session_collects_a_balance(self):
        first = self.open_session()
        first_order = self._sell_total("8000.00")
        bar_store_service.close_session(session=first, actor=self.keeper)
        first.refresh_from_db()
        closed_snapshot = first.closing_evidence["financial_summary"]
        self.assertEqual(D(closed_snapshot["outstanding_balance"]), Decimal("8000.00"))

        # This recorded collection is after the close boundary. It belongs to
        # the next stock window, but must not rewrite the first session's
        # signed-off financial snapshot.
        self._pay(first_order, PosTender.Method.CASH, "3000.00")
        second = self.open_session(session_date=self.today + timedelta(days=1))

        first_summary = self._summary(first)
        second_summary = self._summary(second)
        self.assertEqual(D(first_summary["cash_received"]), Decimal("0.00"))
        self.assertEqual(D(first_summary["outstanding_balance"]), Decimal("8000.00"))
        self.assertEqual(D(second_summary["cash_received"]), Decimal("3000.00"))
        self.assertEqual(D(second_summary["total_amount_sold"]), Decimal("0.00"))
        self.assertEqual(D(second_summary["outstanding_balance"]), Decimal("0.00"))

    def test_post_close_sale_and_collection_reversals_are_events_in_the_next_window(self):
        first = self.open_session()
        order = self._sell_total("7000.00")
        tender = self._pay(order, PosTender.Method.CARD, "7000.00")
        bar_store_service.close_session(session=first, actor=self.keeper)
        first.refresh_from_db()

        self._reverse_transaction(
            order.charge_transaction,
            source_key=f"test-late-reverse-charge:{order.reference}",
        )
        self._reverse_transaction(
            tender.collection_transaction,
            source_key=f"test-late-reverse-tender:{tender.reference}",
        )
        second = self.open_session(session_date=self.today + timedelta(days=1))

        first_summary = self._summary(first)
        second_summary = self._summary(second)
        self.assertEqual(D(first_summary["total_amount_sold"]), Decimal("7000.00"))
        self.assertEqual(D(first_summary["pos_card_received"]), Decimal("7000.00"))
        self.assertEqual(D(first_summary["net_received"]), Decimal("7000.00"))
        self.assertEqual(second_summary["sales_order_count"], 0)
        self.assertEqual(D(second_summary["sales_reversals"]), Decimal("7000.00"))
        self.assertEqual(D(second_summary["total_amount_sold"]), Decimal("-7000.00"))
        self.assertEqual(D(second_summary["pos_card_received"]), Decimal("0.00"))
        self.assertEqual(D(second_summary["pos_card_collections_reversed"]), Decimal("7000.00"))
        self.assertEqual(D(second_summary["net_received"]), Decimal("-7000.00"))
        self.assertEqual(D(second_summary["outstanding_balance"]), Decimal("0.00"))

    def test_post_close_refund_reversal_reopens_refund_obligation(self):
        first = self.open_session()
        order = self._sell_total("20000.00")
        tender = self._pay(order, PosTender.Method.CARD, "20000.00")
        policy = FinancialControlPolicy.objects.get(name="Default financial controls")
        policy.refund_manager_approval_threshold = Decimal("100000.00")
        policy.save(update_fields=["refund_manager_approval_threshold", "updated_at"])
        returned, _created = record_unopened_return(
            order=order,
            lines=[{
                "order_line_id": order.lines.first().pk,
                "quantity_returned": 1,
            }],
            actor=self.manager,
            reason="Acceptance test refund reversal",
            idempotency_key="bar-session-financial-refund-reversal",
            refund_method=PosOrderReturn.RefundMethod.CARD,
        )
        confirm_return_refund(
            record=returned,
            actor=self.manager,
            refund_method=PosOrderReturn.RefundMethod.CARD,
            provider_reference=f"REF-{tender.reference}",
        )
        returned.refresh_from_db()
        bar_store_service.close_session(session=first, actor=self.keeper)
        first.refresh_from_db()

        self._reverse_transaction(
            returned.refund_transaction,
            source_key=f"test-late-reverse-refund:{returned.reference}",
        )
        second = self.open_session(session_date=self.today + timedelta(days=1))

        first_summary = self._summary(first)
        second_summary = self._summary(second)
        self.assertEqual(D(first_summary["total_refunds_paid"]), Decimal("20000.00"))
        self.assertEqual(D(first_summary["net_received"]), Decimal("0.00"))
        self.assertEqual(D(second_summary["total_refunds_paid"]), Decimal("0.00"))
        self.assertEqual(D(second_summary["pos_card_refund_reversals_received"]), Decimal("20000.00"))
        self.assertEqual(D(second_summary["net_received"]), Decimal("20000.00"))
        self.assertEqual(D(second_summary["pending_refunds"]), Decimal("20000.00"))
        self.assertEqual(second_summary["pending_refund_count"], 1)

    def test_sessions_do_not_mix_and_closed_financial_summary_is_preserved(self):
        first = self.open_session()
        first_order = self._sell_total("8000.00")
        self._pay(first_order, PosTender.Method.CASH, "8000.00")
        bar_store_service.close_session(session=first, actor=self.keeper)
        first.refresh_from_db()
        self.assertEqual(
            D(first.closing_evidence["financial_summary"]["total_amount_sold"]),
            Decimal("8000.00"),
        )

        second = self.open_session(session_date=self.today + timedelta(days=1))
        second_order = self._sell_total("5000.00")
        self._pay(second_order, PosTender.Method.BANK_TRANSFER, "5000.00")

        first_summary = self._summary(first)
        second_summary = self._summary(second)
        self.assertEqual(D(first_summary["cash_received"]), Decimal("8000.00"))
        self.assertEqual(D(first_summary["bank_transfer_received"]), Decimal("0.00"))
        self.assertEqual(D(first_summary["total_amount_sold"]), Decimal("8000.00"))
        self.assertEqual(D(second_summary["cash_received"]), Decimal("0.00"))
        self.assertEqual(D(second_summary["bank_transfer_received"]), Decimal("5000.00"))
        self.assertEqual(D(second_summary["total_amount_sold"]), Decimal("5000.00"))

    def test_cancellations_reversals_and_completed_refunds_are_not_misreported(self):
        session = self.open_session()

        cancelled, _created = create_order(
            mode=PosOrder.Mode.BAR,
            actor=self.waiter,
            lines=[{"menu_item_id": self.star.pk, "quantity": 1}],
        )
        transition_order(order=cancelled, target_status=PosOrder.Status.CANCELLED, actor=self.waiter)
        self.assertFalse(cancelled.charge_transaction_id)

        # A real, posted reversal of both the sale charge and its tender is
        # shown as a separate event, so gross activity and the net are distinct.
        reversed_order = self._sell_total("7000.00")
        reversed_tender = self._pay(reversed_order, PosTender.Method.CARD, "7000.00")
        self._reverse_transaction(
            reversed_order.charge_transaction,
            source_key=f"test-reverse-charge:{reversed_order.reference}",
        )
        self._reverse_transaction(
            reversed_tender.collection_transaction,
            source_key=f"test-reverse-tender:{reversed_tender.reference}",
        )

        # A return credit is also ledger evidence: when that credit is itself
        # reversed, the POS returned_amount snapshot must not keep extinguishing
        # the sale's outstanding balance.
        reversed_credit_order = self._sell_total("9000.00")
        reversed_credit, _created = record_unopened_return(
            order=reversed_credit_order,
            lines=[{
                "order_line_id": reversed_credit_order.lines.first().pk,
                "quantity_returned": 1,
            }],
            actor=self.manager,
            reason="Acceptance test reversed return credit",
            idempotency_key="bar-session-financial-reversed-credit",
            refund_method=PosOrderReturn.RefundMethod.NONE,
        )
        self._reverse_transaction(
            reversed_credit.credit_transaction,
            source_key=f"test-reverse-credit:{reversed_credit.reference}",
        )

        # The return workflow records a posted sale credit and a separately
        # confirmed card refund. The original receipt remains immutable; the
        # session reports the refund separately and nets the return from sales.
        returned_order = self._sell_total("20000.00")
        paid_tender = self._pay(returned_order, PosTender.Method.CARD, "20000.00")
        policy = FinancialControlPolicy.objects.get(name="Default financial controls")
        policy.refund_manager_approval_threshold = Decimal("100000.00")
        policy.save(update_fields=["refund_manager_approval_threshold", "updated_at"])
        returned, created = record_unopened_return(
            order=returned_order,
            lines=[{
                "order_line_id": returned_order.lines.first().pk,
                "quantity_returned": 1,
            }],
            actor=self.manager,
            reason="Acceptance test returned unopened item",
            idempotency_key="bar-session-financial-return",
            refund_method=PosOrderReturn.RefundMethod.CARD,
        )
        self.assertTrue(created)
        self.assertEqual(returned.refund_status, PosOrderReturn.RefundStatus.PROCESSING)
        pending_summary = self._summary(session)
        self.assertEqual(D(pending_summary["pending_refunds"]), Decimal("20000.00"))
        self.assertEqual(pending_summary["pending_refund_count"], 1)
        self.assertEqual(D(pending_summary["total_refunds_paid"]), Decimal("0.00"))
        confirm_return_refund(
            record=returned,
            actor=self.manager,
            refund_method=PosOrderReturn.RefundMethod.CARD,
            provider_reference=f"REF-{paid_tender.reference}",
        )

        summary = self._summary(session)
        self.assertEqual(summary["sales_order_count"], 3)
        self.assertEqual(summary["sales_return_count"], 2)
        self.assertEqual(summary["sales_reversal_count"], 1)
        self.assertEqual(summary["sales_return_reversal_count"], 1)
        self.assertEqual(summary["captured_tender_count"], 2)
        self.assertEqual(summary["collection_reversal_count"], 1)
        self.assertEqual(summary["refund_count"], 1)
        self.assertEqual(D(summary["sales_value_before_returns"]), Decimal("36000.00"))
        self.assertEqual(D(summary["sales_returns"]), Decimal("29000.00"))
        self.assertEqual(D(summary["sales_reversals"]), Decimal("7000.00"))
        self.assertEqual(D(summary["sales_return_reversals"]), Decimal("9000.00"))
        self.assertEqual(D(summary["total_amount_sold"]), Decimal("9000.00"))
        self.assertEqual(D(summary["pos_card_received"]), Decimal("27000.00"))
        self.assertEqual(D(summary["pos_card_collections_reversed"]), Decimal("7000.00"))
        self.assertEqual(D(summary["pos_card_refunded"]), Decimal("20000.00"))
        self.assertEqual(D(summary["total_refunds_paid"]), Decimal("20000.00"))
        self.assertEqual(D(summary["pending_refunds"]), Decimal("0.00"))
        self.assertEqual(summary["pending_refund_count"], 0)
        self.assertEqual(D(summary["net_received"]), Decimal("0.00"))
        self.assertEqual(D(summary["outstanding_balance"]), Decimal("9000.00"))
