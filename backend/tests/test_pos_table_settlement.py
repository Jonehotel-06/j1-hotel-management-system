"""Consolidated (one-call) table settlement coverage.

The POS outstanding panel shows an operator everything a table still owes and
lets them collect it in ONE action. These tests pin the contract:

* ``GET /orders/?include_lines=1`` answers 200 with the line items (it used to
  500 on an undefined serializer and the panel rendered nothing);
* ``POST /restaurant-tables/<id>/settle/`` distributes a single tender over the
  table's delivered, charged, unsettled orders — oldest first, each capped at
  its own outstanding balance — and records the same evidence as individual
  tender captures (one PAYMENT_COLLECTION ledger entry per order, cash session
  movement for cash, one TENDER_CAPTURED event each), all stamped with the one
  ``settlement_reference``;
* the whole distribution is atomic: a refused or failing settlement moves no
  money;
* fixed change semantics: cash may exceed the balance, only the balance is
  recorded and the difference is change; every other method is refused on
  over-collection;
* a retried ``idempotency_key`` returns the settlement already recorded and
  never moves money a second time;
* nothing is printed by the endpoint — printing is an explicit, separate
  operator action and the receipt is built from this response.
"""
from decimal import Decimal

from apps.accounts.models import User
from apps.finance.models import CashSession, FinancialTransaction
from apps.finance.services.cash_session_service import open_cash_session
from apps.pos.models import MenuCategory, MenuItem, PosOrder, PosOrderEvent, PosTender, RestaurantTable

from .base import BaseAPITestCase
from .factories import make_staff


class TableSettlementTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.manager = make_staff("settle.manager@staff.dev", role=User.Role.RESTAURANT_MANAGER)
        self.waiter = make_staff("settle.waiter@staff.dev", role=User.Role.WAITER)
        self.cashier = make_staff("settle.cashier@staff.dev", role=User.Role.CASHIER)
        self.category = MenuCategory.objects.create(
            name="Settle service mains", slug="settle-service-mains", service_area=MenuCategory.ServiceArea.RESTAURANT,
        )
        self.item = MenuItem.objects.create(
            category=self.category, name="Settle plate", sku="SETTLE-PLATE", base_price=Decimal("3500.00"),
        )
        table = self._register_table()
        self.table_id = table["id"]
        self.session = self._open_session(self.table_id)

    # --- helpers -----------------------------------------------------------
    def _register_table(self, *, code="TS-01", seats=4):
        self.auth(self.manager)
        response = self.client.post("/api/admin/pos/restaurant-tables/", {
            "code": code, "name": "Settlement table", "section": "Main dining", "seats": seats,
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()["data"]

    def _open_session(self, table_id, *, key="settle-session-01"):
        self.auth(self.waiter)
        response = self.client.post("/api/admin/pos/restaurant-table-sessions/", {
            "table_id": table_id, "covers": 4, "notes": "Settlement test", "idempotency_key": key,
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()["data"]

    def _create_delivered_order(self, *, key):
        self.auth(self.waiter)
        created = self.client.post("/api/admin/pos/orders/", {
            "mode": "RESTAURANT",
            "table_session_reference": self.session["reference"],
            "lines": [{"menu_item_id": self.item.pk, "quantity": 1}],
            "idempotency_key": key,
        }, format="json")
        self.assertEqual(created.status_code, 201, created.content)
        ref = created.json()["data"]["reference"]
        submitted = self.client.post(f"/api/admin/pos/orders/{ref}/submit/", {}, format="json")
        self.assertEqual(submitted.status_code, 200, submitted.content)
        delivered = self.client.post(f"/api/admin/pos/orders/{ref}/status/", {"status": "DELIVERED"}, format="json")
        self.assertEqual(delivered.status_code, 200, delivered.content)
        return ref

    def _settle(self, payload):
        self.auth(payload.pop("_actor", self.waiter))
        return self.client.post(f"/api/admin/pos/restaurant-tables/{self.table_id}/settle/", payload, format="json")

    def _tenders_for(self, *refs):
        return PosTender.objects.filter(order__reference__in=refs, status=PosTender.Status.CAPTURED).select_related("order")

    # --- WS3: the outstanding list must answer real data -------------------
    def test_outstanding_orders_list_returns_lines_not_a_server_error(self):
        ref = self._create_delivered_order(key="settle-list-order")
        self.auth(self.waiter)
        response = self.client.get("/api/admin/pos/orders/", {
            "table_id": str(self.table_id), "outstanding": "1", "include_lines": "1", "page_size": "10",
        })
        self.assertEqual(response.status_code, 200, response.content)
        rows = response.json()["data"]
        self.assertEqual([row["reference"] for row in rows], [ref])
        self.assertEqual(rows[0]["lines"][0]["item_name"], "Settle plate")
        self.assertEqual(rows[0]["lines"][0]["quantity"], 1)
        self.assertEqual(rows[0]["outstanding_balance"], "3500.00")

    # --- distribution across the table --------------------------------------
    def test_settle_distributes_oldest_first_and_caps_each_order(self):
        refs = [self._create_delivered_order(key=f"settle-oldest-{i}") for i in range(3)]
        response = self._settle({"method": "CARD", "amount": "5000.00", "idempotency_key": "settle-oldest-key"})
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()["data"]
        self.assertEqual(data["balance_before"], "10500.00")
        self.assertEqual(data["applied_total"], "5000.00")
        self.assertEqual(data["balance_after"], "5500.00")
        self.assertFalse(data["fully_settled"])
        by_ref = {row["reference"]: row for row in data["orders"]}
        self.assertEqual(by_ref[refs[0]]["amount_applied"], "3500.00")
        self.assertEqual(by_ref[refs[0]]["settlement_status"], "PAID")
        self.assertEqual(by_ref[refs[1]]["amount_applied"], "1500.00")
        self.assertEqual(by_ref[refs[1]]["settlement_status"], "PARTIALLY_PAID")
        self.assertEqual(by_ref[refs[2]]["amount_applied"], "0.00")
        self.assertEqual(by_ref[refs[2]]["settlement_status"], "UNPAID")
        # One settlement reference stamped on every tender and order event.
        tenders = list(self._tenders_for(*refs))
        self.assertEqual(len(tenders), 2)
        self.assertEqual({t.metadata["settlement_reference"] for t in tenders}, {data["settlement_reference"]})
        self.assertTrue(
            PosOrderEvent.objects.filter(
                order__reference__in=refs,
                type=PosOrderEvent.Type.TENDER_CAPTURED,
                details__settlement_reference=data["settlement_reference"],
            ).count() >= 2
        )

    def test_cash_over_tender_records_the_balance_and_returns_the_excess_as_change(self):
        refs = [self._create_delivered_order(key=f"settle-cash-{i}") for i in range(2)]
        session = open_cash_session(cashier=self.cashier, opening_float="1000.00")
        response = self._settle({
            "_actor": self.cashier,
            "method": "CASH", "amount": "8000.00",
            "cash_session_reference": session.reference,
            "idempotency_key": "settle-cash-key",
        })
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()["data"]
        self.assertEqual(data["applied_total"], "7000.00")
        self.assertEqual(data["change"], "1000.00")
        self.assertTrue(data["fully_settled"])
        self.assertEqual(data["balance_after"], "0.00")
        session.refresh_from_db()
        self.assertEqual(session.expected_cash, Decimal("8000.00"))  # 1000 float + 7000 collected
        self.assertEqual(PosTender.objects.filter(order__reference__in=refs, method=PosTender.Method.CASH).count(), 2)

    def test_non_cash_over_collection_is_refused_and_nothing_is_recorded(self):
        refs = [self._create_delivered_order(key=f"settle-refuse-{i}") for i in range(2)]
        response = self._settle({"method": "CARD", "amount": "7500.00", "idempotency_key": "settle-refuse-key"})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(PosTender.objects.filter(order__reference__in=refs).count(), 0)
        for ref in refs:
            order = PosOrder.objects.get(reference=ref)
            self.assertEqual(order.settlement_status, "UNPAID")

    def test_stale_expected_balance_refuses_the_whole_settlement(self):
        refs = [self._create_delivered_order(key=f"settle-stale-{i}") for i in range(2)]
        response = self._settle({
            "method": "CARD", "amount": "7000.00",
            "expected_outstanding": "9999.00",
            "idempotency_key": "settle-stale-key",
        })
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(PosTender.objects.filter(order__reference__in=refs).count(), 0)

    def test_retried_idempotency_key_returns_the_recorded_settlement_once(self):
        refs = [self._create_delivered_order(key=f"settle-replay-{i}") for i in range(2)]
        first = self._settle({"method": "CARD", "amount": "7000.00", "idempotency_key": "settle-replay-key"})
        self.assertEqual(first.status_code, 201, first.content)
        settlement_reference = first.json()["data"]["settlement_reference"]
        second = self._settle({"method": "CARD", "amount": "7000.00", "idempotency_key": "settle-replay-key"})
        self.assertEqual(second.status_code, 200, second.content)
        self.assertTrue(second.json()["data"]["replayed"])
        self.assertEqual(self._tenders_for(*refs).count(), 2, "a retried submit must never collect twice")
        self.assertEqual(
            FinancialTransaction.objects.filter(type="PAYMENT_COLLECTION", source_reference__in=refs).count(),
            2,
        )
        self.assertEqual(second.json()["data"]["settlement_reference"], settlement_reference)

    def test_not_yet_delivered_orders_are_skipped_with_a_reason(self):
        delivered_ref = self._create_delivered_order(key="settle-skip-delivered")
        self.auth(self.waiter)
        draft = self.client.post("/api/admin/pos/orders/", {
            "mode": "RESTAURANT",
            "table_session_reference": self.session["reference"],
            "lines": [{"menu_item_id": self.item.pk, "quantity": 1}],
            "idempotency_key": "settle-skip-draft",
        }, format="json")
        self.assertEqual(draft.status_code, 201, draft.content)
        draft_ref = draft.json()["data"]["reference"]
        response = self._settle({"method": "CARD", "amount": "3500.00", "idempotency_key": "settle-skip-key"})
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()["data"]
        self.assertEqual([row["reference"] for row in data["orders"]], [delivered_ref])
        skipped_refs = [row["reference"] for row in data["skipped"]]
        self.assertIn(draft_ref, skipped_refs)
        self.assertIn("not delivered", data["skipped"][0]["reason"].lower())

    def test_a_table_with_nothing_collectable_is_refused_not_zeroed(self):
        # No orders were delivered: the endpoint must refuse loudly instead of
        # "settling" an empty table and hiding the fact that money is still owed.
        self.auth(self.waiter)
        response = self._settle({"method": "CARD", "amount": "100.00", "idempotency_key": "settle-empty-key"})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(PosTender.objects.count(), 0)
