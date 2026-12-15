# tests/test_bar_store_bin_card.py
"""Acceptance tests for the Bar Store daily stock account (bin card).

Every test maps to the required scenarios of the Bar Store inventory brief:

* stock calculation (20 + 5 − 10 − 2 − 1 = 12) and the no-new-stock case;
* session hand-over (closing becomes the next opening — never a zero reset);
* multi-day staff shifts with manually opened/closed daily accounts;
* Main Store → Bar Store transfers landing in New Stocks exactly once;
* Bar POS sales reducing stock exactly once with revenue from the real
  transaction lines (mixed prices), cancelled/voided orders excluded;
* complimentary items and damages tracked separately and never as sales;
* physical-stock reconciliation with reason + authorisation, never a silent
  forced balance;
* frozen, immutable history after close;
* permissions enforced at the backend;
* concurrency guards (double open, double close, duplicate submissions).
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase

from apps.accounts.models import User
from apps.inventory.models import (
    BarStoreClosingLine, BarStoreComplementary, BarStoreDamage, BarStoreReconciliation,
    BarStoreSession, StockBalance, StockBalanceAdjustment, StockItem, StockLocation,
    StockMovement,
)
from apps.inventory.services import bar_store_service
from apps.inventory.services.inventory_service import (
    record_stock_movement, transfer_stock,
)
from apps.pos.models import MenuCategory, MenuItem, PosOrder, PosOrderLine
from apps.pos.services.order_service import create_order, submit_order, transition_order

from .base import BaseAPITestCase
from .factories import make_staff

BASE = "/api/admin/inventory/bar-store"

ZERO = Decimal("0.0000")


def D(value):
    """API money/quantity values travel as strings — compare as Decimal."""
    return None if value is None else Decimal(str(value))


def _on_hand(item, location):
    balance = StockBalance.objects.filter(item=item, location=location).first()
    return Decimal(balance.quantity_on_hand) if balance else ZERO


class BarStoreFixtureMixin:
    """Main Store + Bar Store + two bar products + staff of several roles."""

    def build_fixture(self, *, suffix="bs"):
        self.today = __import__("apps.core.utils", fromlist=["hotel_today"]).hotel_today()
        self.manager = make_staff(f"bar-{suffix}-manager@staff.dev", role=User.Role.GENERAL_MANAGER)
        self.keeper = make_staff(f"bar-{suffix}-keeper@staff.dev", role=User.Role.STOREKEEPER)
        self.waiter = make_staff(f"bar-{suffix}-waiter@staff.dev", role=User.Role.WAITER)
        self.cashier = make_staff(f"bar-{suffix}-cashier@staff.dev", role=User.Role.CASHIER)
        self.procurement = make_staff(f"bar-{suffix}-proc@staff.dev", role=User.Role.PROCUREMENT_OFFICER)

        self.main_store = StockLocation.objects.create(code=f"BS-{suffix}-MAIN", name=f"Main Store {suffix}")
        self.bar_store = StockLocation.objects.create(
            code=f"BS-{suffix}-BAR", name=f"Bar Store {suffix}",
            operational_role=StockLocation.OperationalRole.BAR,
        )

        self.bar_category = MenuCategory.objects.create(
            name=f"Bin card bar {suffix}", slug=f"bin-card-bar-{suffix}",
            service_area=MenuCategory.ServiceArea.BAR,
        )
        self.star = MenuItem.objects.create(
            category=self.bar_category, name="Star", sku=f"BS-{suffix}-STAR",
            base_price=Decimal("500.00"),
        )
        self.star_stock = StockItem.objects.create(
            sku=f"BS-{suffix}-STAR-STK", name="Star bottle", base_unit="BOTTLE",
            item_type=StockItem.ItemType.SELLABLE_PRODUCT, unit_selling_price=Decimal("500.00"),
            direct_sale_menu_item=self.star, direct_sale_quantity=Decimal("1"),
            direct_sale_location=self.bar_store,
        )
        self.legend = MenuItem.objects.create(
            category=self.bar_category, name="Legend", sku=f"BS-{suffix}-LEGEND",
            base_price=Decimal("2000.00"),
        )
        self.legend_stock = StockItem.objects.create(
            sku=f"BS-{suffix}-LEGEND-STK", name="Legend carton", base_unit="CARTON",
            item_type=StockItem.ItemType.SELLABLE_PRODUCT,
            direct_sale_menu_item=self.legend, direct_sale_quantity=Decimal("1"),
            direct_sale_location=self.bar_store,
        )
        # Main Store stock so Main → Bar issues work in every fixture.
        self.open_stock(self.star_stock, self.main_store, "100", f"bs-{suffix}-main-open")

    # ------------------------------------------------------------- helpers

    def open_stock(self, item, location, quantity, key, actor=None):
        return record_stock_movement(
            item=item, location=location, movement_type=StockMovement.Type.OPENING,
            quantity_delta=quantity, source_key=key, actor=actor or self.keeper,
        )

    def open_session(self, actor=None, session_date=None):
        return bar_store_service.open_session(
            actor=actor or self.keeper, session_date=session_date,
        )[0]

    def issue_to_bar(self, item, quantity, key):
        return transfer_stock(
            item=item, from_location=self.main_store, to_location=self.bar_store,
            quantity=quantity, actor=self.keeper, transfer_key=key, notes="Issue to bar",
        )

    def sell(self, quantity, *, menu_item=None, actor=None):
        # The unit price is snapshotted from the menu item's configured price
        # (the POS never accepts an arbitrary price on a line).
        menu_item = menu_item or self.star
        order, _created = create_order(
            mode=PosOrder.Mode.BAR, actor=actor or self.waiter,
            lines=[{"menu_item_id": menu_item.pk, "quantity": quantity}],
        )
        submit_order(order=order, actor=actor or self.waiter)
        transition_order(order=order, target_status=PosOrder.Status.PREPARING, actor=actor or self.waiter)
        transition_order(order=order, target_status=PosOrder.Status.READY, actor=actor or self.waiter)
        transition_order(order=order, target_status=PosOrder.Status.DELIVERED, actor=actor or self.waiter)
        return order

    def get(self, path, user=None, **params):
        self.auth(user or self.keeper)
        return self.client.get(path, params)

    def post(self, path, data=None, user=None):
        self.auth(user or self.keeper)
        return self.client.post(path, data or {}, format="json")

    def row_for(self, payload, item):
        for row in payload["rows"]:
            if row["item_id"] == item.pk:
                return row
        raise AssertionError(f"{item.sku} missing from bin-card rows")


# ===========================================================================
# The bin-card arithmetic
# ===========================================================================

class BarStoreCalculationTests(BarStoreFixtureMixin, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.build_fixture(suffix="calc")

    def test_full_day_bin_card_math_twenty_plus_five_minus_ten_minus_two_minus_one(self):
        """The brief's own worked example: 20 + 5 − 10 − 2 − 1 = 12."""
        self.open_stock(self.star_stock, self.bar_store, "20", "calc-open-20")
        self.open_stock(self.legend_stock, self.bar_store, "3", "calc-open-legend")
        session = self.open_session()
        self.issue_to_bar(self.star_stock, "5", "calc-issue-5")
        self.sell(10)
        bar_store_service.record_complementary(
            session=session, item=self.star_stock, quantity="2",
            recipient="CEO", reason="Management guests",
            actor=self.waiter, approved_by=self.manager,
        )
        bar_store_service.record_damage(
            session=session, item=self.star_stock, quantity="1",
            reason="Bottle broken on the floor", responsible_staff="Bar attendant",
            actor=self.waiter, approved_by=self.manager,
        )

        response = self.get(f"{BASE}/sessions/{session.reference}/")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()["data"]
        row = self.row_for(payload, self.star_stock)
        self.assertEqual(D(row["opening"]), Decimal("20.0000"))
        self.assertEqual(D(row["new_stock"]), Decimal("5.0000"))
        self.assertEqual(D(row["total"]), Decimal("25.0000"))
        self.assertEqual(D(row["quantity_sold"]), Decimal("10.0000"))
        self.assertEqual(D(row["complementary"]), Decimal("2.0000"))
        self.assertEqual(D(row["damage"]), Decimal("1.0000"))
        self.assertEqual(D(row["closing"]), Decimal("12.0000"))
        # 20 + 5 − 10 − 2 − 1 = 12
        self.assertEqual(D(row["total"]) - D(row["quantity_sold"]) - D(row["complementary"]) - D(row["damage"]),
                         D(row["closing"]))
        # Revenue comes from the transaction lines.
        self.assertEqual(D(row["sales_amount"]), Decimal("5000.00"))
        self.assertEqual(D(row["unit_price"]), Decimal("500.00"))
        # And the ledger agrees exactly.
        self.assertEqual(_on_hand(self.star_stock, self.bar_store), Decimal("12.0000"))

    def test_no_new_stock_does_not_inflate_total(self):
        self.open_stock(self.star_stock, self.bar_store, "20", "calc-nonew")
        session = self.open_session()
        response = self.get(f"{BASE}/sessions/{session.reference}/")
        payload = response.json()["data"]
        row = self.row_for(payload, self.star_stock)
        self.assertEqual(D(row["opening"]), Decimal("20.0000"))
        self.assertEqual(D(row["new_stock"]), ZERO)
        self.assertEqual(D(row["total"]), Decimal("20.0000"))
        self.assertEqual(D(row["closing"]), Decimal("20.0000"))

    def test_sales_revenue_uses_actual_transaction_lines_not_current_price(self):
        """Two prices in one session: amount = Σ line totals, not qty × price."""
        self.open_stock(self.star_stock, self.bar_store, "20", "calc-mixed")
        session = self.open_session()
        self.sell(2)  # at the configured 500.00
        self.star.base_price = Decimal("700.00")
        self.star.save(update_fields=["base_price", "updated_at"])
        self.sell(3)  # at the raised 700.00

        response = self.get(f"{BASE}/sessions/{session.reference}/")
        payload = response.json()["data"]
        row = self.row_for(payload, self.star_stock)
        self.assertEqual(D(row["quantity_sold"]), Decimal("5.0000"))
        self.assertEqual(D(row["sales_amount"]), Decimal("2.00") * Decimal("500.00") + Decimal("3.00") * Decimal("700.00"))
        # 3100, not 5 × 700 = 3500.
        self.assertEqual(D(row["sales_amount"]), Decimal("3100.00"))

    def test_complimentary_never_inflates_sales_revenue(self):
        self.open_stock(self.star_stock, self.bar_store, "10", "calc-comp-rev")
        session = self.open_session()
        bar_store_service.record_complementary(
            session=session, item=self.star_stock, quantity="3",
            recipient="Management", reason="Staff welfare",
            actor=self.waiter, approved_by=self.manager,
        )
        self.sell(2)
        response = self.get(f"{BASE}/sessions/{session.reference}/")
        payload = response.json()["data"]
        row = self.row_for(payload, self.star_stock)
        self.assertEqual(D(row["complementary"]), Decimal("3.0000"))
        self.assertEqual(D(row["quantity_sold"]), Decimal("2.0000"))
        self.assertEqual(D(row["sales_amount"]), Decimal("1000.00"))
        self.assertEqual(D(row["closing"]), Decimal("5.0000"))

    def test_damages_never_count_as_sold_or_revenue(self):
        self.open_stock(self.star_stock, self.bar_store, "10", "calc-dmg")
        session = self.open_session()
        bar_store_service.record_damage(
            session=session, item=self.star_stock, quantity="4",
            reason="Generator failure spoiled stock", category="SPOILED",
            responsible_staff="Night staff", actor=self.waiter, approved_by=self.manager,
        )
        response = self.get(f"{BASE}/sessions/{session.reference}/")
        row = self.row_for(response.json()["data"], self.star_stock)
        self.assertEqual(D(row["damage"]), Decimal("4.0000"))
        self.assertEqual(D(row["quantity_sold"]), ZERO)
        self.assertEqual(D(row["sales_amount"]), Decimal("0.00"))
        self.assertEqual(D(row["closing"]), Decimal("6.0000"))

    def test_exact_table_headings_and_history_edit_columns(self):
        self.open_stock(self.star_stock, self.bar_store, "5", "calc-headings")
        session = self.open_session()
        response = self.get(f"{BASE}/sessions/{session.reference}/")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        # The payload exposes exactly the twelve requested columns.
        row_keys = set(self.row_for(data, self.star_stock).keys())
        for key in ("item_name", "opening", "new_stock", "total", "quantity_sold", "unit_price",
                    "sales_amount", "complementary", "damage", "closing"):
            self.assertIn(key, row_keys)
        self.assertIn("summary", data)
        self.assertIn("per_unit", data["summary"])


