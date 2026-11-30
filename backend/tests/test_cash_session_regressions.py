"""Regression tests for cash-session opening, accountant grants, and desk scoping."""
from decimal import Decimal
import importlib
from types import SimpleNamespace

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection

from apps.accounts.capabilities import has_capability
from apps.accounts.models import Capability, RoleCapability, User
from apps.audit.models import AuditLog
from apps.bookings.models import Booking
from apps.finance.models import CashSession, Expense, FinancialControlPolicy
from apps.finance.services.cash_session_service import (
    close_cash_session, open_cash_session, review_cash_variance,
)
from apps.finance.services.expense_service import create_expense, post_expense, review_expense, submit_expense
from apps.finance.services.journal_service import record_cash_drop
from apps.finance.services.supplier_payment_service import (
    propose_supplier_payment, review_supplier_payment, submit_supplier_payment,
)
from apps.guest_services.models import LaundryOrder, MiniMartProduct
from apps.guest_services.services.laundry_service import create_laundry_order
from apps.inventory.models import StockItem, StockLocation
from apps.inventory.services.inventory_service import record_stock_movement
from apps.pos.models import MenuCategory, MenuItem, PosOrder, PosTender
from apps.pos.services.order_service import capture_direct_tender, create_order, submit_order, transition_order

from .base import BaseAPITestCase
from .factories import make_booking, make_guest, make_room_type, make_staff


class CashSessionLifecycleRegressionTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.cashier = make_staff("reg-cashier@staff.dev", role=User.Role.RECEPTIONIST)
        self.manager = make_staff("reg-manager@staff.dev", role=User.Role.MANAGER)
        policy = FinancialControlPolicy.objects.get(name="Default financial controls")
        policy.cash_variance_manager_approval_threshold = Decimal("10.00")
        policy.save(update_fields=["cash_variance_manager_approval_threshold", "updated_at"])

    def test_open_cash_session_refuses_when_previous_session_is_pending_review(self):
        first = open_cash_session(cashier=self.cashier, actor=self.cashier, opening_float="100.00")
        pending = close_cash_session(cash_session=first, cashier=self.cashier, counted_cash="0.00")
        self.assertEqual(pending.status, CashSession.Status.PENDING_REVIEW)

        with self.assertRaises(ValidationError) as exc:
            open_cash_session(cashier=self.cashier, actor=self.cashier, opening_float="0.00")
        self.assertIn(pending.reference, str(exc.exception))
        self.assertIn("variance", str(exc.exception).lower())

        self.auth(self.cashier)
        response = self.client.post("/api/admin/pos/cash-sessions/open/", {"opening_float": "0.00"}, format="json")
        self.assertEqual(response.status_code, 400, response.content)
        body = response.json()
        self.assertFalse(body["success"])
        self.assertIn(pending.reference, str(body.get("errors") or body.get("message")))

        # Complete variance review (even rejected) -> a new drawer can now be opened.
        review_cash_variance(
            cash_session=pending, reviewer=self.manager, approved=False, review_note="Count discrepancy logged."
        )
        reopened = self.client.post("/api/admin/pos/cash-sessions/open/", {"opening_float": "50.00"}, format="json")
        self.assertEqual(reopened.status_code, 201, reopened.content)
        data = reopened.json()["data"]
        self.assertEqual(data["status"], CashSession.Status.OPEN)
        self.assertNotEqual(data["reference"], pending.reference)

    def test_open_cash_session_returns_existing_open_session_idempotently(self):
        self.auth(self.cashier)
        first = self.client.post("/api/admin/pos/cash-sessions/open/", {"opening_float": "100.00"}, format="json")
        self.assertEqual(first.status_code, 201, first.content)
        second = self.client.post("/api/admin/pos/cash-sessions/open/", {"opening_float": "200.00"}, format="json")
        self.assertEqual(second.status_code, 201, second.content)
        self.assertEqual(second.json()["data"]["reference"], first.json()["data"]["reference"])
        self.assertEqual(second.json()["data"]["status"], CashSession.Status.OPEN)

    def test_cash_sessions_list_mine_filter_isolates_privileged_caller_from_other_cashiers(self):
        reception_drawer = open_cash_session(cashier=self.cashier, actor=self.cashier, opening_float="250.00")
        admin = make_staff("reg-admin@staff.dev", role=User.Role.ADMIN)

        self.auth(admin)
        # Accounting Cash Management (no ?mine=1) sees all drawers.
        all_rows = self.client.get("/api/admin/finance/cash-sessions/", {"status": "OPEN"})
        self.assertEqual(all_rows.status_code, 200, all_rows.content)
        self.assertTrue(any(r["reference"] == reception_drawer.reference for r in all_rows.json()["data"]))

        # Desk drawer banner (?mine=1) never returns another cashier's OPEN drawer.
        own_rows = self.client.get("/api/admin/finance/cash-sessions/", {"status": "OPEN", "mine": "1"})
        self.assertEqual(own_rows.status_code, 200, own_rows.content)
        self.assertEqual(own_rows.json()["data"], [])

        # Once admin opens their own drawer, ?mine=1 returns only theirs.
        admin_drawer = open_cash_session(cashier=admin, actor=admin, opening_float="500.00")
        own_after = self.client.get("/api/admin/finance/cash-sessions/", {"status": "OPEN", "mine": "1"})
        self.assertEqual(own_after.status_code, 200, own_after.content)
        self.assertEqual([r["reference"] for r in own_after.json()["data"]], [admin_drawer.reference])

    def test_pending_review_drawer_rejected_with_clear_message_when_copied_into_settlement(self):
        session = open_cash_session(cashier=self.cashier, actor=self.cashier, opening_float="100.00")
        pending = close_cash_session(cash_session=session, cashier=self.cashier, counted_cash="0.00")

        # 1. Whole-bill booking payment / settle
        rt = make_room_type()
        guest = make_guest()
        booking = make_booking(guest=guest, room_type=rt, status=Booking.Status.CHECKED_IN)
        self.auth(self.cashier)
        pay_res = self.client.post("/api/admin/payments/record/", {
            "booking_reference": booking.booking_reference,
            "amount": "1000.00",
            "provider": "CASH",
            "cash_session_reference": pending.reference,
            "idempotency_key": "reg-copy-pending-1",
        }, format="json")
        self.assertEqual(pay_res.status_code, 400, pay_res.content)
        self.assertIn("manager review", str(pay_res.json()).lower())
        self.assertIn("not open", str(pay_res.json()).lower())

        # 2. Walk-in laundry settle
        laundry, _ = create_laundry_order(
            customer_name="Walk In",
            customer_phone="08030001234",
            items=[{"description": "Shirt", "quantity": 1, "unit_price": "1500.00"}],
            actor=self.cashier,
        )
        laundry_res = self.client.post(
            f"/api/admin/service-requests/laundry/{laundry.reference}/settle/",
            {"method": "CASH", "cash_session_reference": pending.reference},
            format="json",
        )
        self.assertEqual(laundry_res.status_code, 400, laundry_res.content)
        self.assertIn("manager review", str(laundry_res.json()).lower())
        self.assertIn("not open", str(laundry_res.json()).lower())

        # 3. Accountant executing an approved supplier payment with a PENDING_REVIEW drawer
        accountant = make_staff("reg-pend-acct@staff.dev", role=User.Role.ACCOUNTANT)
        acct_first = open_cash_session(cashier=accountant, actor=accountant, opening_float="5000.00")
        acct_pending = close_cash_session(cash_session=acct_first, cashier=accountant, counted_cash="0.00")
        payable, _ = create_expense(
            actor=accountant, category="Supplies", amount="500.00",
            payment_method=Expense.PaymentMethod.PAYABLE,
            accounting_class=Expense.AccountingClass.OPERATING,
            payee="Vendor", idempotency_key="pend-exp-pay-1",
        )
        submit_expense(expense=payable, actor=accountant)
        review_expense(expense=payable, reviewer=self.manager, approved=True, review_note="Approved")
        post_expense(expense=payable, actor=accountant)
        spr, _ = propose_supplier_payment(
            expense=payable, actor=accountant, method=Expense.PaymentMethod.CASH,
            amount="500.00", idempotency_key="pend-spr-1",
        )
        submit_supplier_payment(request=spr, actor=accountant)
        review_supplier_payment(request=spr, reviewer=self.manager, approved=True, review_note="Approved cash pay")
        self.auth(accountant)
        exp_pay = self.client.post(
            f"/api/admin/finance/supplier-payments/{spr.reference}/execute/",
            {"cash_session_reference": acct_pending.reference},
            format="json",
        )
        self.assertEqual(exp_pay.status_code, 400, exp_pay.content)
        self.assertIn("variance review", str(exp_pay.json()).lower())
        self.assertIn("not open", str(exp_pay.json()).lower())

        # 4. Creating a direct cash expense with a PENDING_REVIEW drawer
        with self.assertRaises(ValidationError) as exp_create_exc:
            create_expense(
                actor=accountant, category="Fuel", amount="200.00",
                payment_method=Expense.PaymentMethod.CASH,
                accounting_class=Expense.AccountingClass.OPERATING,
                cash_session=acct_pending, idempotency_key="pend-cash-exp-create-1",
            )
        self.assertIn("variance review", str(exp_create_exc.exception).lower())
        self.assertIn("not open", str(exp_create_exc.exception).lower())

        # 5. Safe drop on a PENDING_REVIEW drawer
        with self.assertRaises(ValidationError) as drop_exc:
            record_cash_drop(cash_session=acct_pending, actor=accountant, amount="10.00")
        self.assertIn("variance review", str(drop_exc.exception).lower())
        self.assertIn("not open", str(drop_exc.exception).lower())

        # 6. POS cash tender on a PENDING_REVIEW drawer
        pos_cashier = make_staff("reg-pos-cashier@staff.dev", role=User.Role.CASHIER)
        pos_first = open_cash_session(cashier=pos_cashier, actor=pos_cashier, opening_float="100.00")
        pos_pending = close_cash_session(cash_session=pos_first, cashier=pos_cashier, counted_cash="0.00")
        cat = MenuCategory.objects.create(name="Bar", slug="reg-bar", service_area=MenuCategory.ServiceArea.BAR)
        menu_item = MenuItem.objects.create(category=cat, name="Water", sku="REG-WATER", base_price=Decimal("500.00"))
        order, _ = create_order(
            mode=PosOrder.Mode.TAKEAWAY,
            lines=[{"menu_item_id": menu_item.pk, "quantity": 1}],
            actor=pos_cashier,
            idempotency_key="pend-pos-order-1",
        )
        submit_order(order=order, actor=pos_cashier)
        order = transition_order(order=order, target_status=PosOrder.Status.DELIVERED, actor=pos_cashier)
        with self.assertRaises(ValidationError) as tender_exc:
            capture_direct_tender(
                order=order, method=PosTender.Method.CASH, amount=Decimal("500.00"),
                actor=pos_cashier, cash_session=pos_pending, idempotency_key="pend-pos-tender-1",
            )
        self.assertIn("variance review", str(tender_exc.exception).lower())
        self.assertIn("open cashier session", str(tender_exc.exception).lower())

        # 7. Mini Mart cash checkout with a PENDING_REVIEW drawer
        store = StockLocation.objects.create(code="REG-REC", name="Reception shelf")
        stock_item = StockItem.objects.create(
            sku="REG-MART-SODA", name="Soda", category="Drinks",
            item_type="SELLABLE_PRODUCT", base_unit="BOTTLE", standard_cost="100", reorder_level="1",
        )
        product = MiniMartProduct.objects.create(item=stock_item, location=store, selling_price="300.00")
        record_stock_movement(
            item=stock_item, location=store, movement_type="OPENING", quantity_delta="5",
            source_key="reg-mart-open-1",
        )
        self.auth(self.cashier)
        mart_res = self.client.post("/api/admin/service-requests/reception/minimart/checkout/", {
            "expected_total": "300.00",
            "payment_method": "CASH",
            "cash_session_reference": pending.reference,
            "idempotency_key": "pend-mart-1",
            "lines": [{"product_id": product.pk, "quantity": 1}],
        }, format="json")
        self.assertEqual(mart_res.status_code, 400, mart_res.content)
        self.assertIn("variance review", str(mart_res.json()).lower())
        self.assertIn("not open", str(mart_res.json()).lower())


class AccountantCashSessionCapabilityTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.accountant = make_staff("reg-accountant@staff.dev", role=User.Role.ACCOUNTANT)
        self.approver = make_staff("reg-approver@staff.dev", role=User.Role.MANAGER)

    def test_accountant_has_cash_session_open_and_close_and_can_use_own_drawer(self):
        self.assertTrue(has_capability(self.accountant, "cash_session.open"))
        self.assertTrue(has_capability(self.accountant, "cash_session.close"))
        self.assertFalse(has_capability(self.accountant, "payment.refund.approve"))

        self.auth(self.accountant)
        cap_res = self.client.get("/api/auth/capabilities/")
        self.assertEqual(cap_res.status_code, 200, cap_res.content)
        caps = cap_res.json()["data"]["capabilities"]
        self.assertIn("cash_session.open", caps)
        self.assertIn("cash_session.close", caps)

        # Open drawer via POS endpoint
        opened = self.client.post("/api/admin/pos/cash-sessions/open/", {"opening_float": "20000.00"}, format="json")
        self.assertEqual(opened.status_code, 201, opened.content)
        ref = opened.json()["data"]["reference"]

        # Create + approve + settle/post cash expense using accountant's own drawer
        exp_res = self.client.post("/api/admin/finance/expenses/", {
            "category": "Stationery",
            "accounting_class": "OPERATING",
            "payment_method": "CASH",
            "amount": "1500.00",
            "payee": "Paper Depot",
            "cash_session_reference": ref,
            "idempotency_key": "acct-cash-exp-1",
        }, format="json")
        self.assertEqual(exp_res.status_code, 201, exp_res.content)
        expense = Expense.objects.get(reference=exp_res.json()["data"]["reference"])
        submit_expense(expense=expense, actor=self.accountant)
        review_expense(expense=expense, reviewer=self.approver, approved=True, review_note="Approved")
        post_expense(expense=expense, actor=self.accountant)

        # Close drawer cleanly with expected cash (20000 - 1500 = 18500)
        closed = self.client.post(
            f"/api/admin/pos/cash-sessions/{ref}/close/",
            {"counted_cash": "18500.00"},
            format="json",
        )
        self.assertEqual(closed.status_code, 200, closed.content)
        self.assertEqual(closed.json()["data"]["status"], CashSession.Status.CLOSED)

    def test_migration_0039_forwards_and_backwards_is_reversible(self):
        mig = importlib.import_module("apps.accounts.migrations.0039_accountant_cash_session_capability")
        editor = SimpleNamespace(connection=connection)
        # Simulate pre-0039 database state: accountant lacks cash_session.*
        RoleCapability.objects.filter(
            role=User.Role.ACCOUNTANT,
            capability__code__in=("cash_session.open", "cash_session.close"),
        ).delete()
        AuditLog.objects.filter(action=mig.ACTION).delete()

        mig.forwards(apps, editor)
        self.assertTrue(
            RoleCapability.objects.filter(role=User.Role.ACCOUNTANT, capability__code="cash_session.open").exists()
        )
        self.assertTrue(
            RoleCapability.objects.filter(role=User.Role.ACCOUNTANT, capability__code="cash_session.close").exists()
        )

        # Backwards removes ONLY the grants created by 0039
        mig.backwards(apps, editor)
        self.assertFalse(
            RoleCapability.objects.filter(role=User.Role.ACCOUNTANT, capability__code="cash_session.open").exists()
        )
        self.assertFalse(
            RoleCapability.objects.filter(role=User.Role.ACCOUNTANT, capability__code="cash_session.close").exists()
        )
        # Re-apply forwards so DB remains clean for any subsequent tests
        mig.forwards(apps, editor)
