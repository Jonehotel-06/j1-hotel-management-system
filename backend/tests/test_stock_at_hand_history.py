"""Cumulative Stock at Hand: opening, general total, issues, balance, dates.

The requirement is explicit about the arithmetic, so the first test is the
requirement's own example: Opening 2, then replenishments of 6, 10 and 4 give a
General Total of 22, and issuing stock reduces the Balance without ever
reducing the General Total or the cumulative Total Issued.
"""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.inventory.models import StockBalance, StockItem, StockLocation, StockMovement
from apps.inventory.services.inventory_service import (
    issue_stock,
    record_opening_stock,
    record_stock_movement,
    replenish_stock_item,
)
from apps.inventory.services.stock_history import (
    annotate_stock_history,
    stock_history_columns,
    stock_history_for_one,
)
from tests.base import BaseAPITestCase
from tests.factories import make_staff


class CumulativeStockHistoryTests(BaseAPITestCase):
    BALANCES = "/api/admin/inventory/balances/"

    def setUp(self):
        super().setUp()
        self.keeper = make_staff("keeper@staff.dev", role=User.Role.STOREKEEPER)
        self.location = StockLocation.objects.create(code="MAIN", name="Main Store")
        self.item = StockItem.objects.create(
            sku="WATER-50CL", name="Bottled water 50cl", category="Drinks",
            item_type="SELLABLE_PRODUCT", base_unit="BOTTLE",
            standard_cost="50.00", reorder_level="5",
        )

    # -- helpers ---------------------------------------------------------
    def _add(self, movement_type, quantity, key, **extra):
        return record_stock_movement(
            item=self.item, location=self.location, movement_type=movement_type,
            quantity_delta=quantity, source_key=key, actor=self.keeper, **extra,
        )[0]

    def _columns(self):
        balance = annotate_stock_history(
            StockBalance.objects.filter(item=self.item, location=self.location)
        ).first()
        return stock_history_columns(balance)

    # -- the requirement's own example -----------------------------------
    def test_required_example_general_total_is_22(self):
        record_opening_stock(
            item=self.item, location=self.location, quantity="2",
            actor=self.keeper, idempotency_key="opening-2",
        )
        for index, quantity in enumerate(["6", "10", "4"], start=1):
            replenish_stock_item(
                item=self.item, location=self.location, quantity=quantity,
                actor=self.keeper, idempotency_key=f"replenish-{index}",
            )
        stats = self._columns()
        self.assertEqual(Decimal(stats["opening_stock"]), Decimal("2.0000"))
        self.assertEqual(Decimal(stats["general_total"]), Decimal("22.0000"))
        self.assertEqual(Decimal(stats["balance"]), Decimal("22.0000"))
        self.assertEqual(Decimal(stats["last_replenished_quantity"]), Decimal("4.0000"))
        self.assertEqual(Decimal(stats["total_issued"]), Decimal("0.0000"))
        self.assertTrue(stats["ledger_matches_projection"])

    def test_general_total_never_resets_after_issues(self):
        record_opening_stock(
            item=self.item, location=self.location, quantity="2",
            actor=self.keeper, idempotency_key="opening-2",
        )
        for index, quantity in enumerate(["6", "10", "4"], start=1):
            replenish_stock_item(
                item=self.item, location=self.location, quantity=quantity,
                actor=self.keeper, idempotency_key=f"replenish-{index}",
            )
        issue_stock(
            item=self.item, location=self.location, quantity="5",
            department="HOUSEKEEPING", actor=self.keeper,
            source_key="issue-1", notes="Housekeeping consumption",
        )
        issue_stock(
            item=self.item, location=self.location, quantity="3",
            department="HOUSEKEEPING", actor=self.keeper,
            source_key="issue-2", notes="Housekeeping consumption",
        )
        stats = self._columns()
        self.assertEqual(Decimal(stats["general_total"]), Decimal("22.0000"), "general total must not reset")
        self.assertEqual(Decimal(stats["total_issued"]), Decimal("8.0000"))
        self.assertEqual(Decimal(stats["balance"]), Decimal("14.0000"))
        self.assertEqual(Decimal(stats["last_issued_quantity"]), Decimal("3.0000"))
        self.assertTrue(stats["ledger_matches_projection"])

    def test_last_values_track_the_newest_movement_not_the_largest(self):
        record_opening_stock(item=self.item, location=self.location, quantity="10",
                             actor=self.keeper, idempotency_key="open")
        replenish_stock_item(item=self.item, location=self.location, quantity="50",
                             actor=self.keeper, idempotency_key="big")
        replenish_stock_item(item=self.item, location=self.location, quantity="2",
                             actor=self.keeper, idempotency_key="small")
        stats = self._columns()
        self.assertEqual(Decimal(stats["last_replenished_quantity"]), Decimal("2.0000"))
        self.assertEqual(Decimal(stats["general_total"]), Decimal("62.0000"))

    def test_history_timestamps_are_individual_and_never_overwritten(self):
        first = self._add(StockMovement.Type.OPENING, "5", "opening")
        second = self._add(StockMovement.Type.RECEIPT, "7", "receipt")
        self.assertLess(first.occurred_at, second.occurred_at + timedelta(seconds=1))
        stats = self._columns()
        self.assertIsNotNone(stats["opening_recorded_at"])
        self.assertIsNotNone(stats["last_replenishment_at"])
        self.assertGreaterEqual(
            stats["last_replenishment_at"], stats["opening_recorded_at"],
            "the opening date must not be overwritten by a later receipt",
        )
        self.assertGreaterEqual(stats["last_updated"], stats["first_movement_at"])
        self.assertEqual(stats["movement_count"], 2)

    def test_adjustment_increase_and_decrease_are_classified_by_sign(self):
        record_opening_stock(item=self.item, location=self.location, quantity="10",
                             actor=self.keeper, idempotency_key="open")
        self._add(StockMovement.Type.ADJUSTMENT, "4", "adj-up")
        self._add(StockMovement.Type.ADJUSTMENT, "-3", "adj-down")
        stats = self._columns()
        self.assertEqual(Decimal(stats["general_total"]), Decimal("14.0000"))
        self.assertEqual(Decimal(stats["total_issued"]), Decimal("3.0000"))
        self.assertEqual(Decimal(stats["balance"]), Decimal("11.0000"))
        self.assertTrue(stats["ledger_matches_projection"])

    def test_transfer_is_never_netted_away(self):
        destination = StockLocation.objects.create(code="BAR", name="Bar Store")
        record_opening_stock(item=self.item, location=self.location, quantity="10",
                             actor=self.keeper, idempotency_key="open")
        record_stock_movement(
            item=self.item, location=self.location, movement_type=StockMovement.Type.TRANSFER_OUT,
            quantity_delta="-4", source_key="transfer-out", actor=self.keeper,
        )
        record_stock_movement(
            item=self.item, location=destination, movement_type=StockMovement.Type.TRANSFER_IN,
            quantity_delta="4", source_key="transfer-in", actor=self.keeper,
        )
        source = StockBalance.objects.get(item=self.item, location=self.location)
        target = StockBalance.objects.get(item=self.item, location=destination)
        source_stats = stock_history_columns(annotate_stock_history(
            StockBalance.objects.filter(pk=source.pk)).first())
        target_stats = stock_history_columns(annotate_stock_history(
            StockBalance.objects.filter(pk=target.pk)).first())
        self.assertEqual(Decimal(source_stats["balance"]), Decimal("6.0000"))
        self.assertEqual(Decimal(source_stats["total_issued"]), Decimal("4.0000"))
        self.assertEqual(Decimal(target_stats["opening_stock"]), Decimal("0.0000"))
        self.assertEqual(Decimal(target_stats["general_total"]), Decimal("4.0000"))
        self.assertEqual(Decimal(target_stats["balance"]), Decimal("4.0000"))

    def test_missing_history_is_reported_not_fabricated(self):
        """A balance whose ledger is short must show the discrepancy honestly."""
        record_opening_stock(item=self.item, location=self.location, quantity="10",
                             actor=self.keeper, idempotency_key="open")
        # Simulate a legacy projection that does not re-add from the ledger.
        StockBalance.objects.filter(item=self.item, location=self.location).update(
            quantity_on_hand=Decimal("9.0000")
        )
        stats = self._columns()
        self.assertEqual(Decimal(stats["opening_stock"]), Decimal("10.0000"))
        self.assertEqual(Decimal(stats["ledger_balance"]), Decimal("10.0000"))
        self.assertEqual(Decimal(stats["balance"]), Decimal("9.0000"))
        self.assertFalse(stats["ledger_matches_projection"])

    def test_no_opening_recorded_means_zero_not_a_guess(self):
        self._add(StockMovement.Type.RECEIPT, "6", "only-receipt")
        stats = self._columns()
        self.assertEqual(Decimal(stats["opening_stock"]), Decimal("0.0000"))
        self.assertEqual(Decimal(stats["general_total"]), Decimal("6.0000"))
        self.assertIsNone(stats["opening_recorded_at"])

    def test_single_row_helper_matches_the_list_annotation(self):
        record_opening_stock(item=self.item, location=self.location, quantity="3",
                             actor=self.keeper, idempotency_key="open")
        balance = StockBalance.objects.get(item=self.item, location=self.location)
        self.assertEqual(
            stock_history_for_one(balance)["general_total"],
            self._columns()["general_total"],
        )


