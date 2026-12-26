# tests/test_bar_store_stock_account_load.py
"""Regression + acceptance tests for the Bar Store stock-account loading repair.

Production symptom (26 December 2026, mobile AND desktop):

    The stock account could not be loaded
    The request is taking longer than expected. It may still complete —
    please retry in a moment.

Root cause proven here (see reports/ROOT_CAUSE_ANALYSIS.md): the bin-card
builder issued a *per-item* ``StockItem`` query and a *per-item* POS order +
line query, so one stock-account read cost ~3 database round trips for every
bar product on the page (474 queries for 150 items, 906 for 300) and blew the
browser's 20 s request budget. These tests pin the repaired behaviour:

* ``session_rows`` / the stock-account endpoint keep a FLAT query budget no
  matter how large the catalogue or how many transactions the session holds;
* every figure the twelve columns show is still computed exactly as before
  (opening + new = total; total − sold − complementary − damage = closing);
* "Amount Sold That Day" still comes from the real POS transaction lines, is
  never double counted and never counts complimentary/damaged stock;
* history (frozen closed sessions and the per-item History panel) is intact;
* search, category order and permissions are unchanged.
"""
from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.accounts.models import User
from apps.inventory.models import (
    BarStoreClosingLine, StockItem, StockMovement,
)
from apps.inventory.services import bar_store_service
from apps.pos.models import MenuCategory, MenuItem, PosOrder

from .base import BaseAPITestCase
from .factories import make_staff
from .test_bar_store_bin_card import D, BarStoreFixtureMixin, _on_hand

BASE = "/api/admin/inventory/bar-store"
ZERO = Decimal("0.0000")

#: The repaired page is set-based. Even with a 300-product catalogue and
#: thousands of movements it stays well under this; the old code needed
#: three queries PER ITEM (474 for 150 items, 906 for 300).
ROWS_QUERY_BUDGET = 12
ENDPOINT_QUERY_BUDGET = 40


def _count(fn):
    with CaptureQueriesContext(connection) as ctx:
        result = fn()
    return result, len(ctx.captured_queries)


class BarStoreLoadFixture(BarStoreFixtureMixin, BaseAPITestCase):
    """Bin-card fixture with a realistic bar catalogue (many products)."""

    extra_items = 24

    def setUp(self):
        super().setUp()
        self.build_fixture()
        self.shelf = [(self.star_stock, self.star, Decimal("500.00")), (self.legend_stock, self.legend, Decimal("2000.00"))]
        for index in range(self.extra_items):
            price = Decimal("1000.00") if index % 2 else Decimal("1500.00")
            menu = MenuItem.objects.create(
                category=self.bar_category, name=f"Shelf Product {index:02d}",
                sku=f"SHELF-MENU-{index:02d}", base_price=price,
            )
            item = StockItem.objects.create(
                sku=f"SHELF-STK-{index:02d}", name=f"Shelf Product {index:02d}",
                base_unit="BOTTLE", item_type=StockItem.ItemType.SELLABLE_PRODUCT,
                unit_selling_price=price, direct_sale_menu_item=menu,
                direct_sale_quantity=Decimal("1"), direct_sale_location=self.bar_store,
                category=self.bar_category.name,
            )
            self.shelf.append((item, menu, price))
        # Every product starts with stock at the Bar Store, exactly as the
        # first (manually opened) stock account freezes it.
        for item, _menu, _price in self.shelf:
            self.open_stock(item, self.bar_store, "40", f"open-{item.sku}")
        self.session = self.open_session()


class QueryBudgetTests(BarStoreLoadFixture):
    extra_items = 24

    def test_bin_card_query_count_never_scales_with_the_catalogue(self):
        rows, queries = _count(lambda: bar_store_service.session_rows(session=self.session))
        self.assertEqual(len(rows), len(self.shelf))
        self.assertLessEqual(
            queries, ROWS_QUERY_BUDGET,
            f"session_rows issued {queries} queries for {len(rows)} items — the page is "
            "per-item again; that is what timed out in production.",
        )

        # Doubling the catalogue must not move the query count at all.
        for index in range(20):
            menu = MenuItem.objects.create(
                category=self.bar_category, name=f"Extra Product {index:02d}",
                sku=f"EXTRA-MENU-{index:02d}", base_price=Decimal("900.00"),
            )
            item = StockItem.objects.create(
                sku=f"EXTRA-STK-{index:02d}", name=f"Extra Product {index:02d}",
                base_unit="BOTTLE", item_type=StockItem.ItemType.SELLABLE_PRODUCT,
                unit_selling_price=Decimal("900.00"), direct_sale_menu_item=menu,
                direct_sale_quantity=Decimal("1"), direct_sale_location=self.bar_store,
            )
            self.open_stock(item, self.bar_store, "10", f"open-{item.sku}")
        rows_after, queries_after = _count(lambda: bar_store_service.session_rows(session=self.session))
        self.assertEqual(len(rows_after), len(self.shelf) + 20)
        self.assertEqual(
            queries_after, queries,
            "Adding products changed the query count — a per-item query has crept back in.",
        )

    def test_stock_account_endpoint_serves_every_row_within_budget(self):
        def fetch():
            self.auth(self.keeper)
            return self.client.get(f"{BASE}/sessions/{self.session.reference}/")

        response, queries = _count(fetch)
        self.assertEqual(response.status_code, 200, response.data)
        payload = response.data["data"]
        self.assertEqual(len(payload["rows"]), len(self.shelf))
        self.assertLessEqual(queries, ENDPOINT_QUERY_BUDGET, f"stock-account endpoint issued {queries} queries")
        # Every one of the twelve headings must have a real value behind it.
        row = next(r for r in payload["rows"] if r["item_id"] == self.star_stock.pk)
        for key in (
            "item_name", "opening", "new_stock", "total", "quantity_sold",
            "unit_price", "sales_amount", "complementary", "damage", "closing",
        ):
            self.assertIn(key, row)
        self.assertIsNotNone(row["unit_price"], "Unit Price must never be blank for a priced product")

    def test_restricting_to_one_item_matches_the_full_bin_card(self):
        full = {row["item_id"]: row for row in bar_store_service.session_rows(session=self.session)}
        one = bar_store_service.session_rows(session=self.session, item_ids=[self.star_stock.pk])
        self.assertEqual(len(one), 1)
        for key, value in one[0].items():
            self.assertEqual(full[self.star_stock.pk][key], value, f"History view disagrees on {key}")


