"""Tests for Issue 5: Inventory low-stock/out-of-stock notifications and stock status filtering."""
from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.inventory.models import StockBalance, StockItem, StockLocation, StockMovement
from apps.inventory.services.inventory_service import (
    adjust_stock_balance,
    issue_stock,
    record_opening_stock,
    replenish_stock_item,
)
from apps.notifications.models import Notification
from .factories import make_staff


class InventoryStockAlertAndFilterTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admin = make_staff("inv-alert-admin@staff.dev", role=User.Role.ADMIN)
        self.gm = make_staff("inv-alert-gm@staff.dev", role=User.Role.GENERAL_MANAGER)
        self.storekeeper = make_staff("inv-alert-store@staff.dev", role=User.Role.STOREKEEPER)
        self.procurement = make_staff("inv-alert-proc@staff.dev", role=User.Role.PROCUREMENT_OFFICER)
        self.receptionist = make_staff("inv-alert-rec@staff.dev", role=User.Role.RECEPTIONIST)

        self.location = StockLocation.objects.create(
            code="MAIN-STORE",
            name="Main Store",
            operational_role=StockLocation.OperationalRole.MAIN,
            is_active=True,
        )
        self.water = StockItem.objects.create(
            sku="WATER-75CL",
            name="Table Water 75cl",
            category="Beverages",
            base_unit="BOTTLE",
            reorder_level=Decimal("10.0000"),
            standard_cost=Decimal("150.00"),
            is_active=True,
        )
        self.towel = StockItem.objects.create(
            sku="TOWEL-BATH",
            name="Bath Towel",
            category="Housekeeping",
            base_unit="PIECE",
            reorder_level=Decimal("5.0000"),
            standard_cost=Decimal("3500.00"),
            is_active=True,
        )
        self.soap = StockItem.objects.create(
            sku="SOAP-BAR",
            name="Guest Soap Bar",
            category="Amenities",
            base_unit="PIECE",
            reorder_level=Decimal("20.0000"),
            standard_cost=Decimal("200.00"),
            is_active=True,
        )

    def auth(self, user):
        self.client.force_authenticate(user=user)

    def test_low_stock_and_out_of_stock_transitions_are_deduplicated_and_reset_on_replenishment(self):
        # 1. Opening stock at 25 bottles (above reorder_level=10 -> HEALTHY): no alert
        record_opening_stock(
            item=self.water,
            location=self.location,
            quantity=Decimal("25"),
            actor=self.storekeeper,
            source_key="open-water-25",
        )
        self.assertEqual(Notification.objects.count(), 0)

        # 2. Issue 15 bottles -> 10 bottles remaining (at reorder_level=10 -> LOW_STOCK):
        # emits INVENTORY_LOW_STOCK to admin, gm, storekeeper, procurement (not receptionist)
        issue_stock(
            item=self.water,
            location=self.location,
            quantity=Decimal("15"),
            actor=self.storekeeper,
            department="RESTAURANT",
            recipient="Bar Lead",
            source_key="issue-water-15",
        )
        low_alerts = Notification.objects.filter(type=Notification.Type.INVENTORY_LOW_STOCK)
        self.assertEqual(low_alerts.count(), 4)
        recipient_ids = set(low_alerts.values_list("recipient_id", flat=True))
        self.assertEqual(
            recipient_ids,
            {self.admin.id, self.gm.id, self.storekeeper.id, self.procurement.id},
        )
        sample = low_alerts.filter(recipient=self.storekeeper).first()
        self.assertIn("WATER-75CL", sample.title)
        self.assertIn("Main Store", sample.title)
        self.assertIn("stock_status=LOW_STOCK", sample.link)

        # 3. Issue another 4 bottles -> 6 bottles remaining (still LOW_STOCK):
        # must NOT emit a duplicate INVENTORY_LOW_STOCK alert
        issue_stock(
            item=self.water,
            location=self.location,
            quantity=Decimal("4"),
            actor=self.storekeeper,
            department="RESTAURANT",
            recipient="Bar Lead",
            source_key="issue-water-4",
        )
        self.assertEqual(
            Notification.objects.filter(type=Notification.Type.INVENTORY_LOW_STOCK).count(),
            4,
        )

        # 4. Issue remaining 6 bottles -> 0 bottles remaining (OUT_OF_STOCK):
        # transitions LOW_STOCK -> OUT_OF_STOCK and emits INVENTORY_OUT_OF_STOCK
        issue_stock(
            item=self.water,
            location=self.location,
            quantity=Decimal("6"),
            actor=self.storekeeper,
            department="RESTAURANT",
            recipient="Bar Lead",
            source_key="issue-water-6",
        )
        out_alerts = Notification.objects.filter(type=Notification.Type.INVENTORY_OUT_OF_STOCK)
        self.assertEqual(out_alerts.count(), 4)
        out_sample = out_alerts.filter(recipient=self.storekeeper).first()
        self.assertIn("Out of stock", out_sample.title)
        self.assertIn("stock_status=OUT_OF_STOCK", out_sample.link)

        # 5. Replenish 30 bottles -> 30 bottles remaining (HEALTHY): resets alert state
        replenish_stock_item(
            item=self.water,
            location=self.location,
            quantity=Decimal("30"),
            actor=self.storekeeper,
            idempotency_key="replenish-water-30",
        )
        self.assertEqual(
            Notification.objects.filter(type=Notification.Type.INVENTORY_LOW_STOCK).count(),
            4,
        )

        # 6. Drop from 30 -> 8 bottles (HEALTHY -> LOW_STOCK again): emits a fresh batch of 4 alerts
        issue_stock(
            item=self.water,
            location=self.location,
            quantity=Decimal("22"),
            actor=self.storekeeper,
            department="RESTAURANT",
            recipient="Bar Lead",
            source_key="issue-water-22",
        )
        self.assertEqual(
            Notification.objects.filter(type=Notification.Type.INVENTORY_LOW_STOCK).count(),
            8,
        )

    def test_updating_item_reorder_level_evaluates_existing_balances(self):
        # Start with 12 bath towels when reorder_level=5 (HEALTHY)
        record_opening_stock(
            item=self.towel,
            location=self.location,
            quantity=Decimal("12"),
            actor=self.storekeeper,
            source_key="open-towel-12",
        )
        self.assertEqual(Notification.objects.count(), 0)

        # Raise low_stock_threshold (alias for reorder_level) to 15 via PATCH
        self.auth(self.storekeeper)
        res = self.client.patch(
            f"/api/admin/inventory/items/{self.towel.id}/",
            {"low_stock_threshold": "15"},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["data"]["reorder_level"], "15.0000")

        # Existing balance of 12 is now <= 15, so INVENTORY_LOW_STOCK is emitted
        self.assertEqual(
            Notification.objects.filter(
                recipient=self.storekeeper,
                type=Notification.Type.INVENTORY_LOW_STOCK,
            ).count(),
            1,
        )

    def test_stock_status_filtering_and_counts_on_balances_and_items_endpoints(self):
        # Water: 25 on hand, reorder 10 -> HEALTHY / ADEQUATE
        record_opening_stock(
            item=self.water,
            location=self.location,
            quantity=Decimal("25"),
            actor=self.storekeeper,
            source_key="filter-water-25",
        )
        # Towel: 4 on hand, reorder 5 -> LOW_STOCK
        record_opening_stock(
            item=self.towel,
            location=self.location,
            quantity=Decimal("4"),
            actor=self.storekeeper,
            source_key="filter-towel-4",
        )
        # Soap: 10 opened then 10 issued -> 0 on hand -> OUT_OF_STOCK
        record_opening_stock(
            item=self.soap,
            location=self.location,
            quantity=Decimal("10"),
            actor=self.storekeeper,
            source_key="filter-soap-open",
        )
        issue_stock(
            item=self.soap,
            location=self.location,
            quantity=Decimal("10"),
            actor=self.storekeeper,
            department="HOUSEKEEPING",
            recipient="Room Attendant",
            source_key="filter-soap-issue",
        )

        self.auth(self.storekeeper)

        # 1. All balances + status_counts
        all_res = self.client.get("/api/admin/inventory/balances/", {"include_categories": "true"})
        self.assertEqual(all_res.status_code, 200, all_res.content)
        payload = all_res.json()["data"]
        counts = payload["status_counts"]
        self.assertEqual(counts["all"], 3)
        self.assertEqual(counts["healthy"], 1)
        self.assertEqual(counts["low_stock"], 1)
        self.assertEqual(counts["out_of_stock"], 1)
        self.assertEqual(counts["needs_reorder"], 2)

        # 2. Filter by HEALTHY
        healthy_res = self.client.get("/api/admin/inventory/balances/", {"stock_status": "HEALTHY"})
        self.assertEqual(healthy_res.status_code, 200)
        healthy_skus = [r["item_sku"] for r in healthy_res.json()["data"]]
        self.assertEqual(healthy_skus, ["WATER-75CL"])

        # 3. Filter by LOW_STOCK
        low_res = self.client.get("/api/admin/inventory/balances/", {"stock_status": "LOW_STOCK"})
        self.assertEqual(low_res.status_code, 200)
        low_skus = [r["item_sku"] for r in low_res.json()["data"]]
        self.assertEqual(low_skus, ["TOWEL-BATH"])
        self.assertEqual(low_res.json()["data"][0]["stock_state"], "LOW_STOCK")

        # 4. Filter by OUT_OF_STOCK
        out_res = self.client.get("/api/admin/inventory/balances/", {"stock_status": "OUT_OF_STOCK"})
        self.assertEqual(out_res.status_code, 200)
        out_skus = [r["item_sku"] for r in out_res.json()["data"]]
        self.assertEqual(out_skus, ["SOAP-BAR"])
        self.assertEqual(out_res.json()["data"][0]["stock_state"], "OUT_OF_STOCK")

        # 5. Filter by NEEDS_REORDER (both LOW_STOCK and OUT_OF_STOCK)
        reorder_res = self.client.get("/api/admin/inventory/balances/", {"stock_status": "NEEDS_REORDER"})
        self.assertEqual(reorder_res.status_code, 200)
        reorder_skus = {r["item_sku"] for r in reorder_res.json()["data"]}
        self.assertEqual(reorder_skus, {"TOWEL-BATH", "SOAP-BAR"})

        # 6. Catalog items endpoint also supports ?stock_status=
        items_low = self.client.get("/api/admin/inventory/items/", {"stock_status": "LOW_STOCK"})
        self.assertEqual(items_low.status_code, 200)
        self.assertEqual([i["sku"] for i in items_low.json()["data"]], ["TOWEL-BATH"])

        items_out = self.client.get("/api/admin/inventory/items/", {"stock_status": "OUT_OF_STOCK"})
        self.assertEqual(items_out.status_code, 200)
        self.assertEqual([i["sku"] for i in items_out.json()["data"]], ["SOAP-BAR"])

    def test_notifications_api_type_filter_and_detail_related_inventory_link(self):
        record_opening_stock(
            item=self.towel,
            location=self.location,
            quantity=Decimal("3"),
            actor=self.storekeeper,
            source_key="notif-towel-3",
        )
        self.auth(self.storekeeper)
        list_res = self.client.get("/api/notifications/", {"type": "INVENTORY"})
        self.assertEqual(list_res.status_code, 200, list_res.content)
        notifs = list_res.json()["data"]["notifications"]
        self.assertEqual(len(notifs), 1)
        notif_id = notifs[0]["id"]
        self.assertEqual(notifs[0]["type"], Notification.Type.INVENTORY_LOW_STOCK)

        detail_res = self.client.get(f"/api/notifications/{notif_id}/")
        self.assertEqual(detail_res.status_code, 200, detail_res.content)
        detail = detail_res.json()["data"]
        self.assertTrue(detail["is_read"])
        self.assertEqual(detail["related"]["kind"], "inventory")
        self.assertEqual(detail["related"]["reference"], "TOWEL-BATH")