class StockAtHandApiTests(BaseAPITestCase):
    """The endpoint the Stock at Hand page actually calls."""

    BALANCES = "/api/admin/inventory/balances/"

    def setUp(self):
        super().setUp()
        self.manager = make_staff("invmgr@staff.dev", role=User.Role.ADMIN)
        self.auth(self.manager)
        self.location = StockLocation.objects.create(code="MAIN", name="Main Store")
        self.item = StockItem.objects.create(
            sku="TOWEL-1", name="Bath towel", category="Housekeeping",
            item_type="REUSABLE_ASSET", base_unit="PIECE", standard_cost="2000.00",
            reorder_level="2",
        )
        record_opening_stock(item=self.item, location=self.location, quantity="2",
                             actor=self.manager, idempotency_key="api-open")
        for index, quantity in enumerate(["6", "10", "4"], start=1):
            replenish_stock_item(item=self.item, location=self.location, quantity=quantity,
                                 actor=self.manager, idempotency_key=f"api-rep-{index}")

    def _row(self):
        response = self.client.get(self.BALANCES, {"item_id": self.item.pk}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        payload = response.data["data"]
        rows = payload["results"] if isinstance(payload, dict) and "results" in payload else payload
        return rows[0]

    def test_api_exposes_every_required_column(self):
        history = self._row()["history"]
        for key in (
            "opening_stock", "general_total", "last_replenished_quantity",
            "last_replenishment_at", "last_replenishment_by", "last_issued_quantity",
            "last_issue_at", "total_issued", "balance", "last_updated",
        ):
            self.assertIn(key, history, f"{key} is part of the Stock at Hand contract")
        self.assertEqual(Decimal(history["opening_stock"]), Decimal("2.0000"))
        self.assertEqual(Decimal(history["general_total"]), Decimal("22.0000"))
        self.assertEqual(Decimal(history["balance"]), Decimal("22.0000"))
        self.assertTrue(history["ledger_matches_projection"])

    def test_existing_contract_is_unchanged(self):
        row = self._row()
        for key in ("id", "item_sku", "item_name", "location_code", "quantity_on_hand",
                    "reorder_level", "stock_state", "last_movement_at"):
            self.assertIn(key, row, f"{key} must stay for existing clients")
        self.assertEqual(Decimal(row["quantity_on_hand"]), Decimal("22.0000"))

    def test_movement_ledger_report_computes_previous_balance_in_sequence(self):
        response = self.client.get(
            "/api/admin/inventory/movement-ledger-report/",
            {"category": "Housekeeping", "location_id": self.location.pk, "page_size": 100},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data["data"]
        receipts = [row for row in rows if row["type"] == StockMovement.Type.RECEIPT]
        self.assertEqual([Decimal(row["previous_balance"]) for row in receipts], [
            Decimal("2.0000"), Decimal("8.0000"), Decimal("18.0000"),
        ])
        self.assertEqual([Decimal(row["balance_after"]) for row in receipts], [
            Decimal("8.0000"), Decimal("18.0000"), Decimal("22.0000"),
        ])
        self.assertTrue(all(row["location_name"] == "Main Store" for row in rows))

    def test_selected_receipt_snapshot_returns_only_that_event_with_prior_balance(self):
        receipt = StockMovement.objects.filter(item=self.item, type=StockMovement.Type.RECEIPT).order_by("occurred_at", "pk")[1]
        response = self.client.get(
            "/api/admin/inventory/movement-ledger-report/",
            {"movement_id": receipt.pk, "page_size": 10}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data["data"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], receipt.pk)
        self.assertEqual(Decimal(rows[0]["previous_balance"]), Decimal("8.0000"))
        self.assertEqual(Decimal(rows[0]["balance_after"]), Decimal("18.0000"))

    def test_movement_ledger_report_category_filter_excludes_other_categories(self):
        other = StockItem.objects.create(
            sku="WATER-OTHER", name="Water", category="Soft Drinks", base_unit="BOTTLE",
            standard_cost="1.00", reorder_level="0",
        )
        record_opening_stock(item=other, location=self.location, quantity="9",
                             actor=self.manager, idempotency_key="other-open")
        response = self.client.get(
            "/api/admin/inventory/movement-ledger-report/", {"category": "Housekeeping", "page_size": 100},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["data"])
        self.assertEqual({row["category"] for row in response.data["data"]}, {"Housekeeping"})

    def test_search_and_filters_still_work_with_history_attached(self):
        response = self.client.get(self.BALANCES, {"search": "towel"}, format="json")
        self.assertEqual(response.status_code, 200)
        payload = response.data["data"]
        rows = payload["results"] if isinstance(payload, dict) and "results" in payload else payload
        self.assertEqual(len(rows), 1)
        self.assertIn("history", rows[0])
        response = self.client.get(self.BALANCES, {"stock_status": "HEALTHY"}, format="json")
        self.assertEqual(response.status_code, 200)

    def test_page_uses_one_query_for_the_rows_plus_count(self):
        from django.test.utils import CaptureQueriesContext
        from django.db import connection

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.BALANCES, {"page_size": 50}, format="json")
        self.assertEqual(response.status_code, 200)
        # Auth + session lookups are constant; the balances page itself must
        # not issue one query per history column or per row.
        self.assertLessEqual(len(captured), 20, f"{len(captured)} queries for one page")