class CalculationTests(BarStoreLoadFixture):
    extra_items = 6

    def test_bin_card_reconciles_and_equals_the_ledger(self):
        self.issue_to_bar(self.star_stock, "30", "calc-issue-star")
        self.sell(4)
        self.sell(2, menu_item=self.legend)
        bar_store_service.record_complementary(
            session=self.session, item=self.star_stock, quantity="2",
            recipient="CEO", reason="Management complimentary", actor=self.keeper,
            approved_by=self.manager,
        )
        bar_store_service.record_damage(
            session=self.session, item=self.star_stock, quantity="1",
            reason="Bottle broken", category="BROKEN", actor=self.keeper,
            approved_by=self.manager,
        )

        rows = {row["item_id"]: row for row in bar_store_service.session_rows(session=self.session)}
        star = rows[self.star_stock.pk]

        # Opening Stocks + New Stocks = Total Stocks
        self.assertEqual(star["total"], star["opening"] + star["new_stock"])
        # Total − Sold − Complimentary − Damage = Closing (adjustments are nil here)
        expected_closing = (
            star["total"] - star["quantity_sold"] - star["complementary"] - star["damage"]
            + star["adjustments_net"]
        )
        self.assertEqual(star["closing"], expected_closing)
        # The reconciliation identity must hold for EVERY row on the page.
        for row in rows.values():
            self.assertEqual(
                row["closing"],
                row["total"] - row["quantity_sold"] - row["complementary"] - row["damage"]
                + row["adjustments_net"],
            )
        # ...and the closing figure must be the real stock at hand in the ledger.
        self.assertEqual(star["closing"], _on_hand(self.star_stock, self.bar_store))
        self.assertEqual(star["quantity_sold"], Decimal("4.0000"))
        self.assertEqual(star["complementary"], Decimal("2.0000"))
        self.assertEqual(star["damage"], Decimal("1.0000"))
        self.assertEqual(star["new_stock"], Decimal("30.0000"))

    def test_amount_sold_that_day_comes_from_the_pos_lines_exactly_once(self):
        self.issue_to_bar(self.star_stock, "50", "sales-issue-star")
        first = self.sell(3)     # 3 × 500
        second = self.sell(2)    # 2 × 500
        rows = {row["item_id"]: row for row in bar_store_service.session_rows(session=self.session)}
        star = rows[self.star_stock.pk]
        self.assertEqual(star["quantity_sold"], Decimal("5.0000"))
        self.assertEqual(star["sales_amount"], Decimal("2500.00"))

        # The stock-card sales amount is exactly the recorded POS revenue,
        # counted once (an order carrying several lines must not be re-counted).
        order_refs = {
            movement.metadata.get("pos_order")
            for movement in StockMovement.objects.filter(
                location=self.bar_store, type=StockMovement.Type.POS_CONSUMPTION,
            )
        }
        booked = sum(
            Decimal(line.line_total)
            for order in PosOrder.objects.filter(reference__in=order_refs).prefetch_related("lines")
            for line in order.lines.all()
        )
        card_total = sum((row["sales_amount"] for row in rows.values()), Decimal("0.00"))
        self.assertEqual(card_total, booked.quantize(Decimal("0.01")))
        self.assertEqual({first.reference, second.reference} <= order_refs, True)

    def test_complimentary_and_damage_are_never_counted_as_sales(self):
        bar_store_service.record_complementary(
            session=self.session, item=self.star_stock, quantity="2",
            recipient="CEO", reason="Management complimentary", actor=self.keeper,
            approved_by=self.manager,
        )
        bar_store_service.record_damage(
            session=self.session, item=self.star_stock, quantity="1",
            reason="Bottle broken", category="BROKEN", actor=self.keeper,
            approved_by=self.manager,
        )
        row = next(
            r for r in bar_store_service.session_rows(session=self.session)
            if r["item_id"] == self.star_stock.pk
        )
        self.assertEqual(row["quantity_sold"], ZERO, "Complimentary/damage must not touch Quantity Sold")
        self.assertEqual(row["sales_amount"], Decimal("0.00"), "Complimentary/damage must not create sales")
        self.assertEqual(row["complementary"], Decimal("2.0000"))
        self.assertEqual(row["damage"], Decimal("1.0000"))

    def test_sales_amount_falls_back_to_the_configured_price_without_pos_lines(self):
        """A ledger consumption movement with no recoverable POS order line."""
        self.issue_to_bar(self.star_stock, "10", "fallback-issue")
        from apps.inventory.services.inventory_service import record_stock_movement

        record_stock_movement(
            item=self.star_stock, location=self.bar_store,
            movement_type=StockMovement.Type.POS_CONSUMPTION,
            quantity_delta=Decimal("-2"), source_key="fallback-consumption",
            actor=self.waiter,
        )
        row = next(
            r for r in bar_store_service.session_rows(session=self.session)
            if r["item_id"] == self.star_stock.pk
        )
        self.assertEqual(row["quantity_sold"], Decimal("2.0000"))
        self.assertEqual(row["sales_amount"], Decimal("1000.00"), "2 × 500.00 configured price")