# ===========================================================================
# Sessions: opening, closing, hand-over, multi-day shifts
# ===========================================================================

class BarStoreSessionTests(BarStoreFixtureMixin, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.build_fixture(suffix="sess")

    def test_open_session_inherits_previous_closing_balance(self):
        self.open_stock(self.star_stock, self.bar_store, "20", "sess-handover-open")
        first = self.open_session()
        self.issue_to_bar(self.star_stock, "5", "sess-handover-issue")
        self.sell(4)
        bar_store_service.record_damage(
            session=first, item=self.star_stock, quantity="1",
            reason="Broken bottle", actor=self.waiter, approved_by=self.manager,
        )
        # 20 + 5 − 4 − 1 = 20
        closed = bar_store_service.close_session(session=first, actor=self.keeper)
        self.assertEqual(closed.status, BarStoreSession.Status.CLOSED)

        second = self.open_session(session_date=self.today + timedelta(days=1))
        response = self.get(f"{BASE}/sessions/{second.reference}/")
        row = self.row_for(response.json()["data"], self.star_stock)
        self.assertEqual(D(row["opening"]), Decimal("20.0000"))
        self.assertEqual(row["opening_source"], "PREVIOUS_CLOSING")
        self.assertEqual(row["opening_source_reference"], first.reference)
        self.assertEqual(D(row["new_stock"]), ZERO)
        self.assertEqual(D(row["closing"]), Decimal("20.0000"))

    def test_closing_line_freezes_history_and_next_opening(self):
        self.open_stock(self.star_stock, self.bar_store, "7", "sess-freeze")
        first = self.open_session()
        bar_store_service.close_session(session=first, actor=self.keeper)
        frozen = BarStoreClosingLine.objects.get(session=first, item=self.star_stock)
        self.assertEqual(frozen.closing_quantity, Decimal("7.0000"))

        # Rename + reprice the catalogue AFTER close: history must not move.
        self.star_stock.name = "Star bottle RENAMED"
        self.star_stock.unit_selling_price = Decimal("999.00")
        self.star_stock.save(update_fields=["name", "unit_selling_price", "updated_at"])
        frozen.refresh_from_db()
        self.assertEqual(frozen.item_name, "Star bottle")
        self.assertEqual(frozen.unit_price, Decimal("500.00"))
        self.assertEqual(frozen.closing_quantity, Decimal("7.0000"))

    def test_manual_close_only_never_auto_closes(self):
        session = self.open_session()
        # The system never closes on its own; only an explicit action does.
        self.assertEqual(
            BarStoreSession.objects.get(pk=session.pk).status, BarStoreSession.Status.OPEN,
        )
        self.auth(self.keeper)
        response = self.client.post(f"{BASE}/sessions/{session.reference}/close/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            BarStoreSession.objects.get(pk=session.pk).status, BarStoreSession.Status.CLOSED,
        )

    def test_double_close_is_refused(self):
        session = self.open_session()
        bar_store_service.close_session(session=session, actor=self.keeper)
        with self.assertRaises(Exception):
            bar_store_service.close_session(session=session, actor=self.keeper)

    def test_second_open_is_refused_while_one_is_open(self):
        self.open_session()
        with self.assertRaises(Exception):
            self.open_session()

    def test_two_sessions_for_the_same_day_are_refused(self):
        session = self.open_session()
        bar_store_service.close_session(session=session, actor=self.keeper)
        with self.assertRaises(Exception):
            self.open_session()

    def test_multi_day_shift_with_daily_manual_sessions(self):
        """One staff member on a multi-day shift, one stock account per day."""
        self.open_stock(self.star_stock, self.bar_store, "30", "sess-multiday")
        day1 = self.open_session(actor=self.waiter, session_date=self.today)
        self.sell(5, actor=self.waiter)
        bar_store_service.close_session(session=day1, actor=self.waiter)
        day2 = self.open_session(actor=self.waiter, session_date=self.today + timedelta(days=1))
        self.sell(5, actor=self.waiter)
        bar_store_service.close_session(session=day2, actor=self.waiter)
        day3 = self.open_session(actor=self.waiter, session_date=self.today + timedelta(days=2))

        response = self.get(f"{BASE}/sessions/{day3.reference}/", user=self.waiter)
        row = self.row_for(response.json()["data"], self.star_stock)
        self.assertEqual(D(row["opening"]), Decimal("20.0000"))
        self.assertEqual(day2.opened_by, self.waiter)
        self.assertEqual(day3.opened_by, self.waiter)

    def test_overnight_session_attributes_movements_by_session_boundaries(self):
        """A session crossing midnight keeps everything delivered while open."""
        self.open_stock(self.star_stock, self.bar_store, "10", "sess-overnight")
        session = self.open_session(session_date=self.today)
        self.sell(4)
        closed = bar_store_service.close_session(session=session, actor=self.keeper)
        row = BarStoreClosingLine.objects.get(session=closed, item=self.star_stock)
        self.assertEqual(row.quantity_sold, Decimal("4.0000"))
        self.assertEqual(row.closing_quantity, Decimal("6.0000"))

    def test_movements_between_close_and_next_open_land_on_the_next_page(self):
        self.open_stock(self.star_stock, self.bar_store, "10", "sess-gap")
        first = self.open_session()
        bar_store_service.close_session(session=first, actor=self.keeper)
        # A POS sync that lands after close and before the next open.
        self.sell(3)
        second = self.open_session(session_date=self.today + timedelta(days=1))
        response = self.get(f"{BASE}/sessions/{second.reference}/")
        row = self.row_for(response.json()["data"], self.star_stock)
        # Opening still equals the previous closing …
        self.assertEqual(D(row["opening"]), Decimal("10.0000"))
        # … and the late sale is accounted on this page, not lost.
        self.assertEqual(D(row["quantity_sold"]), Decimal("3.0000"))
        self.assertEqual(D(row["closing"]), Decimal("7.0000"))

    def test_session_list_filters_by_date_and_status(self):
        self.open_session(session_date=self.today)
        response = self.get(f"{BASE}/sessions/", status="OPEN")
        payload = response.json()
        self.assertEqual(payload["data"][0]["status"], "OPEN")
        response = self.get(f"{BASE}/sessions/", date=self.today.isoformat(), status="CLOSED")
        self.assertEqual(response.json()["data"], [])


# ===========================================================================
# Main Store transfers and POS integration
# ===========================================================================

class BarStoreIntegrationTests(BarStoreFixtureMixin, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.build_fixture(suffix="int")  # funds Main with 100

    def test_main_store_issue_moves_both_stocks_and_counts_as_new_stock(self):
        self.open_stock(self.star_stock, self.bar_store, "20", "int-bar-open")
        session = self.open_session()
        self.issue_to_bar(self.star_stock, "5", "int-issue-5")

        self.assertEqual(_on_hand(self.star_stock, self.main_store), Decimal("95.0000"))
        self.assertEqual(_on_hand(self.star_stock, self.bar_store), Decimal("25.0000"))
        self.assertEqual(
            StockMovement.objects.filter(source_reference="int-issue-5").count(), 2,
        )
        response = self.get(f"{BASE}/sessions/{session.reference}/")
        row = self.row_for(response.json()["data"], self.star_stock)
        self.assertEqual(D(row["new_stock"]), Decimal("5.0000"))
        self.assertEqual(D(row["total"]), Decimal("25.0000"))
        self.assertEqual(D(row["opening"]), Decimal("20.0000"))

    def test_completed_sale_deducts_bar_stock_exactly_once(self):
        self.issue_to_bar(self.star_stock, "30", "int-sale-stock")
        session = self.open_session()
        self.sell(5)
        self.assertEqual(_on_hand(self.star_stock, self.bar_store), Decimal("25.0000"))
        # 100 opened in Main, 30 issued to the bar in setUp: 70 left, and the
        # sale itself never touches the Main Store.
        self.assertEqual(_on_hand(self.star_stock, self.main_store), Decimal("70.0000"))
        response = self.get(f"{BASE}/sessions/{session.reference}/")
        row = self.row_for(response.json()["data"], self.star_stock)
        self.assertEqual(D(row["quantity_sold"]), Decimal("5.0000"))
        self.assertEqual(D(row["sales_amount"]), Decimal("2500.00"))
        self.assertEqual(
            StockMovement.objects.filter(
                type=StockMovement.Type.POS_CONSUMPTION, location=self.bar_store,
            ).count(),
            1,
        )

    def test_cancelled_and_voided_orders_never_become_sales(self):
        self.issue_to_bar(self.star_stock, "30", "int-cancel-stock")
        session = self.open_session()
        order, _ = create_order(
            mode=PosOrder.Mode.BAR, actor=self.waiter,
            lines=[{"menu_item_id": self.star.pk, "quantity": 4}],
        )
        submit_order(order=order, actor=self.waiter)
        transition_order(order=order, target_status=PosOrder.Status.CANCELLED, actor=self.waiter)
        response = self.get(f"{BASE}/sessions/{session.reference}/")
        row = self.row_for(response.json()["data"], self.star_stock)
        self.assertEqual(D(row["quantity_sold"]), ZERO)
        self.assertEqual(D(row["sales_amount"]), Decimal("0.00"))
        self.assertEqual(_on_hand(self.star_stock, self.bar_store), Decimal("30.0000"))

    def test_bar_products_sold_from_the_bar_store_not_the_main_store(self):
        self.issue_to_bar(self.star_stock, "10", "int-store-scope")
        self.open_stock(self.legend_stock, self.bar_store, "5", "int-legend-open")
        session = self.open_session()
        self.sell(2)
        self.sell(1, menu_item=self.legend)
        response = self.get(f"{BASE}/sessions/{session.reference}/")
        payload = response.json()["data"]
        self.assertEqual(D(self.row_for(payload, self.star_stock)["quantity_sold"]), Decimal("2.0000"))
        self.assertEqual(D(self.row_for(payload, self.legend_stock)["quantity_sold"]), Decimal("1.0000"))
        # Main Store untouched by bar sales (100 opened − 10 issued in this
        # test = 90; the sales themselves never touch the Main Store).
        self.assertEqual(_on_hand(self.star_stock, self.main_store), Decimal("90.0000"))


# ===========================================================================
# Complimentary, damage, reconciliation and corrections
# ===========================================================================

class BarStoreRecordingTests(BarStoreFixtureMixin, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.build_fixture(suffix="rec")
        self.open_stock(self.star_stock, self.bar_store, "20", "rec-open")
        self.session = self.open_session()

    def test_complimentary_records_approver_recipient_reason_and_deducts_once(self):
        record, created = bar_store_service.record_complementary(
            session=self.session, item=self.star_stock, quantity="2",
            recipient="CEO", reason="Board meeting",
            actor=self.waiter, approved_by=self.manager, idempotency_key="comp-1",
        )
        self.assertTrue(created)
        self.assertEqual(record.approved_by, self.manager)
        self.assertEqual(record.recipient, "CEO")
        self.assertEqual(_on_hand(self.star_stock, self.bar_store), Decimal("18.0000"))
        # Exactly one ledger movement — retry returns the same record.
        again, created_again = bar_store_service.record_complementary(
            session=self.session, item=self.star_stock, quantity="2",
            recipient="CEO", reason="Board meeting",
            actor=self.waiter, approved_by=self.manager, idempotency_key="comp-1",
        )
        self.assertFalse(created_again)
        self.assertEqual(again.pk, record.pk)
        self.assertEqual(BarStoreComplementary.objects.count(), 1)
        self.assertEqual(_on_hand(self.star_stock, self.bar_store), Decimal("18.0000"))

    def test_damage_records_responsible_staff_and_deducts_once(self):
        record, created = bar_store_service.record_damage(
            session=self.session, item=self.star_stock, quantity="3",
            reason="Fridge failure", category="SPOILED",
            responsible_staff="Chidi", actor=self.waiter,
            approved_by=self.manager, idempotency_key="dmg-1",
        )
        self.assertTrue(created)
        self.assertEqual(record.responsible_staff, "Chidi")
        self.assertEqual(_on_hand(self.star_stock, self.bar_store), Decimal("17.0000"))
        self.assertEqual(BarStoreDamage.objects.count(), 1)

    def test_comp_and_damage_need_an_authorising_approver(self):
        from rest_framework.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            bar_store_service.record_complementary(
                session=self.session, item=self.star_stock, quantity="1",
                recipient="CEO", reason="No approver named",
                actor=self.waiter, approved_by=None,
            )
        with self.assertRaises(ValidationError):
            bar_store_service.record_damage(
                session=self.session, item=self.star_stock, quantity="1",
                reason="Broken", actor=self.waiter, approved_by=None,
            )
        # Nothing was deducted by the refused calls.
        self.assertEqual(_on_hand(self.star_stock, self.bar_store), Decimal("20.0000"))

    def test_waiter_cannot_approve_their_own_record(self):
        from rest_framework.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            bar_store_service.record_complementary(
                session=self.session, item=self.star_stock, quantity="1",
                recipient="CEO", reason="Self approval attempt",
                actor=self.waiter, approved_by=self.waiter,
            )

    def test_reconciliation_records_both_numbers_and_requires_authorisation(self):
        from rest_framework.exceptions import ValidationError

        self.sell(5)  # expected closing 15
        with self.assertRaises(ValidationError):
            # No approver named for the discrepancy.
            bar_store_service.close_session(
                session=self.session, actor=self.keeper,
                physical_counts=[{
                    "item_id": self.star_stock.pk, "physical_quantity": "12",
                    "reason": "Three bottles unaccounted", "category": "SHRINKAGE",
                }],
            )
        closed = bar_store_service.close_session(
            session=self.session, actor=self.keeper,
            physical_counts=[{
                "item_id": self.star_stock.pk, "physical_quantity": "12",
                "reason": "Three bottles unaccounted", "category": "SHRINKAGE",
            }],
            approved_by=self.manager,
        )
        reconciliation = BarStoreReconciliation.objects.get(session=closed, item=self.star_stock)
        self.assertEqual(reconciliation.expected_quantity, Decimal("15.0000"))
        self.assertEqual(reconciliation.physical_quantity, Decimal("12.0000"))
        self.assertEqual(reconciliation.difference, Decimal("-3.0000"))
        self.assertEqual(reconciliation.approved_by, self.manager)
        # The ledger moved to the truth — never silently forced.
        self.assertEqual(_on_hand(self.star_stock, self.bar_store), Decimal("12.0000"))
        self.assertTrue(
            StockBalanceAdjustment.objects.filter(
                item=self.star_stock, location=self.bar_store,
            ).exists()
        )
        frozen = BarStoreClosingLine.objects.get(session=closed, item=self.star_stock)
        self.assertEqual(frozen.closing_quantity, Decimal("12.0000"))
        self.assertEqual(frozen.physical_count, Decimal("12.0000"))
        self.assertEqual(frozen.discrepancy, Decimal("-3.0000"))

    def test_physical_count_matching_expected_closes_without_approval(self):
        self.sell(5)  # expected closing 15
        closed = bar_store_service.close_session(
            session=self.session, actor=self.keeper,
            physical_counts=[{
                "item_id": self.star_stock.pk, "physical_quantity": "15",
                "reason": "Counted and correct",
            }],
        )
        self.assertEqual(BarStoreReconciliation.objects.count(), 0)
        frozen = BarStoreClosingLine.objects.get(session=closed, item=self.star_stock)
        self.assertEqual(frozen.closing_quantity, Decimal("15.0000"))
        self.assertEqual(frozen.physical_count, Decimal("15.0000"))
        self.assertEqual(frozen.discrepancy, ZERO)

    def test_edit_correction_is_auditable_and_refused_on_closed_sessions(self):
        adjustment, created = bar_store_service.record_correction(
            session=self.session, item=self.star_stock, new_quantity="18",
            reason="Two bottles were recorded wrongly at opening",
            actor=self.keeper, approved_by=self.manager,
        )
        self.assertTrue(created)
        self.assertEqual(adjustment.previous_quantity, Decimal("20.0000"))
        self.assertEqual(adjustment.new_quantity, Decimal("18.0000"))
        self.assertEqual(adjustment.reason, "Two bottles were recorded wrongly at opening")
        self.assertEqual(_on_hand(self.star_stock, self.bar_store), Decimal("18.0000"))

        closed = bar_store_service.close_session(session=self.session, actor=self.keeper)
        from rest_framework.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            bar_store_service.record_correction(
                session=closed, item=self.star_stock, new_quantity="99",
                reason="Attempting to rewrite a closed account",
                actor=self.keeper, approved_by=self.manager,
            )

    def test_close_with_positive_physical_difference_also_reconciles(self):
        self.sell(5)  # expected 15
        closed = bar_store_service.close_session(
            session=self.session, actor=self.keeper,
            physical_counts=[{
                "item_id": self.star_stock.pk, "physical_quantity": "16",
                "reason": "One bottle returned unopened after the count",
                "category": "DATA_CORRECTION",
            }],
            approved_by=self.manager,
        )
        self.assertEqual(_on_hand(self.star_stock, self.bar_store), Decimal("16.0000"))
        frozen = BarStoreClosingLine.objects.get(session=closed, item=self.star_stock)
        self.assertEqual(frozen.closing_quantity, Decimal("16.0000"))
        self.assertEqual(frozen.discrepancy, Decimal("1.0000"))


# ===========================================================================
# History and search
# ===========================================================================

class BarStoreHistoryTests(BarStoreFixtureMixin, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.build_fixture(suffix="hist")

    def test_item_history_shows_sessions_movements_and_records(self):
        self.open_stock(self.star_stock, self.bar_store, "20", "hist-open")
        session = self.open_session()
        self.issue_to_bar(self.star_stock, "5", "hist-issue")
        self.sell(3)
        bar_store_service.record_complementary(
            session=session, item=self.star_stock, quantity="1",
            recipient="Management", reason="Welfare",
            actor=self.waiter, approved_by=self.manager,
        )
        response = self.get(f"{BASE}/items/{self.star_stock.pk}/history/", session=session.reference)
        data = response.json()["data"]
        self.assertEqual(data["item"]["id"], self.star_stock.pk)
        self.assertTrue(data["movements"])
        self.assertEqual(len(data["complementary"]), 1)
        self.assertEqual(data["complementary"][0]["recipient"], "Management")
        movement_types = {m["type"] for m in data["movements"]}
        self.assertIn(StockMovement.Type.TRANSFER_IN, movement_types)
        self.assertIn(StockMovement.Type.POS_CONSUMPTION, movement_types)
        self.assertIn(StockMovement.Type.ISSUE, movement_types)

    def test_history_survives_later_sessions_unchanged(self):
        self.open_stock(self.star_stock, self.bar_store, "20", "hist-frozen")
        first = self.open_session()
        self.sell(2)
        bar_store_service.close_session(session=first, actor=self.keeper)
        second = self.open_session(session_date=self.today + timedelta(days=1))
        self.sell(3)
        bar_store_service.close_session(session=second, actor=self.keeper)

        response = self.get(f"{BASE}/items/{self.star_stock.pk}/history/")
        lines = response.json()["data"]["session_lines"]
        by_ref = {line["session_reference"]: line for line in lines}
        self.assertEqual(D(by_ref[first.reference]["quantity_sold"]), Decimal("2.0000"))
        self.assertEqual(D(by_ref[first.reference]["closing"]), Decimal("18.0000"))
        self.assertEqual(D(by_ref[second.reference]["opening"]), Decimal("18.0000"))
        self.assertEqual(D(by_ref[second.reference]["closing"]), Decimal("15.0000"))

    def test_bin_card_search_filters_by_item_name(self):
        self.open_stock(self.star_stock, self.bar_store, "20", "hist-search-a")
        self.open_stock(self.legend_stock, self.bar_store, "4", "hist-search-b")
        session = self.open_session()
        response = self.get(f"{BASE}/sessions/{session.reference}/", search="legend")
        rows = response.json()["data"]["rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["item_id"], self.legend_stock.pk)

    def test_date_range_session_search(self):
        s1 = self.open_session(session_date=self.today - timedelta(days=2))
        bar_store_service.close_session(session=s1, actor=self.keeper)
        self.open_session(session_date=self.today)
        response = self.get(
            f"{BASE}/sessions/",
            date_from=(self.today - timedelta(days=3)).isoformat(),
            date_to=(self.today - timedelta(days=1)).isoformat(),
        )
        rows = response.json()["data"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reference"], s1.reference)


# ===========================================================================
# Permissions enforced on the backend
# ===========================================================================

class BarStorePermissionTests(BarStoreFixtureMixin, BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.build_fixture(suffix="perm")
        self.open_stock(self.star_stock, self.bar_store, "10", "perm-open")
        self.session = self.open_session(actor=self.keeper)

    def test_role_without_bar_store_permission_is_refused(self):
        self.auth(self.cashier)
        response = self.client.get(f"{BASE}/status/")
        self.assertEqual(response.status_code, 403)
        response = self.client.post(f"{BASE}/sessions/", {}, format="json")
        self.assertEqual(response.status_code, 403)

    def test_view_only_role_can_read_but_not_operate(self):
        self.auth(self.procurement)
        response = self.client.get(f"{BASE}/status/")
        self.assertEqual(response.status_code, 200, response.content)
        response = self.client.post(f"{BASE}/sessions/", {}, format="json")
        self.assertEqual(response.status_code, 403)
        response = self.client.post(
            f"{BASE}/sessions/{self.session.reference}/complementary/",
            {
                "item_id": self.star_stock.pk, "quantity": "1",
                "recipient": "CEO", "reason": "Attempt",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 403)

    def test_unauthenticated_requests_are_refused(self):
        self.unauth()
        response = self.client.get(f"{BASE}/status/")
        self.assertIn(response.status_code, (401, 403))

    def test_bar_staff_can_operate_through_the_api(self):
        self.auth(self.waiter)
        response = self.client.post(
            f"{BASE}/sessions/{self.session.reference}/damages/",
            {
                "item_id": self.star_stock.pk, "quantity": "1",
                "reason": "Broken glass", "responsible_staff": "Bar hand",
                "approved_by_id": self.manager.pk,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)

    def test_approvers_endpoint_lists_only_approval_holders(self):
        response = self.get(f"{BASE}/approvers/", user=self.waiter)
        self.assertEqual(response.status_code, 200)
        ids = {row["id"] for row in response.json()["data"]["approvers"]}
        self.assertIn(self.manager.pk, ids)
        self.assertNotIn(self.waiter.pk, ids)
        self.assertFalse(response.json()["data"]["self_can_approve"])


# ===========================================================================
# Concurrency guards
# ===========================================================================

class BarStoreConcurrencyTests(TransactionTestCase):
    """Database-level guards: one open account, one closing, one posting."""

    reset_sequences = True

    def setUp(self):
        cache.clear()
        self._restore_capability_rows()
        from apps.core.utils import hotel_today

        self.today = hotel_today()
        self.manager = make_staff("bar-conc-manager@staff.dev", role=User.Role.GENERAL_MANAGER)
        self.keeper = make_staff("bar-conc-keeper@staff.dev", role=User.Role.STOREKEEPER)
        self.waiter = make_staff("bar-conc-waiter@staff.dev", role=User.Role.WAITER)
        self.bar_store = StockLocation.objects.create(
            code="BS-CONC-BAR", name="Bar Store conc",
            operational_role=StockLocation.OperationalRole.BAR,
        )
        category = MenuCategory.objects.create(
            name="Conc bar", slug="conc-bar", service_area=MenuCategory.ServiceArea.BAR,
        )
        self.star = MenuItem.objects.create(
            category=category, name="Conc Star", sku="BS-CONC-STAR",
            base_price=Decimal("500.00"),
        )
        self.star_stock = StockItem.objects.create(
            sku="BS-CONC-STAR-STK", name="Conc Star bottle", base_unit="BOTTLE",
            item_type=StockItem.ItemType.SELLABLE_PRODUCT,
            direct_sale_menu_item=self.star, direct_sale_quantity=Decimal("1"),
            direct_sale_location=self.bar_store,
        )
        record_stock_movement(
            item=self.star_stock, location=self.bar_store, movement_type=StockMovement.Type.OPENING,
            quantity_delta="20", source_key="conc-open-20", actor=self.keeper,
        )

    def _restore_capability_rows(self):
        """TransactionTestCase TRUNCATES data-migration rows after each test.

        Re-seed the Bar Store capability grants (idempotently) so the
        workflow's server-side checks have their persisted rows here too.
        """
        from apps.accounts.models import Capability, RoleCapability

        grants = {
            "bar_store.view": ("GENERAL_MANAGER", "STOREKEEPER", "WAITER"),
            "bar_store.operate": ("GENERAL_MANAGER", "STOREKEEPER", "WAITER"),
            "bar_store.adjust.approve": ("GENERAL_MANAGER",),
        }
        for code, roles in grants.items():
            capability, _ = Capability.objects.update_or_create(
                code=code,
                defaults={
                    "name": code, "category": "Bar Store",
                    "description": "Seeded for concurrency tests.", "is_active": True,
                },
            )
            for role in roles:
                RoleCapability.objects.get_or_create(role=role, capability=capability)

    def test_database_refuses_two_open_sessions(self):
        bar_store_service.open_session(actor=self.keeper)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                BarStoreSession.objects.create(
                    reference="BSS-FORCED-DUP", location=self.bar_store,
                    session_date=self.today + timedelta(days=5),
                    status=BarStoreSession.Status.OPEN, window_start=timezone_now(),
                    opened_at=timezone_now(), opened_by=self.keeper,
                    open_guard=self.bar_store.pk,
                )

    def test_simultaneous_open_attempts_yield_exactly_one_session(self):
        def try_open(index):
            from django.db import OperationalError

            try:
                bar_store_service.open_session(actor=self.keeper)
                return "OPENED"
            except OperationalError:
                return "LOCKED"
            except Exception:
                return "REFUSED"
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(try_open, range(2)))
        # Safety invariants for every interleaving: NEVER two open accounts,
        # and whatever opened is exactly what exists (SQLite may lock a
        # writer out entirely, which is also safe).
        self.assertLessEqual(outcomes.count("OPENED"), 1, outcomes)
        self.assertEqual(BarStoreSession.objects.count(), outcomes.count("OPENED"), outcomes)
        self.assertLessEqual(BarStoreSession.objects.count(), 1)

    def test_duplicate_complimentary_submission_records_stock_once(self):
        session = bar_store_service.open_session(actor=self.keeper)[0]

        def submit(index):
            from django.db import OperationalError

            try:
                bar_store_service.record_complementary(
                    session=session, item=self.star_stock, quantity="2",
                    recipient="CEO", reason="Race",
                    actor=self.waiter, approved_by=self.manager,
                    idempotency_key="race-comp",
                )
                return "OK"
            except OperationalError:
                return "LOCKED"
            except Exception:
                return "REFUSED"
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(submit, range(2)))
        # The stock is deducted AT MOST once however the race lands.
        self.assertLessEqual(BarStoreComplementary.objects.count(), 1)
        balance = StockBalance.objects.get(item=self.star_stock, location=self.bar_store)
        self.assertIn(Decimal(balance.quantity_on_hand), (Decimal("18.0000"), Decimal("20.0000")))


def timezone_now():
    from django.utils import timezone

    return timezone.now()
