"""Targeted regression tests for the 6 critical hotel-operations repairs."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import importlib

from django.contrib import admin as django_admin
from django.db import migrations
from django.test import override_settings

from apps.accounts.capabilities import active_combined_duties, capability_codes_for_user
from apps.accounts.departments import SENSITIVE_APPROVAL_CAPABILITIES
from apps.accounts.models import User, UserCapabilityOverride
from apps.hotel.models import HotelSettings
from apps.inventory.models import (
    BarStoreClosingLine,
    BarStoreComplementary,
    BarStoreDamage,
    BarStoreOpeningLine,
    BarStoreReconciliation,
    BarStoreSession,
    StockBalance,
    StockCategory,
    StockItem,
    StockLocation,
    StockMovement,
    StockUnit,
)
from apps.inventory.services import bar_store_service
from apps.inventory.services.category_ordering import INITIAL_BAR_STORE_CATEGORIES
from apps.inventory.services.stock_valuation_report import build_stock_valuation
from apps.pos.models import MenuCategory, MenuItem

from .base import BaseAPITestCase
from .factories import make_staff


def _loc(code="BAR-STORE", name="Bar Store", role="BAR"):
    loc, _ = StockLocation.objects.get_or_create(
        code=code, defaults={"name": name, "operational_role": role, "is_active": True},
    )
    if loc.operational_role != role:
        loc.operational_role = role
        loc.save(update_fields=["operational_role"])
    return loc


class CriticalRepairsBackendTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.admin = make_staff("repair.admin@staff.dev", role=User.Role.ADMIN)
        self.gm = make_staff("repair.gm@staff.dev", role=User.Role.GENERAL_MANAGER)
        self.storekeeper = make_staff("repair.store@staff.dev", role=User.Role.STOREKEEPER)
        self.accountant = make_staff("repair.acct@staff.dev", role=User.Role.ACCOUNTANT)
        self.waiter = make_staff("repair.waiter@staff.dev", role=User.Role.WAITER)
        self.bar_store = _loc()

    # ------------------------------------------------------------------
    # Item 1: Bar Store & Inventory configurable category ordering
    # ------------------------------------------------------------------
    def test_seeded_bar_store_categories_match_required_order(self):
        cats = list(
            StockCategory.objects.filter(service_area="BAR", is_active=True)
            .order_by("sort_order", "name")
            .values_list("name", flat=True)
        )
        self.assertEqual(cats, list(INITIAL_BAR_STORE_CATEGORIES))
        # Soft Drinks & Energy Drinks and Energy Drinks MUST remain separate.
        self.assertIn("Soft Drinks & Energy Drinks", cats)
        self.assertIn("Energy Drinks", cats)
        self.assertEqual(cats.index("Soft Drinks & Energy Drinks"), 3)
        self.assertEqual(cats.index("Energy Drinks"), 4)

    def test_bar_store_inventory_and_valuation_follow_configured_order(self):
        # Create items in reverse alphabetical / reverse configured order plus unconfigured/uncategorized.
        spirit = StockItem.objects.create(sku="BAR-SPIRIT", name="Alpha Gin", category="Spirits & Liquor", base_unit="BOTTLE")
        beer = StockItem.objects.create(sku="BAR-BEER", name="Zeta Lager", category="Beer & Stout", base_unit="BOTTLE")
        energy = StockItem.objects.create(sku="BAR-ENERGY", name="Bolt Energy", category="Energy Drinks", base_unit="CAN")
        soft = StockItem.objects.create(sku="BAR-SOFT", name="Fizz Cola", category="Soft Drinks & Energy Drinks", base_unit="BOTTLE")
        custom = StockItem.objects.create(sku="BAR-MISC", name="AA Mixer", category="Zodiac Mixers", base_unit="BOTTLE")
        blank = StockItem.objects.create(sku="BAR-BLANK", name="AA Uncat", category="", base_unit="BOTTLE")

        for item in (spirit, beer, energy, soft, custom, blank):
            bal, _ = StockBalance.objects.update_or_create(
                item=item, location=self.bar_store,
                defaults={"quantity_on_hand": Decimal("10.0000")},
            )
            StockMovement.objects.create(
                reference=f"STM-{item.sku}",
                source_key=f"init:{item.sku}",
                item=item,
                location=self.bar_store,
                balance=bal,
                type=StockMovement.Type.OPENING,
                quantity_delta=Decimal("10.0000"),
                actor=self.admin,
            )

        session, _ = bar_store_service.open_session(actor=self.storekeeper, session_date=date(2026, 12, 10))
        rows = bar_store_service.session_rows(session=session)
        self.assertEqual(
            [r["item_sku"] for r in rows],
            ["BAR-BEER", "BAR-SOFT", "BAR-ENERGY", "BAR-SPIRIT", "BAR-MISC", "BAR-BLANK"],
        )
        self.assertEqual(rows[0]["category"], "Beer & Stout")

        # StockBalanceListView ordering=category and facets follow StockCategory.sort_order.
        self.auth(self.storekeeper)
        resp = self.client.get(
            "/api/admin/inventory/balances/",
            {"include_categories": "true", "ordering": "category", "location_id": self.bar_store.pk},
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        payload = resp.json()["data"]
        self.assertEqual(
            [r["item_sku"] for r in payload["results"]],
            ["BAR-BEER", "BAR-SOFT", "BAR-ENERGY", "BAR-SPIRIT", "BAR-MISC", "BAR-BLANK"],
        )
        self.assertEqual(
            [c["label"] for c in payload["categories"]],
            ["Beer & Stout", "Soft Drinks & Energy Drinks", "Energy Drinks", "Spirits & Liquor", "Zodiac Mixers", "Uncategorized"],
        )

        # Valuation follows configured category order too.
        val_rows = build_stock_valuation(category="ALL")["rows"]
        bar_val_skus = [r["sku"] for r in val_rows if r["sku"].startswith("BAR-")]
        self.assertEqual(
            bar_val_skus,
            ["BAR-BEER", "BAR-SOFT", "BAR-ENERGY", "BAR-SPIRIT", "BAR-MISC", "BAR-BLANK"],
        )

        # Waiter has bar_store.view (read OK) but NOT inventory.manage (write 403).
        self.auth(self.waiter)
        self.assertEqual(self.client.get("/api/admin/inventory/categories/").status_code, 200)
        cat_ids = list(StockCategory.objects.order_by("sort_order", "pk").values_list("pk", flat=True))
        self.assertEqual(
            self.client.post("/api/admin/inventory/categories/reorder/", {"ordered_ids": cat_ids}, format="json").status_code,
            403,
        )

        # Reordering Spirits & Liquor to position 1 immediately updates Bar Store order.
        spirit_cat = StockCategory.objects.get(normalized_name="spirits & liquor")
        reordered = [spirit_cat.pk] + [cid for cid in cat_ids if cid != spirit_cat.pk]
        self.auth(self.storekeeper)
        reorder_resp = self.client.post(
            "/api/admin/inventory/categories/reorder/",
            {"ordered_ids": reordered},
            format="json",
        )
        self.assertEqual(reorder_resp.status_code, 200, reorder_resp.content)
        rows_after = bar_store_service.session_rows(session=session)
        self.assertEqual(rows_after[0]["item_sku"], "BAR-SPIRIT")

    # ------------------------------------------------------------------
    # Item 2: POS category ordering & reorder API
    # ------------------------------------------------------------------
    def test_pos_category_ordering_and_reorder(self):
        c_spirit = MenuCategory.objects.create(
            name="Spirits & Liquor", slug="pos-spirits", service_area=MenuCategory.ServiceArea.BAR, sort_order=99,
        )
        c_beer = MenuCategory.objects.create(
            name="Beer & Stout", slug="pos-beer", service_area=MenuCategory.ServiceArea.BAR, sort_order=50,
        )
        c_food = MenuCategory.objects.create(
            name="Soups", slug="pos-soups", service_area=MenuCategory.ServiceArea.RESTAURANT, sort_order=1,
        )
        MenuItem.objects.create(category=c_spirit, name="A Spirit", sku="PS-1", base_price=Decimal("1000.00"))
        MenuItem.objects.create(category=c_beer, name="Z Beer", sku="PB-1", base_price=Decimal("800.00"))

        # Run data migration logic directly to confirm matching BAR rows updated without creating empty categories.
        mig = importlib.import_module("apps.pos.migrations.0011_bar_category_sort_order")
        from django.apps import apps as django_apps
        count_before = MenuCategory.objects.count()
        mig.apply_bar_category_order(django_apps, None)
        self.assertEqual(MenuCategory.objects.count(), count_before)
        c_beer.refresh_from_db()
        c_spirit.refresh_from_db()
        self.assertEqual(c_beer.sort_order, 1)
        self.assertEqual(c_spirit.sort_order, 8)

        # Item ordering=category now honours category__sort_order!
        self.auth(self.admin)
        items_resp = self.client.get("/api/admin/pos/menu/items/", {"ordering": "category", "service_area": "BAR"})
        self.assertEqual(items_resp.status_code, 200, items_resp.content)
        self.assertEqual([r["sku"] for r in items_resp.json()["data"]], ["PB-1", "PS-1"])

        # Reorder endpoint flips them cleanly.
        re_resp = self.client.post(
            "/api/admin/pos/menu/categories/reorder/",
            {"ordered_ids": [c_spirit.pk, c_beer.pk]},
            format="json",
        )
        self.assertEqual(re_resp.status_code, 200, re_resp.content)
        items_after = self.client.get("/api/admin/pos/menu/items/", {"ordering": "category", "service_area": "BAR"})
        self.assertEqual([r["sku"] for r in items_after.json()["data"]], ["PS-1", "PB-1"])

        # Restaurant category reorder denied to waiter/bar-only manager; admin succeeds.
        self.auth(self.storekeeper)
        self.assertEqual(
            self.client.post("/api/admin/pos/menu/categories/reorder/", {"ordered_ids": [c_food.pk]}, format="json").status_code,
            403,
        )

    # ------------------------------------------------------------------
    # Item 4: Opening stock commencement date
    # ------------------------------------------------------------------
    def test_opening_stock_commencement_date_enforced(self):
        # Non-admin cannot change settings.
        self.auth(self.storekeeper)
        self.assertEqual(
            self.client.patch("/api/admin/settings/", {"opening_stock_commencement_date": "2026-12-10"}, format="json").status_code,
            403,
        )
        self.auth(self.admin)
        res = self.client.patch("/api/admin/settings/", {"opening_stock_commencement_date": "2026-12-10"}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(HotelSettings.get_settings().opening_stock_commencement_date, date(2026, 12, 10))

        # Status & inventory settings endpoints expose it.
        status_res = self.client.get("/api/admin/inventory/bar-store/status/")
        self.assertEqual(status_res.status_code, 200)
        self.assertEqual(status_res.json()["data"]["opening_stock_commencement_date"], "2026-12-10")
        inv_settings = self.client.get("/api/admin/inventory/settings/")
        self.assertEqual(inv_settings.status_code, 200)
        self.assertEqual(inv_settings.json()["data"]["opening_stock_commencement_date"], "2026-12-10")

        # Bar Store open before commencement date is rejected.
        bad_open = self.client.post("/api/admin/inventory/bar-store/sessions/", {"session_date": "2026-12-09"}, format="json")
        self.assertEqual(bad_open.status_code, 400)
        self.assertIn("commences", bad_open.content.decode().lower())

        # Bar Store open on commencement date succeeds.
        ok_open = self.client.post("/api/admin/inventory/bar-store/sessions/", {"session_date": "2026-12-10"}, format="json")
        self.assertEqual(ok_open.status_code, 201, ok_open.content)

        # Inventory opening stock rejects effective_date before commencement, accepts on/after and persists metadata.
        item = StockItem.objects.create(sku="COMM-1", name="Palm Wine", category="J One Palm Wine", base_unit="BOTTLE")
        bad_inv = self.client.post(
            "/api/admin/inventory/opening-stock/",
            {"item_id": item.pk, "location_id": self.bar_store.pk, "quantity": "12", "effective_date": "2026-12-09"},
            format="json",
        )
        self.assertEqual(bad_inv.status_code, 400)
        ok_inv = self.client.post(
            "/api/admin/inventory/opening-stock/",
            {"item_id": item.pk, "location_id": self.bar_store.pk, "quantity": "12", "effective_date": "2026-12-10"},
            format="json",
        )
        self.assertEqual(ok_inv.status_code, 201, ok_inv.content)
        mv = StockMovement.objects.get(item=item, type=StockMovement.Type.OPENING)
        self.assertEqual(mv.metadata.get("effective_date"), "2026-12-10")
        self.assertEqual(mv.metadata.get("opening_stock_commencement_date"), "2026-12-10")

    # ------------------------------------------------------------------
    # Item 5: Opening stock session lifecycle & admin registration
    # ------------------------------------------------------------------
    def test_bar_store_session_lifecycle_and_admin_registration(self):
        # Verify Django Admin registers StockCategory, StockUnit, and Bar Store models.
        for model in (
            StockCategory, StockUnit, BarStoreSession, BarStoreOpeningLine,
            BarStoreClosingLine, BarStoreComplementary, BarStoreDamage, BarStoreReconciliation,
        ):
            self.assertIn(model, django_admin.site._registry, f"{model.__name__} missing from Django admin")

        item = StockItem.objects.create(sku="LIFE-1", name="Star Lager", category="Beer & Stout", base_unit="BOTTLE")
        self.auth(self.storekeeper)
        s1_resp = self.client.post("/api/admin/inventory/bar-store/sessions/", {"session_date": "2026-12-11"}, format="json")
        self.assertEqual(s1_resp.status_code, 201, s1_resp.content)
        s1_ref = s1_resp.json()["data"]["reference"]

        # Opening stock recorded right after the first session opens lands in Opening Stocks.
        open_mv_resp = self.client.post(
            "/api/admin/inventory/opening-stock/",
            {"item_id": item.pk, "location_id": self.bar_store.pk, "quantity": "20"},
            format="json",
        )
        self.assertEqual(open_mv_resp.status_code, 201, open_mv_resp.content)
        s1_detail = self.client.get(f"/api/admin/inventory/bar-store/sessions/{s1_ref}/").json()["data"]
        row = next(r for r in s1_detail["rows"] if r["item_sku"] == "LIFE-1")
        self.assertEqual(Decimal(row["opening"]), Decimal("20.0000"))
        self.assertEqual(row["opening_source"], "OPENING_STOCK")
        self.assertEqual(Decimal(row["adjustments_net"]), Decimal("0.0000"))

        # Negative physical count rejected cleanly with 400.
        neg = self.client.post(
            f"/api/admin/inventory/bar-store/sessions/{s1_ref}/close/",
            {"physical_counts": [{"item_id": item.pk, "physical_quantity": "-1", "reason": "bad"}]},
            format="json",
        )
        self.assertEqual(neg.status_code, 400)

        # Missing StockBalance during reconciliation returns clean 400 instead of 500.
        from unittest.mock import patch

        self.auth(self.admin)
        with patch("apps.inventory.services.bar_store_service.StockBalance.objects.select_for_update") as mock_qs:
            mock_qs.return_value.filter.return_value.first.return_value = None
            missing_bal = self.client.post(
                f"/api/admin/inventory/bar-store/sessions/{s1_ref}/close/",
                {"physical_counts": [{"item_id": item.pk, "physical_quantity": "18", "reason": "short"}]},
                format="json",
            )
        self.assertEqual(missing_bal.status_code, 400, missing_bal.content)

        # Close session 1 cleanly; reopening same day fails with actionable next-date guidance.
        close_resp = self.client.post(f"/api/admin/inventory/bar-store/sessions/{s1_ref}/close/", {}, format="json")
        self.assertEqual(close_resp.status_code, 200, close_resp.content)
        dup_resp = self.client.post("/api/admin/inventory/bar-store/sessions/", {"session_date": "2026-12-11"}, format="json")
        self.assertEqual(dup_resp.status_code, 400)
        self.assertIn("12 December 2026", dup_resp.content.decode())

        # Session 2 carries forward 20 bottles cleanly.
        self.auth(self.storekeeper)
        s2_resp = self.client.post("/api/admin/inventory/bar-store/sessions/", {"session_date": "2026-12-12"}, format="json")
        self.assertEqual(s2_resp.status_code, 201, s2_resp.content)
        s2_ref = s2_resp.json()["data"]["reference"]
        s2_detail = self.client.get(f"/api/admin/inventory/bar-store/sessions/{s2_ref}/").json()["data"]
        s2_row = next(r for r in s2_detail["rows"] if r["item_sku"] == "LIFE-1")
        self.assertEqual(Decimal(s2_row["opening"]), Decimal("20.0000"))
        self.assertEqual(s2_row["opening_source"], "PREVIOUS_CLOSING")

    # ------------------------------------------------------------------
    # Item 6: Combined Storekeeper + Accountant via audited duty presets
    # ------------------------------------------------------------------
    def test_combined_storekeeper_accountant_preset_and_reversal(self):
        # Single-role Storekeeper is blocked from Accounts dashboard & payments; Accountant is blocked from Inventory.
        self.auth(self.storekeeper)
        self.assertEqual(self.client.get("/api/admin/staff-operations/departments/ACCOUNTS/dashboard-summary/").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/payments/").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/inventory/balances/").status_code, 200)

        self.auth(self.accountant)
        self.assertEqual(self.client.get("/api/admin/inventory/balances/").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/staff-operations/departments/STORES_INVENTORY/dashboard-summary/").status_code, 403)

        # Non-admin (GM) cannot apply duty preset.
        self.auth(self.gm)
        gm_try = self.client.post(
            f"/api/admin/users/{self.storekeeper.pk}/permissions/",
            {"duty_preset": "ACCOUNTANT", "reason": "Unauthorized attempt"},
            format="json",
        )
        self.assertEqual(gm_try.status_code, 403)

        # Admin assigns Accountant combined duties to the Storekeeper account.
        self.auth(self.admin)
        preset_resp = self.client.post(
            f"/api/admin/users/{self.storekeeper.pk}/permissions/",
            {"duty_preset": "ACCOUNTANT", "reason": "Combined Storekeeper + Accountant coverage"},
            format="json",
        )
        self.assertEqual(preset_resp.status_code, 200, preset_resp.content)
        data = preset_resp.json()["data"]
        self.assertEqual(data["role"], User.Role.STOREKEEPER)
        self.assertTrue(any(d["key"] == "ACCOUNTANT" for d in data["active_combined_duties"]))

        # Verify sensitive approval capabilities and rooms_inspection.* were NOT silently bundled.
        held = set(data["effective_capabilities"])
        for sensitive in SENSITIVE_APPROVAL_CAPABILITIES:
            self.assertNotIn(sensitive, held)
        self.assertFalse(any(c.startswith("rooms_inspection.") for c in held))

        # Now the Storekeeper accesses BOTH Inventory/Bar Store AND Accounts/Payments cleanly.
        self.storekeeper.refresh_from_db()
        self.assertEqual(self.storekeeper.role, User.Role.STOREKEEPER)
        self.auth(self.storekeeper)
        self.assertEqual(self.client.get("/api/admin/inventory/balances/").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/inventory/bar-store/status/").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/payments/").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/staff-operations/departments/ACCOUNTS/dashboard-summary/").status_code, 200)

        # Reverse direction: Accountant + Storekeeper preset.
        self.auth(self.admin)
        rev_resp = self.client.post(
            f"/api/admin/users/{self.accountant.pk}/permissions/",
            {"duty_preset": "STOREKEEPER", "reason": "Combined Accountant + Storekeeper coverage"},
            format="json",
        )
        self.assertEqual(rev_resp.status_code, 200, rev_resp.content)
        self.accountant.refresh_from_db()
        self.assertEqual(self.accountant.role, User.Role.ACCOUNTANT)
        self.auth(self.accountant)
        self.assertEqual(self.client.get("/api/admin/inventory/balances/").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/inventory/bar-store/status/").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/staff-operations/departments/STORES_INVENTORY/dashboard-summary/").status_code, 200)

        # Reversing overrides restores strict single-role isolation.
        self.auth(self.admin)
        clear_resp = self.client.post(
            f"/api/admin/users/{self.storekeeper.pk}/permissions/",
            {"duty_preset": "CLEAR_OVERRIDES", "reason": "End of combined assignment"},
            format="json",
        )
        self.assertEqual(clear_resp.status_code, 200)
        self.assertEqual(UserCapabilityOverride.objects.filter(user=self.storekeeper).count(), 0)
        # Re-fetch fresh User instance as real JWT authentication does per request.
        fresh_storekeeper = User.objects.get(pk=self.storekeeper.pk)
        self.auth(fresh_storekeeper)
        self.assertEqual(self.client.get("/api/admin/payments/").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/staff-operations/departments/ACCOUNTS/dashboard-summary/").status_code, 403)