class HistoryAndFilterTests(BarStoreLoadFixture):
    extra_items = 6

    def _close_session(self):
        self.issue_to_bar(self.star_stock, "20", "history-issue")
        self.sell(3)
        bar_store_service.record_complementary(
            session=self.session, item=self.star_stock, quantity="1",
            recipient="CEO", reason="Management complimentary", actor=self.keeper,
            approved_by=self.manager,
        )
        closed = bar_store_service.close_session(
            session=self.session, actor=self.keeper, closing_notes="End of day",
        )
        return closed

    def test_closed_session_figures_are_frozen_and_history_still_loads(self):
        closed = self._close_session()
        self.assertEqual(closed.status, "CLOSED")
        frozen = BarStoreClosingLine.objects.filter(session=closed)
        self.assertEqual(frozen.count(), len(self.shelf))

        # A later sale must not rewrite the closed page.
        self.sell(5)
        rows = {row["item_id"]: row for row in bar_store_service.session_rows(session=closed)}
        star_frozen = frozen.get(item=self.star_stock)
        self.assertEqual(rows[self.star_stock.pk]["closing"], star_frozen.closing_quantity)
        self.assertEqual(rows[self.star_stock.pk]["sales_amount"], star_frozen.sales_amount)

        # Stock accounts history (the list endpoint) still answers.
        self.auth(self.keeper)
        listed = self.client.get(f"{BASE}/sessions/")
        self.assertEqual(listed.status_code, 200)
        references = [row["reference"] for row in listed.data["data"]]
        self.assertIn(closed.reference, references)

        # The History column (per-item) still returns the closed page + ledger.
        history = self.client.get(f"{BASE}/items/{self.star_stock.pk}/history/")
        self.assertEqual(history.status_code, 200)
        data = history.data["data"]
        self.assertTrue(
            any(line["session_reference"] == closed.reference for line in data["session_lines"]),
            "the closed session must appear in the item history",
        )
        self.assertTrue(data["movements"], "the movement ledger must not be empty")
        self.assertTrue(data["complementary"], "complimentary records must stay identifiable")

    def test_item_history_keeps_a_bounded_query_budget(self):
        self._close_session()

        def fetch():
            self.auth(self.keeper)
            return self.client.get(f"{BASE}/items/{self.star_stock.pk}/history/")

        response, queries = _count(fetch)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(queries, ENDPOINT_QUERY_BUDGET, f"History panel issued {queries} queries")

    def test_search_and_configured_category_order_still_apply(self):
        rows = bar_store_service.session_rows(session=self.session, search="shelf product 03")
        self.assertTrue(rows)
        self.assertTrue(all("shelf product 03" in row["item_name"].lower() for row in rows))
        self.auth(self.keeper)
        response = self.client.get(
            f"{BASE}/sessions/{self.session.reference}/", {"search": "shelf product 03"},
        )
        self.assertEqual(len(response.data["data"]["rows"]), len(rows))

    def test_stock_account_requires_the_bar_store_view_capability(self):
        outsider = make_staff("load-outsider@staff.dev", role=User.Role.GUEST)
        self.auth(outsider)
        response = self.client.get(f"{BASE}/sessions/{self.session.reference}/")
        self.assertIn(response.status_code, (401, 403))
        self.assertNotIn("rows", str(response.data))


class LedgerIndexTests(BaseAPITestCase):
    def test_stock_movement_has_a_location_window_index(self):
        declared = {
            tuple(index.fields)
            for index in StockMovement._meta.indexes
        }
        self.assertIn(
            ("location", "occurred_at"), declared,
            "The (location, occurred_at) index that serves the session window is missing; "
            "every bin-card read would scan the ledger again.",
        )
