"""Capability catalogue and least-privilege role resolution.

The persisted ``RoleCapability`` rows are the authorization source. JWT claims,
terminal identifiers, department labels, and browser checks are never security
boundaries. Legacy endpoint role allowlists intentionally remain narrower until
individual APIs are migrated and tested.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - imports only for static analysis
    from .models import User


# Capability codes are stable API/security identifiers, not display labels.
CAPABILITY_DEFINITIONS = (
    ("account.view", "View staff accounts", "Identity", "View permitted staff account information."),
    ("account.manage", "Manage staff accounts", "Identity", "Create and change staff roles/accounts."),
    ("booking.read", "View reservations", "Reservations", "Read reservation and guest operational details."),
    ("booking.manage", "Manage reservations", "Reservations", "Create and manage permitted reservations."),
    ("stay.check_in", "Check in guests", "Stays", "Perform a validated guest check-in."),
    ("stay.check_out", "Check out guests", "Stays", "Perform a validated guest check-out."),
    ("folio.view", "View folios", "Finance", "View permitted guest folios and balances."),
    ("folio.charge.post", "Post normal folio charges", "Finance", "Post permitted normal charges to an open folio."),
    ("finance.controls.manage", "Manage finance controls", "Finance", "Create effective-dated financial control policies."),
    ("payment.read", "Read payment ledger", "Finance", "Review payment and refund records."),
    ("payment.capture", "Capture collections", "Finance", "Record permitted tender collections."),
    ("payment.receipt.send", "Send guest receipts", "Finance", "Send a verified booking receipt to its guest."),
    ("payment.refund.request", "Request refunds", "Finance", "Request a refund, void, or controlled discount."),
    ("payment.refund.approve", "Approve sensitive money actions", "Finance", "Approve policy-controlled refunds, voids, and discounts."),
    ("cash_session.open", "Open cash sessions", "Cashier", "Open the user's permitted cash session."),
    ("cash_session.close", "Close cash sessions", "Cashier", "Close the user's permitted cash session."),
    ("expense.manage", "Manage expenses", "Finance", "Create, submit, and post permitted expense records."),
    ("expense.request", "Request an expense handover", "Finance",
     "Create a DRAFT Store Keeper / Procurement expense handover only. Does not approve, post or execute payment."),
    ("expense.approve", "Approve expenses", "Finance", "Independently approve or reject controlled expense requests."),
    ("pos.order.manage", "Manage general POS orders", "POS", "Manage permitted room-service, restaurant, takeaway, and order records."),
    ("pos.menu.manage", "Manage all POS menus", "POS", "Create and manage every POS menu category, item, and modifier."),
    ("restaurant.menu.manage", "Manage restaurant menu", "Restaurant", "Create and manage restaurant-category menu items."),
    ("restaurant.order.manage", "Manage restaurant orders", "Restaurant", "Create and progress restaurant orders."),
    ("restaurant.table.manage", "Manage restaurant tables", "Restaurant", "Maintain table records and table-service sessions."),
    ("bar.order.manage", "Manage bar orders", "Bar", "Create and progress bar orders."),
    ("bar.menu.manage", "Manage bar menu", "Bar", "Maintain bar-category menu items."),
    ("pos.return.record", "Record unopened-item returns", "POS",
     "Record untouched, unopened items returned by a guest against a delivered bar/restaurant order."),
    ("pos.return.refund", "Pay out return refunds", "POS",
     "Complete the refund owed when unopened items are returned, within the configured money controls."),
    ("minimart.return.record", "Record Mini Mart returns", "Mini Mart",
     "Record stock and bill corrections for goods returned against a Mini Mart sale."),
    ("minimart.return.refund", "Refund Mini Mart returns", "Mini Mart",
     "Pay a Mini Mart return refund through the controlled cash/provider workflow."),
    ("minimart.receipt.print", "Print Mini Mart receipts", "Mini Mart",
     "Issue an authoritative thermal receipt for a Mini Mart sale."),
    ("kitchen.queue.view", "View production queues", "Kitchen", "View the user's assigned kitchen or bar production queue."),
    ("kitchen.ticket.manage", "Progress production tickets", "Kitchen", "Start, mark ready, or complete assigned production tickets."),
    ("guest_request.manage", "Manage guest requests", "Guest services", "Create or progress permitted guest requests."),
    ("guest_request.assign", "Dispatch guest requests", "Guest services", "Assign or re-route guest service requests."),
    ("guest_amenity.allocate", "Allocate guest amenities", "Inventory",
     "Allocate basic guest-amenity stock (soap, toothbrush, toothpaste, tissue) into the Reception Department's stock."),
    ("guest_amenity.issue", "Issue guest amenities", "Reception",
     "Issue basic guest amenities to checking-in guests from the Reception Department's own allocation."),
    ("breakfast.issue", "Record complementary breakfast", "Reception",
     "Record a complementary breakfast served to an eligible lodged guest, with no folio charge and no inventory movement."),
    ("housekeeping.task.manage", "Manage housekeeping tasks", "Operations", "Work permitted housekeeping tasks."),
    ("housekeeping.task.assign", "Dispatch housekeeping tasks", "Operations", "Assign and inspect housekeeping tasks."),
    ("maintenance.work_order.manage", "Manage maintenance work orders", "Operations", "Work permitted maintenance orders."),
    ("maintenance.work_order.assign", "Dispatch maintenance work orders", "Operations", "Assign and verify maintenance work orders."),
    # Task 09 of targeted_fixes_01 splits the ONE inventory capability into the
    # two authorities it always conflated:
    #
    #   inventory.manage — the inventory WORKSPACE: reading balances, movements,
    #                      counts, recipes, consumption hand-offs and reports.
    #   inventory.record — RECORDING stock: creating stock items, opening
    #                      stock, receipts, issues, returns, transfers,
    #                      replenishment, balances adjustments and stock counts.
    #
    # Only the Store Keeper, the Administrator and the General Manager hold
    # inventory.record. Reading stock stays exactly as wide as before, so no
    # department loses visibility of the stock it consumes.
    ("inventory.manage", "Manage inventory", "Inventory", "View permitted inventory records, balances and movements."),
    ("inventory.record", "Record stock", "Inventory",
     "Create stock items, opening stock, receipts, issues, returns, transfers, replenishments, "
     "adjustments and stock counts."),
    ("inventory.adjust.approve", "Approve inventory adjustments", "Inventory", "Approve count variances before stock adjustments post."),
    # Bar Store daily stock account (bin card). Split exactly like the
    # inventory workspace above: reading the stock account, operating it
    # (open/close session, record complimentary items and damages), and the
    # management approval that authorises damage, reconciliation and
    # correction records.
    ("bar_store.view", "View Bar Store stock account", "Bar Store",
     "View the Bar Store daily stock sessions, bin-card figures, stock history and session summaries."),
    ("bar_store.operate", "Operate Bar Store stock account", "Bar Store",
     "Open and close Bar Store stock sessions and record complimentary items, damages and stock corrections."),
    ("bar_store.adjust.approve", "Approve Bar Store stock adjustments", "Bar Store",
     "Authorise complimentary items, damages, physical-stock reconciliations and stock corrections."),
    ("procurement.manage", "Manage procurement", "Inventory", "Create and receive permitted procurement records."),
    ("procurement.approve", "Approve procurement", "Inventory", "Approve purchase orders requested by another user."),
    ("staff.profile.manage", "Manage staff operational profiles", "Staff operations", "Create and maintain non-sensitive staff operational profiles."),
    ("staff.view", "View staff records", "Staff operations", "View permitted staff operational records, including biometric enrollment and attendance status."),
    ("staff.manage", "Manage staff records", "Staff operations", "Record permitted staff operational changes, including another staff member's biometric enrollment or revocation."),
    ("shift.manage", "Manage staff shifts", "Staff operations", "Create, schedule, and cancel staff shifts."),
    ("attendance.clock", "Clock attendance", "Staff operations", "Record the user's own source-keyed attendance events."),
    ("attendance.manage", "Manage attendance", "Staff operations", "View workforce attendance records and resolve permitted operations."),
    ("leave.request", "Request leave", "Staff operations", "Submit and cancel the user's permitted leave requests."),
    ("leave.approve", "Approve leave", "Staff operations", "Review leave requests for other staff members."),
    ("payroll.view", "View payroll", "Payroll", "View payroll run and compensation records."),
    ("payroll.manage", "Prepare payroll", "Payroll", "Maintain compensation records and prepare payroll runs."),
    ("payroll.approve", "Approve payroll", "Payroll", "Independently approve a submitted payroll run."),
    ("reports.financial.view", "View financial reports", "Reports", "View financial reporting and exports."),
    ("audit.view", "View audit records", "Security", "View immutable audit history."),
    ("terminal.manage", "Manage workstation registry", "Security", "Register, label, and deactivate informational workstations."),
    ("service_qr.manage", "Manage guest service QR links", "Guest services", "Create and revoke signed room/table service links."),
    ("rooms_inspection.view", "View occupied rooms for inspection", "Rooms Inspection", "View room numbers and limited occupancy facts for room checks."),
    ("rooms_inspection.report", "Submit room inspection reports", "Rooms Inspection", "Submit append-only inspection and suspected occupancy discrepancy reports."),
    ("rooms_inspection.review", "Review room inspection reports", "Rooms Inspection", "Review inspection reports and update follow-up status only; grant explicitly per user."),
    ("settings.manage", "Manage hotel settings", "Administration", "Manage hotel-wide configuration."),
    ("sign_in.any_device", "Sign in from any device", "Identity",
     "Sign in, refresh a session and use operational screens from any device instead of only "
     "from an enrolled front-desk desktop. Granted to management by default and to anyone else "
     "only as an explicit, audited grant — it is authority, not a rung on a departmental ladder."),
)

ALL_CAPABILITY_CODES = frozenset(item[0] for item in CAPABILITY_DEFINITIONS)

# Global compatibility matrix. New department roles receive only their
# operational surface; legacy API allowlists are not widened by these grants.
ROLE_CAPABILITY_CODES = {
    "ADMIN": ALL_CAPABILITY_CODES,
    "MANAGER": frozenset({
        "account.view", "booking.read", "booking.manage", "stay.check_in", "stay.check_out",
        "folio.view", "folio.charge.post", "finance.controls.manage", "payment.read", "payment.capture",
        "payment.receipt.send", "payment.refund.request", "payment.refund.approve", "cash_session.open",
        "cash_session.close", "expense.manage", "expense.approve",
        "pos.order.manage", "pos.menu.manage", "restaurant.menu.manage", "restaurant.order.manage", "restaurant.table.manage",
        "bar.order.manage", "bar.menu.manage", "pos.return.record", "pos.return.refund",
        "minimart.return.record", "minimart.return.refund", "minimart.receipt.print",
        "kitchen.queue.view", "kitchen.ticket.manage",
        "guest_request.manage", "guest_request.assign", "housekeeping.task.manage", "housekeeping.task.assign",
        "maintenance.work_order.manage", "maintenance.work_order.assign", "inventory.manage", "inventory.record",
        "inventory.adjust.approve",
        "bar_store.view", "bar_store.operate", "bar_store.adjust.approve",
        "procurement.manage", "procurement.approve", "staff.profile.manage", "staff.view", "staff.manage",
        "shift.manage", "attendance.clock",
        "attendance.manage", "leave.request", "leave.approve", "payroll.view", "payroll.manage", "payroll.approve",
        "reports.financial.view", "terminal.manage", "service_qr.manage", "sign_in.any_device",
        # See GENERAL_MANAGER: the management tier covers the front desk's
        # guest-amenity allocation, issuance and breakfast recording.
        "guest_amenity.allocate", "guest_amenity.issue", "breakfast.issue",
    }),
    "RECEPTIONIST": frozenset({
        "booking.read", "booking.manage", "stay.check_in", "stay.check_out", "folio.view", "folio.charge.post",
        "payment.read", "payment.capture", "payment.receipt.send", "payment.refund.request",
        # The front desk takes cash for check-out settlement, laundry and POS
        # tenders, and every one of those paths requires the ACTING cashier's own
        # open CashSession. Without these two codes the desk could not take a
        # single cash payment. Scoped to the caller's OWN drawer by
        # CashSessionListView and cash_session_service.
        "cash_session.open", "cash_session.close",
        "guest_request.manage", "guest_request.assign", "housekeeping.task.manage", "housekeeping.task.assign",
        "maintenance.work_order.manage", "maintenance.work_order.assign", "attendance.clock", "leave.request",
        "guest_amenity.issue", "breakfast.issue",
        # Mini Mart returns/refunds/receipts are a reception workflow. These
        # scoped codes deliberately do NOT grant the bar/restaurant return
        # endpoints (pos.return.*), which remain management/POS-only.
        "minimart.return.record", "minimart.return.refund", "minimart.receipt.print",
    }),
    # Historical role: no new assignment can select CASHIER. Its persisted
    # grants are retained for old rows and are copied to WAITER by migration
    # 0029 so the Restaurants role inherits the cashier workflow unchanged.
    "CASHIER": frozenset({
        "folio.charge.post", "payment.capture", "payment.refund.request", "cash_session.open",
        "cash_session.close", "expense.manage", "pos.order.manage", "attendance.clock", "leave.request",
        "pos.return.record", "pos.return.refund",
    }),
    "HOUSEKEEPING": frozenset({
        "housekeeping.task.manage", "maintenance.work_order.manage",
        "guest_request.manage", "attendance.clock", "leave.request",
    }),
    "MAINTENANCE": frozenset({
        "maintenance.work_order.manage", "guest_request.manage", "attendance.clock", "leave.request",
    }),
    "INVENTORY_CLERK": frozenset({
        "inventory.manage", "inventory.record", "guest_amenity.allocate", "procurement.manage", "expense.request",
        "bar_store.view", "bar_store.operate",
        "attendance.clock", "leave.request",
    }),
    "FRONT_DESK_SUPERVISOR": frozenset({
        "booking.read", "booking.manage", "stay.check_in", "stay.check_out", "folio.view", "folio.charge.post",
        "payment.read", "payment.capture", "payment.receipt.send", "payment.refund.request",
        "cash_session.open", "cash_session.close",
        "guest_request.manage", "guest_request.assign",
        "housekeeping.task.manage", "housekeeping.task.assign", "maintenance.work_order.manage",
        "maintenance.work_order.assign", "attendance.clock", "attendance.manage", "leave.request",
    }),
    "GENERAL_MANAGER": frozenset({
        "account.view", "booking.read", "booking.manage", "stay.check_in", "stay.check_out", "folio.view",
        "folio.charge.post", "finance.controls.manage", "payment.read", "payment.capture", "payment.receipt.send",
        "payment.refund.request", "payment.refund.approve", "cash_session.open", "cash_session.close",
        "expense.manage", "expense.approve", "expense.request",
        "pos.order.manage", "pos.menu.manage", "restaurant.menu.manage", "restaurant.order.manage", "restaurant.table.manage",
        "bar.order.manage", "bar.menu.manage", "pos.return.record", "pos.return.refund",
        "minimart.return.record", "minimart.return.refund", "minimart.receipt.print",
        "kitchen.queue.view", "kitchen.ticket.manage", "guest_request.manage",
        "guest_request.assign", "housekeeping.task.manage", "housekeeping.task.assign", "maintenance.work_order.manage",
        "maintenance.work_order.assign", "inventory.manage", "inventory.record", "inventory.adjust.approve",
        "bar_store.view", "bar_store.operate", "bar_store.adjust.approve",
        "procurement.manage",
        "procurement.approve", "staff.profile.manage", "staff.view", "staff.manage", "shift.manage",
        "attendance.clock", "attendance.manage",
        "leave.request", "leave.approve", "payroll.view", "payroll.manage", "payroll.approve",
        "reports.financial.view", "terminal.manage", "service_qr.manage",
        "sign_in.any_device",
        # Guest amenities and complementary breakfast (migration 0037 granted the
        # allocation; issue/record belong to the same station, and the management
        # tier must be able to cover the front desk. ROLE_CAPABILITY_CODES had
        # drifted from what 0037 seeded — it omitted allocate entirely — so the
        # matrix an auditor reads no longer matched the grants the API enforces.)
        "guest_amenity.allocate", "guest_amenity.issue", "breakfast.issue",
    }),
    "RESTAURANT_MANAGER": frozenset({
        "restaurant.order.manage", "restaurant.table.manage", "restaurant.menu.manage", "payment.capture",
        "pos.return.record", "pos.return.refund",
        "kitchen.queue.view", "attendance.clock", "attendance.manage", "shift.manage", "leave.request",
    }),
    "WAITER": frozenset({
        "restaurant.order.manage", "bar.order.manage", "payment.capture", "guest_request.manage",
        "attendance.clock", "leave.request", "pos.return.record",
        # Bar staff run the Bar Store bin card: the daily stock account is
        # opened, kept and closed at the bar. Complimentary items, damages and
        # corrections still record a management approver
        # (``bar_store.adjust.approve`` stays with management).
        "bar_store.view", "bar_store.operate",
        # Transferred from the retired standalone Cashier & Bar roles. Sensitive
        # approvals, financial reports, payroll and administration are NOT
        # included; existing maker-checker and reconciliation rules remain.
        "folio.charge.post", "payment.refund.request", "cash_session.open", "cash_session.close",
        "expense.manage", "pos.order.manage", "pos.return.refund",
    }),
    "BAR_MANAGER": frozenset({
        "bar.order.manage", "bar.menu.manage", "payment.capture", "kitchen.queue.view", "attendance.clock",
        "pos.return.record", "pos.return.refund",
        "bar_store.view", "bar_store.operate",
        "attendance.manage", "shift.manage", "leave.request",
    }),
    "BARTENDER": frozenset({
        "bar.order.manage", "payment.capture", "guest_request.manage", "attendance.clock", "leave.request",
        "pos.return.record",
        "bar_store.view", "bar_store.operate",
    }),
    "KITCHEN_MANAGER": frozenset({
        "kitchen.queue.view", "kitchen.ticket.manage", "attendance.clock", "attendance.manage", "shift.manage",
        "leave.request",
    }),
    "CHEF": frozenset({"kitchen.queue.view", "kitchen.ticket.manage", "attendance.clock", "leave.request"}),
    "HOUSEKEEPING_MANAGER": frozenset({
        "housekeeping.task.manage", "housekeeping.task.assign", "guest_request.manage", "guest_request.assign",
        "attendance.clock", "attendance.manage", "shift.manage", "leave.request",
    }),
    "HOUSEKEEPER": frozenset({
        "housekeeping.task.manage", "maintenance.work_order.manage",
        "guest_request.manage", "attendance.clock", "leave.request",
    }),
    "MAINTENANCE_TECHNICIAN": frozenset({
        "maintenance.work_order.manage", "guest_request.manage", "attendance.clock", "leave.request",
    }),
    "ACCOUNTS_MANAGER": frozenset({
        "account.view", "folio.view", "folio.charge.post", "finance.controls.manage", "payment.read", "payment.capture",
        "payment.refund.request", "payment.refund.approve", "cash_session.open", "cash_session.close",
        "expense.manage", "expense.approve", "payroll.view", "payroll.manage", "payroll.approve",
        "reports.financial.view",
        # Every other staff role holds ``attendance.clock``; its absence here
        # made the accounts manager the one employee who could not record their
        # own attendance. ``clock_attendance`` authorises the *actor*, so the
        # terminal's own "open a record for this staff member" path failed with
        # the misleading "limited to the active staff member" refusal. The
        # persisted grants are corrected by migration 0024.
        "attendance.clock",
    }),
    "ACCOUNTANT": frozenset({
        "folio.view", "folio.charge.post", "payment.read", "payment.capture", "payment.refund.request", "expense.manage",
        "payroll.view", "payroll.manage", "reports.financial.view", "attendance.clock", "leave.request",
    }),
    "HR_MANAGER": frozenset({
        "staff.profile.manage", "staff.view", "staff.manage", "shift.manage", "attendance.clock", "attendance.manage",
        "leave.request",
        "leave.approve", "payroll.view", "payroll.manage", "payroll.approve",
    }),
    # The HR department's ONE standard role. It carries the HR *work* — staff
    # records, shifts, attendance administration, leave requests, payroll
    # preparation — and none of the sensitive approvals: approving leave,
    # payroll or an expense is a maker-checker decision granted explicitly per
    # person (accounts.departments.SENSITIVE_APPROVAL_CAPABILITIES), so a title
    # alone can never authorise money or somebody else's leave.
    "HR_OFFICER": frozenset({
        "staff.profile.manage", "staff.view", "staff.manage", "shift.manage",
        "attendance.clock", "attendance.manage", "leave.request",
        "payroll.view", "payroll.manage",
    }),
    "SECURITY": frozenset({"guest_request.manage", "attendance.clock"}),
    # Admin Manager/Procurement consolidates Procurement and non-approval HR
    # administration (staff records, shifts, attendance administration) and
    # inventory management. Maker-checker approvals (procurement.approve, payroll.approve,
    # leave.approve, expense.approve) are intentionally excluded by default.
    "PROCUREMENT_OFFICER": frozenset({
        "procurement.manage", "staff.profile.manage", "staff.view", "staff.manage",
        "shift.manage", "attendance.clock", "attendance.manage", "leave.request",
        # Task 09: stock visibility only. Recording stock items, opening stock,
        # counts and adjustments belongs to the Store Keeper, Admin and General
        # Manager — this role administers procurement and staff records. The
        # Bar Store stock account is likewise visible, not operable.
        "inventory.manage", "expense.request",
        "bar_store.view",
    }),
    # Task 09: the Store Keeper is the hotel's stock custodian, so they keep the
    # full inventory workspace AND stock-recording authority. The Bar Store
    # daily stock account is part of that custody (open/close/record), while
    # management approval stays with management.
    "STOREKEEPER": frozenset({
        "inventory.manage", "inventory.record", "guest_amenity.allocate", "procurement.manage", "expense.request",
        "bar_store.view", "bar_store.operate",
        "attendance.clock", "leave.request",
    }),
    "PORTER": frozenset({"guest_request.manage", "attendance.clock", "leave.request"}),
    "KITCHEN_ASSISTANT": frozenset({"kitchen.queue.view", "kitchen.ticket.manage", "attendance.clock", "leave.request"}),
    # Supervisor: departmental oversight only. May view staff records, monitor
    # attendance and record authorised manual attendance (attendance.manage),
    # and clock their own attendance. Deliberately NO shift.manage (managers
    # publish schedules), NO staff.manage / account.manage, NO payroll,
    # NO leave.approve and NO sensitive approvals — department assignment
    # never grants administrator privileges. Extra authority is only ever an
    # explicit per-user grant by an administrator.
    "SUPERVISOR": frozenset({
        "staff.view", "attendance.clock", "attendance.manage", "leave.request",
    }),
    # Laundry: operational staff — own attendance and leave requests only.
    "LAUNDRY": frozenset({"guest_request.manage", "attendance.clock", "leave.request"}),
    "GUEST": frozenset(),
}

# Deliberately separate from legacy broad endpoint role allowlists.
OPERATIONAL_STAFF_ROLES = frozenset(role for role in ROLE_CAPABILITY_CODES if role != "GUEST")

# ---------------------------------------------------------------------------
# Role compatibility mapping (audit N8)
#
# The accounts migration history left TWO housekeeping worker roles in
# ``User.Role`` with IDENTICAL capability grants:
#
#   HOUSEKEEPING — the original role code, referenced by early workflow code
#   HOUSEKEEPER  — added with the department capability seed
#
# The housekeeping workflow hard-coded ``User.Role.HOUSEKEEPING``, so a real
# HOUSEKEEPER account could not be assigned a task (HTTP 400), could not claim
# one, and saw an empty task list — while the capability matrix claimed both
# roles were equivalent.
#
# Both identifiers must remain valid (existing accounts and JWT/API consumers
# already reference them), so this module is the SINGLE place that maps the
# historical alias onto the canonical operational role. Workflow code must test
# membership here rather than comparing against one literal role code. A future
# migration can retire HOUSEKEEPER by rewriting the accounts and deleting the
# alias from this mapping alone.
# ---------------------------------------------------------------------------
CANONICAL_HOUSEKEEPING_ROLE = "HOUSEKEEPING"
HOUSEKEEPING_ROLE_ALIASES = frozenset({"HOUSEKEEPER"})
HOUSEKEEPING_WORKER_ROLES = frozenset({CANONICAL_HOUSEKEEPING_ROLE}) | HOUSEKEEPING_ROLE_ALIASES

# Maintenance staff/departments consolidated into Housekeepers (HOUSEKEEPING),
# while keeping historical MAINTENANCE / MAINTENANCE_TECHNICIAN worker aliases
# valid for legacy test fixtures and reversible migrations.
CANONICAL_MAINTENANCE_ROLE = "HOUSEKEEPING"
MAINTENANCE_ROLE_ALIASES = frozenset({"HOUSEKEEPER", "MAINTENANCE", "MAINTENANCE_TECHNICIAN"})
MAINTENANCE_WORKER_ROLES = frozenset({CANONICAL_MAINTENANCE_ROLE}) | MAINTENANCE_ROLE_ALIASES


def is_housekeeping_worker(user) -> bool:
    """True for an account that may be assigned and work housekeeping tasks."""
    return getattr(user, "role", None) in HOUSEKEEPING_WORKER_ROLES


def is_maintenance_worker(user) -> bool:
    """True for an account that may be assigned and work maintenance orders."""
    return getattr(user, "role", None) in MAINTENANCE_WORKER_ROLES


def capability_codes_for_user(user: "User") -> frozenset[str]:
    """Return active capability codes resolved from persisted server grants."""
    if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return frozenset()
    # A departmental capability is meaningful only when the persisted role and
    # staff-profile department agree. This is a server-side guard used by API
    # permissions and service-layer checks; a stale/conflicting profile fails
    # closed rather than lending authority from a different team.
    from .departments import GLOBAL_ROLES, department_context_is_valid

    if user.role not in GLOBAL_ROLES and user.role != "GUEST" and not department_context_is_valid(user):
        return frozenset()
    cached = getattr(user, "_jone_capability_codes", None)
    if cached is not None:
        return cached

    from .models import Capability, RoleCapability, User, UserCapabilityOverride

    if user.role == User.Role.ADMIN:
        # The Administrator is the hotel owner/CEO and the matrix grants that
        # role every capability by construction (ROLE_CAPABILITY_CODES["ADMIN"]
        # is the whole catalogue). Resolve it from the maintained catalogue —
        # not from whatever rows happen to exist in this database — so a
        # catalogue row that was never seeded, or was switched off by hand, can
        # never quietly leave the owner unable to see a screen that other staff
        # can see. Any capability row that still exists stays honoured too.
        # This only decides WHICH codes an ADMIN account holds; every
        # server-side gate still runs on every request.
        codes = set(ALL_CAPABILITY_CODES) | set(
            Capability.objects.filter(is_active=True).values_list("code", flat=True)
        )
        # Rooms Inspection is a separately delegated, sensitive workflow.
        # Neither generic Administrator nor any other generic role implies
        # these grants; individual auditable overrides are required.
        codes = {code for code in codes if not code.startswith("rooms_inspection.")}
        for effect, cap_code in (
            UserCapabilityOverride.objects.filter(user=user, capability__is_active=True)
            .values_list("effect", "capability__code")
        ):
            if not cap_code.startswith("rooms_inspection."):
                continue
            if effect == UserCapabilityOverride.Effect.GRANT:
                codes.add(cap_code)
            elif effect == UserCapabilityOverride.Effect.REVOKE:
                codes.discard(cap_code)
        codes = frozenset(codes)
    else:
        # Grants stay exactly what is on record for THIS role. One role per
        # department (apps.accounts.departments) is enforced at the assignment
        # boundary and by migration 0027, which moves an account onto the
        # department's role while preserving, as explicit per-user overrides,
        # every capability it already held. Resolution deliberately does NOT
        # quietly union a retired title with its department role here: an
        # authorization decision must be traceable to persisted rows, and a
        # silently wider grant is exactly the kind of surprise this codebase's
        # least-privilege rule exists to prevent.
        role_codes = set(
            RoleCapability.objects.filter(role=user.role, capability__is_active=True)
            .values_list("capability__code", flat=True)
        )
        # An empty persisted role is an explicit deny, not a signal to restore
        # the Python defaults. Restoring them here would undo the administrator's
        # last revocation and could resurrect inactive capabilities.
        for effect, cap_code in (
            UserCapabilityOverride.objects.filter(user=user, capability__is_active=True)
            .values_list("effect", "capability__code")
        ):
            if effect == UserCapabilityOverride.Effect.GRANT:
                role_codes.add(cap_code)
            elif effect == UserCapabilityOverride.Effect.REVOKE:
                role_codes.discard(cap_code)
        # Procurement must not gain payroll authority, even via legacy grants or overrides.
        if user.role == User.Role.PROCUREMENT_OFFICER:
            role_codes = {code for code in role_codes if not code.startswith("payroll.")}
        codes = frozenset(role_codes)
    user._jone_capability_codes = codes
    return codes


def has_capability(user: "User", capability: str) -> bool:
    """Return whether an active authenticated user holds a named capability."""
    return str(capability or "") in capability_codes_for_user(user)


# ---------------------------------------------------------------------------
# Combined operational duties (audited per-user capability presets)
#
# Preserves the single-primary-role / 13-department consolidation model:
# an employee keeps ONE primary ``User.role`` (for payroll, scheduling, and
# primary department identity), while an Administrator may explicitly grant
# the audited capability set of a compatible secondary role (for example,
# combining Store Keeper and Accountant duties on one account). Sensitive
# approval capabilities and ``rooms_inspection.*`` are never bundled.
# ---------------------------------------------------------------------------
COMBINED_DUTY_PRESETS: dict[str, dict] = {
    "ACCOUNTANT": {
        "key": "ACCOUNTANT",
        "label": "Accountant duties",
        "description": (
            "Adds Accounts, financial reports, payments, receipts, expenses, "
            "and payroll view/manage capabilities as audited overrides."
        ),
        "source_role": "ACCOUNTANT",
        "required_marker_capabilities": ("reports.financial.view", "payment.read"),
    },
    "STOREKEEPER": {
        "key": "STOREKEEPER",
        "label": "Store Keeper duties",
        "description": (
            "Adds Inventory, stock recording, Bar Store bin-card, and store "
            "operations capabilities as audited overrides."
        ),
        "source_role": "STOREKEEPER",
        "required_marker_capabilities": ("inventory.manage", "inventory.record"),
    },
    "STOREKEEPER_ACCOUNTANT": {
        "key": "STOREKEEPER_ACCOUNTANT",
        "label": "Storekeeper + Accountant",
        "description": (
            "Combines Store Keeper and Accountant operational capabilities "
            "without altering the account's primary role or department."
        ),
        "source_roles": ("STOREKEEPER", "ACCOUNTANT"),
        "required_marker_capabilities": (
            "inventory.manage", "inventory.record",
            "reports.financial.view", "payment.read",
        ),
    },
}


def preset_capability_codes(preset_key: str, *, target_role: str = "") -> list[str]:
    """Return active, non-sensitive capability codes granted by a duty preset."""
    from .departments import SENSITIVE_APPROVAL_CAPABILITIES
    from .models import RoleCapability, User

    preset = COMBINED_DUTY_PRESETS.get(str(preset_key or "").strip().upper())
    if not preset:
        return []
    roles = preset.get("source_roles") or (preset["source_role"],)
    codes = set(
        RoleCapability.objects.filter(role__in=roles, capability__is_active=True)
        .values_list("capability__code", flat=True)
    )
    codes -= set(SENSITIVE_APPROVAL_CAPABILITIES)
    codes = {code for code in codes if not code.startswith("rooms_inspection.")}
    if target_role == User.Role.PROCUREMENT_OFFICER:
        codes = {code for code in codes if not code.startswith("payroll.")}
    return sorted(codes)


def active_combined_duties(user: "User") -> list[dict]:
    """Identify secondary operational duties held via effective capabilities."""
    if not getattr(user, "is_authenticated", False):
        return []
    held = capability_codes_for_user(user)
    primary = str(getattr(user, "role", "") or "").upper()
    duties: list[dict] = []
    for key in ("ACCOUNTANT", "STOREKEEPER"):
        if primary == key:
            continue
        preset = COMBINED_DUTY_PRESETS[key]
        markers = preset["required_marker_capabilities"]
        if all(code in held for code in markers):
            duties.append({"key": key, "label": preset["label"]})
    return duties


def has_secondary_department_access(user: "User", target_department: str) -> bool:
    """Allow cross-department portal access ONLY when explicit capabilities exist."""
    if not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False
    target = str(target_department or "").strip().upper()
    held = capability_codes_for_user(user)
    if target in ("ACCOUNTANT", "ACCOUNTS"):
        return "reports.financial.view" in held and (
            "payment.read" in held or "expense.manage" in held
        )
    if target in ("STORE", "STORES", "STORE_KEEPER", "STORE-KEEPER", "INVENTORY", "STORES_INVENTORY"):
        return "inventory.manage" in held and "inventory.record" in held
    return False

