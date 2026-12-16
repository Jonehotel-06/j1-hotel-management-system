/* js/dashboard.js */
/* ==========================================================================
   dashboard.js — shared staff dashboard behaviours.
   Nav rendering, sidebar, role-aware menus, KPI/data rendering helpers,
   reusable list + table renderers for bookings/guests/rooms.
   ========================================================================== */

(function () {
  "use strict";

  /* --------------------------- Sidebar rendering --------------------------- */
  const NAV = [
    { group: "Overview", items: [
      { label: "Dashboard", href: "index.html", icon: "layout", view: "dashboard" },
      { label: "Approvals", href: "approvals.html", icon: "checkCircle", view: "approvals", capabilities: ["expense.approve", "payment.refund.approve", "payroll.approve", "leave.approve", "inventory.adjust.approve", "procurement.approve"] },
    ]},
    { group: "Operations", items: [
      { label: "Bookings", href: "bookings.html", icon: "calendar", view: "bookings" },
      { label: "Availability", href: "availability.html", icon: "grid", view: "availability" },
      { label: "Occupancy", href: "occupancy.html", icon: "calendar", view: "occupancy" },
      { label: "Rooms Inspection", href: "rooms-inspection.html", icon: "clipboard", view: "rooms-inspection", capabilities: ["rooms_inspection.view"] },
      { label: "Inspection Reports", href: "room-inspection-reports.html", icon: "fileText", view: "room-inspection-reports", capabilities: ["rooms_inspection.review"] },
      { label: "Check-in", href: "check-in.html", icon: "logOut", view: "check-in" },
      { label: "Check-out", href: "check-out.html", icon: "logOut", view: "check-out" },
      { label: "Missed bookings", href: "missed-bookings.html", icon: "userX", view: "missed-bookings" },
      { label: "Guests", href: "guests.html", icon: "users", view: "guests" },
      { label: "Rooms", href: "rooms.html", icon: "bed", view: "rooms" },
      { label: "POS & Room Service", href: "pos.html", icon: "utensils", view: "pos", capabilities: ["pos.order.manage", "restaurant.order.manage", "bar.order.manage", "kitchen.queue.view", "kitchen.ticket.manage"] },
      { label: "Workforce", href: "workforce.html", icon: "clock", view: "workforce", capabilities: ["staff.profile.manage", "shift.manage", "attendance.clock", "attendance.manage", "leave.request", "leave.approve", "payroll.view", "payroll.manage"] },
      { label: "Guest Requests", href: "service-requests.html", icon: "messageCircle", view: "service-requests", capabilities: ["guest_request.manage", "guest_request.assign"] },
      /* Laundry is its own page. It previously pointed at
         service-requests.html#laundry, so the sidebar showed two entries that
         opened the same page, and laundry looked like a guest request rather
         than the priced, settled service it is. */
      { label: "Laundry", href: "laundry.html", icon: "shirt", view: "laundry", capabilities: ["guest_request.manage", "guest_request.assign"] },
      /* Batch 1: event spaces (Inside Bar / Outside Bar / Hotel Compound) are
         booked and settled at Reception, so Events sits with the front-desk
         operations. The financial work reuses the existing payment/ledger
         services; the page only orchestrates. */
      { label: "Events", href: "events.html", icon: "calendar", view: "events", capabilities: ["booking.manage", "payment.capture"] },
      { label: "Amenities", href: "amenities.html", icon: "star", view: "amenities", capabilities: ["guest_amenity.issue", "guest_amenity.allocate"] },
      { label: "Mini Mart", href: "minimart.html", icon: "grid", view: "minimart", capabilities: ["guest_amenity.issue"] },
      { label: "Breakfast", href: "breakfast.html", icon: "coffee", view: "breakfast", capabilities: ["breakfast.issue"] },
      { label: "Barcode Labels", href: "barcode-labels.html", icon: "printer", view: "barcode-labels", capabilities: ["inventory.manage", "pos.order.manage"] },
      /* Task 02: menu-information printing is its OWN screen. It answers a
         different question from barcode labels ("what is on this item and what
         does it cost") and is reachable by the kitchen and service teams, who
         must not be given the stores' label workflow. */
      { label: "Menu Printing", href: "menu-print.html", icon: "fileText", view: "menu-print", capabilities: ["pos.menu.manage", "restaurant.menu.manage", "bar.menu.manage", "pos.order.manage"] },
      { label: "Housekeeping", href: "housekeeping.html", icon: "bed", view: "housekeeping", capabilities: ["housekeeping.task.manage", "housekeeping.task.assign"] },
      { label: "Maintenance", href: "maintenance.html", icon: "settings", view: "maintenance", capabilities: ["maintenance.work_order.manage", "maintenance.work_order.assign"] },
      { label: "Bar Store", href: "bar-store.html", icon: "wine", view: "bar-store", capabilities: ["bar_store.view"] },
      { label: "Inventory", href: "inventory.html", icon: "inbox", view: "inventory", capabilities: ["inventory.manage", "inventory.adjust.approve"], procurementPlacement: false },
      { label: "Procurement", href: "procurement.html", icon: "receipt", view: "procurement", capabilities: ["procurement.manage", "procurement.approve"] },
    ]},
    { group: "Finance", items: [
      { label: "Payments", href: "payments.html", icon: "creditCard", view: "payments", capabilities: ["payment.read"] },
      { label: "Receipts", href: "receipts.html", icon: "receipt", view: "receipts", capabilities: ["payment.read"] },
      { label: "Accounting", href: "accounting.html", icon: "wallet", view: "accounting", capabilities: ["reports.financial.view"] },
      { label: "Reports", href: "reports.html", icon: "barChart", view: "reports", minRole: "general_manager" },
      { label: "Inventory", href: "inventory.html", icon: "inbox", view: "inventory", capabilities: ["inventory.manage", "inventory.adjust.approve"], procurementPlacement: true },
      { label: "Payroll", href: "payroll.html", icon: "creditCard", view: "payroll", capabilities: ["payroll.view", "payroll.manage", "payroll.approve"] },
    ]},
    { group: "Content", items: [
      { label: "Facilities", href: "facilities.html", icon: "building", view: "facilities", minRole: "general_manager" },
      { label: "Gallery", href: "gallery.html", icon: "image", view: "gallery", minRole: "general_manager" },
      { label: "Offers", href: "offers.html", icon: "tag", view: "offers", minRole: "general_manager" },
    ]},
    { group: "Communication", items: [
      { label: "Enquiries", href: "enquiries.html", icon: "message", view: "enquiries" },
      // Guest reviews are private to the top role — the menu item is a UX
      // convenience only; the backend rejects every other role regardless.
      { label: "Reviews", href: "reviews.html", icon: "star", view: "reviews", role: "admin" },
      { label: "Notifications", href: "notifications.html", icon: "bell", view: "notifications" },
    ]},
    { group: "Administration", items: [
      { label: "Staffs", href: "staff.html", icon: "users", view: "staff", capabilities: ["staff.profile.manage", "staff.view"] },
      /* Batch 07: the Staff Profiles page is no longer a sidebar entry. The
         page itself is unchanged and stays routable — the registry below
         still admits its departments, and staff.html links to it (10-Tab
         Profile, disciplinary "Manage") — it is simply reached from the
         staff directory instead of the sidebar. */
      { label: "Workstations", href: "terminals.html", icon: "grid", view: "terminals", capabilities: ["terminal.manage"] },
      { label: "Audit Logs", href: "audit-logs.html", icon: "fileText", view: "audit-logs", role: "admin" },
      { label: "Settings", href: "settings.html", icon: "settings", view: "settings", role: "admin" },
    ]},
  ];

  /* ========================================================================
     PAGE ACCESS REGISTRY — who is allowed to open which staff page.

     A link is a promise: "this screen is yours to work on". Before this table
     existed, most sidebar entries carried no gate at all, so a housekeeper,
     chef, security officer or storekeeper was shown Bookings, Check-out,
     Guests, Payments, Accounting and the dashboard quick actions — every one of
     which bounces them to /403.html because its own JONE.dashboard.boot(...)
     gate refuses them. Departments must only ever see their own department's
     screens, so every navigation surface (sidebar, bottom bar, quick actions,
     in-page links) now resolves that promise through canOpenPage(href), which
     reads THIS table.

     `roles` are exact operational roles (see Auth.hasAnyRole — there is no
     implicit hierarchy between departments). Each list is the page's own gate:
     tests-js/test-department-page-access.js parses every dashboard page's
     JONE.dashboard.boot(...) call and fails if this table and the pages ever
     drift apart in either direction, so neither half can quietly widen.

     `everyone: true` marks a personal surface that belongs to every staff
     member whatever their department (their own notifications, their own
     profile) and is server-authorized by authentication alone.

     `public: true` marks a link out of the shell into the public site (sign in,
     published policies): it belongs to nobody and is open to anybody.

     The NAV / BOTTOM_NAV menu items below deliberately carry NO role lists of
     their own: this table is the single department rule, so a menu entry can
     never disagree with the page it points at. Capability and rank clauses that
     do remain on an item only ever NARROW what this table allows.
     ======================================================================== */
  const FRONT_DESK = ["receptionist", "general_manager", "admin"];
  const MANAGEMENT = ["general_manager", "admin"];
  const ADMIN_ONLY = ["admin"];
  const FRONT_OF_HOUSE = ["admin", "general_manager", "receptionist"];
  const FINANCE = ["admin", "general_manager", "receptionist", "accountant"];
  const SERVICE_DEPARTMENTS = ["admin", "general_manager", "receptionist",
    "housekeeping", "porter", "waiter", "security"];
  /* Laundry is a priced guest service with its own page, not a Restaurants
     feature. Waiters/Waitresses keep Guest Requests and POS, while Laundry
     serves Front Desk, Housekeepers, Porters, and Security. */
  const LAUNDRY_DEPARTMENTS = ["admin", "general_manager", "receptionist",
    "housekeeping", "porter", "security"];

  const PAGE_ACCESS = {
    /* Personal surfaces — every signed-in staff member. */
    "notifications.html": { everyone: true },
    "notification-details.html": { everyone: true },
    "profile.html": { everyone: true },

    /* Front desk / management shell. */
    "403.html": { roles: FRONT_DESK },
    "index.html": { roles: FRONT_DESK },
    "bookings.html": { roles: FRONT_DESK },
    "booking-details.html": { roles: FRONT_DESK },
    "availability.html": { roles: FRONT_DESK },
    "occupancy.html": { roles: ["admin", "general_manager", "receptionist"] },
    "rooms-inspection.html": { capabilities: ["rooms_inspection.view"] },
    "room-inspection-reports.html": { capabilities: ["rooms_inspection.review"] },
    "check-in.html": { roles: FRONT_DESK },
    "check-out.html": { roles: FRONT_DESK },
    "missed-bookings.html": { roles: FRONT_DESK },
    "guests.html": { roles: FRONT_DESK },
    "rooms.html": { roles: FRONT_DESK },
    "room-details.html": { roles: FRONT_DESK },
    "enquiries.html": { roles: FRONT_DESK },

    /* Money — a department sees its own front door, never somebody else's. */
    "payments.html": { roles: FINANCE, allowCapabilities: ["payment.read"] },
    "receipts.html": { roles: FINANCE, allowCapabilities: ["payment.read"] },
    "receipt-details.html": { roles: FINANCE, allowCapabilities: ["payment.read"] },
    "accounting.html": { roles: ["admin", "general_manager", "accountant"], allowCapabilities: ["reports.financial.view"] },
    "accounting-ledger.html": { roles: ["admin", "general_manager", "accountant"], allowCapabilities: ["reports.financial.view"] },
    "payroll.html": { roles: ["admin", "general_manager", "accountant"], allowCapabilities: ["payroll.view", "payroll.manage", "payroll.approve"] },
    "reports.html": { roles: MANAGEMENT },
    "approvals.html": { roles: ["admin", "general_manager", "accountant",
      "procurement_officer", "storekeeper", "receptionist"] },

    /* Guest services. */
    /* Guest amenities and complementary breakfast were added without a row
       here, so canOpenPage() failed closed for EVERY role and the two sidebar
       entries they added could never appear — the pages were reachable only by
       typing the URL. The lists are the roles the server's capability matrix
       actually grants: guest_amenity.issue / breakfast.issue to the front desk
       and the management tier, guest_amenity.allocate to the store keeper. */
    "events.html": { roles: ["admin", "general_manager", "receptionist"] },
    "amenities.html": { roles: ["admin", "general_manager", "receptionist", "storekeeper"] },
    "minimart.html": { roles: ["admin", "general_manager", "receptionist"] },
    "breakfast.html": { roles: ["admin", "general_manager", "receptionist"] },
    "service-requests.html": { roles: SERVICE_DEPARTMENTS },
    "laundry.html": { roles: LAUNDRY_DEPARTMENTS },
    "housekeeping.html": { roles: ["admin", "general_manager", "receptionist", "housekeeping"] },
    "maintenance.html": { roles: ["admin", "general_manager", "receptionist", "housekeeping"] },
    "pos.html": { roles: ["admin", "general_manager", "waiter", "chef", "kitchen_assistant"] },
    "barcode-labels.html": { roles: ["admin", "general_manager", "storekeeper", "waiter"] },
    /* Task 02: printing MENU INFORMATION is a menu/service task, deliberately
       separate from the stores-facing barcode label screen. */
    "menu-print.html": { roles: ["admin", "general_manager", "waiter", "chef", "kitchen_assistant"] },
    "service-qr.html": { roles: MANAGEMENT },

    /* Stores and procurement. */
    /* Bar Store daily stock account (bin card): the bar floor keeps the card,
       the store keeps custody, management authorises — matching the server's
       bar_store.view / bar_store.operate / bar_store.adjust.approve grants. */
    "bar-store.html": { roles: ["admin", "general_manager", "storekeeper", "procurement_officer", "waiter"], allowCapabilities: ["bar_store.view"] },
    "inventory.html": { roles: ["admin", "general_manager", "storekeeper", "procurement_officer"], allowCapabilities: ["inventory.manage", "inventory.adjust.approve"] },
    "procurement.html": { roles: ["admin", "general_manager", "storekeeper", "procurement_officer"], allowCapabilities: ["procurement.manage", "procurement.approve"] },

    /* People. */
    "workforce.html": { roles: ["admin", "general_manager", "accountant",
      "procurement_officer", "chef", "kitchen_assistant", "waiter", "porter",
      "receptionist", "housekeeping", "storekeeper", "security",
      /* Additive departments: Supervisor and Laundry staff clock in and read
         their own roster here. Department membership grants no extra rights —
         Supervisor never becomes an administrator by being on this list. */
      "supervisor", "laundry"] },
    "staff.html": { roles: ["admin", "general_manager"] },
    "staff-profile.html": { roles: ["admin", "general_manager", "procurement_officer"] },

    /* Content, communication and administration. */
    "facilities.html": { roles: MANAGEMENT },
    "gallery.html": { roles: MANAGEMENT },
    "offers.html": { roles: MANAGEMENT },
    "reviews.html": { roles: ADMIN_ONLY },
    "terminals.html": { roles: MANAGEMENT },
    "audit-logs.html": { roles: ADMIN_ONLY },
    "audit-log-details.html": { roles: ADMIN_ONLY },
    "settings.html": { roles: ADMIN_ONLY },

    /* Exit links out of the dashboard shell into the public site (the 403
       page's "Sign out" and the settings page's public policies link). These
       belong to no department: they carry no staff data and are readable by
       anyone, including a signed-out visitor. */
    "login.html": { public: true },
    "policies.html": { public: true },
  };

  /* Resolve a page (bare file name, href or path) to its access rule. */
  function pageAccessFor(href) {
    const name = String(href || "").split("#")[0].split("?")[0].split("/").pop();
    return Object.prototype.hasOwnProperty.call(PAGE_ACCESS, name) ? PAGE_ACCESS[name] : null;
  }

  /* May the signed-in user open this page? Unknown pages fail CLOSED: a screen
     that has not been classified here cannot be linked to from anywhere. */
  function canOpenPage(href) {
    const auth = window.Auth;
    if (!auth || typeof auth.hasAnyRole !== "function") return false;
    const rule = pageAccessFor(href);
    if (!rule) return false;
    /* A public site page is open by definition — hiding "Sign out" from a
       staff member whose department is refused elsewhere would be absurd. */
    if (rule.public) return true;
    if (Array.isArray(rule.capabilities)) {
      return typeof auth.hasAnyCapability === "function" && auth.hasAnyCapability(rule.capabilities);
    }
    if (Array.isArray(rule.allowCapabilities) && auth.state && auth.state.capabilitiesLoaded &&
        typeof auth.hasAnyCapability === "function" && auth.hasAnyCapability(rule.allowCapabilities)) {
      return true;
    }
    const roles = rule.everyone ? (auth.OPERATIONAL_ROLES || []) : (rule.roles || []);
    return roles.length > 0 && auth.hasAnyRole(roles);
  }

  function navItemAllowed(it) {
    const auth = window.Auth;
    if (!auth) return false;
    if (it.procurementPlacement !== undefined &&
        (auth.state && auth.state.role === "procurement_officer") !== it.procurementPlacement) return false;
    /* The entry's own gate AND the target page's gate. A menu entry must never
       point a department at a page that will refuse it. */
    if (!canOpenPage(it.href)) return false;
    /* The access registry remains the page/audience gate. Once the signed-in
       capability snapshot is loaded, an entry that declares capabilities is
       hidden when the user has none of them; backend endpoints still enforce
       every action independently. */
    if (Array.isArray(it.capabilities) && auth.state && auth.state.capabilitiesLoaded &&
        typeof auth.hasAnyCapability === "function" && !auth.hasAnyCapability(it.capabilities)) return false;
    if (it.role && !(auth.hasRole && auth.hasRole(it.role))) return false;
    if (it.minRole && !(auth.hasRole && auth.hasRole(it.minRole))) return false;
    if (it.roles && !(auth.hasAnyRole && auth.hasAnyRole(it.roles))) return false;
    return true;
  }

  /* ========================================================================
     SIDEBAR SNAPSHOT — the menu must not rebuild on every page click.

     The sidebar is rendered by JavaScript, so navigating between pages used to
     look like the menu "reloading": it painted empty, painted once from the
     role fallback while the capability read was still in flight (which could
     show a limited account links that read removes a moment later), then
     painted AGAIN once capabilities landed.

     Fix, in three parts:

       1. the rendered menu is cached per ROLE in sessionStorage;
       2. a tiny inline script placed directly after <nav data-dash-nav> (in
          every dashboard page) paints that cache during HTML parsing, so the
          menu is on screen with the rest of the page and nothing shifts;
       3. the cache is painted only when the role it was rendered for matches
          the role in this browser's stored session — a mismatch, a signed-out
          browser or a missing cache leaves the menu EMPTY (fail closed), never
          unfiltered.

     The live render still runs on every page load: when it produces exactly
     what is already painted it writes nothing (no flicker), and when the
     server's capabilities have changed it replaces the menu once.
     ======================================================================== */
  const NAV_SNAPSHOT_KEY = "jone.dash.nav";

  function navSnapshotRole() {
    try {
      const raw = window.localStorage ? window.localStorage.getItem("jone.auth") : null;
      if (!raw) return null;
      const parsed = JSON.parse(raw) || {};
      const user = parsed.user || parsed;
      const role = (user && user.role) || parsed.role || null;
      return role ? String(role).toLowerCase() : null;
    } catch (_) { return null; }
  }

  function readNavSnapshot() {
    try {
      const raw = window.sessionStorage ? window.sessionStorage.getItem(NAV_SNAPSHOT_KEY) : null;
      if (!raw) return null;
      const snap = JSON.parse(raw);
      if (!snap || typeof snap.html !== "string" || !snap.html) return null;
      /* Fail closed: a snapshot rendered for another role is never shown. */
      if (!snap.role || snap.role !== navSnapshotRole()) return null;
      return snap;
    } catch (_) { return null; }
  }

  function writeNavSnapshot(role, html) {
    try {
      if (!window.sessionStorage) return;
      if (!role || !html) { window.sessionStorage.removeItem(NAV_SNAPSHOT_KEY); return; }
      window.sessionStorage.setItem(NAV_SNAPSHOT_KEY, JSON.stringify({ role: role, html: html, at: Date.now() }));
    } catch (_) { /* private mode / quota: the menu still renders, just later */ }
  }

  /* Re-exported for the inline pre-paint script and for tests. */
  function paintNavSnapshot(container) {
    const nav = container || document.querySelector("[data-dash-nav]");
    if (!nav) return false;
    const snap = readNavSnapshot();
    if (!snap) return false;
    nav.innerHTML = snap.html;
    const here = location.pathname.split("/").pop() || "index.html";
    nav.querySelectorAll("a.dash-nav-item").forEach((a) => {
      a.classList.remove("is-active");
      a.removeAttribute("aria-current");
      const href = (a.getAttribute("href") || "").split("?")[0].split("#")[0];
      if (href === here) { a.classList.add("is-active"); a.setAttribute("aria-current", "page"); }
    });
    if (window.JONE && JONE.icons && typeof JONE.icons.inject === "function") JONE.icons.inject(nav);
    nav.setAttribute("data-nav-snapshot", "1");
    return true;
  }

  function renderSidebar(containerSel) {
    const container = document.querySelector(containerSel);
    if (!container) return;
    const current = location.pathname;
    let html = "";
    NAV.forEach((g) => {
      const items = g.items.filter(navItemAllowed);
      if (!items.length) return;
      html += '<div class="dash-nav-group"><div class="dash-nav-label">' + JONE.esc(g.group).toUpperCase() + '</div>';
      items.forEach((it) => {
        let cls = "dash-nav-item";
        const active = current.endsWith("/" + it.href);
        if (active) cls += " is-active";
        const badge = it.view === "notifications"
          ? '<span class="count notif-count" data-notif-badge hidden></span>'
          : it.view === "approvals"
            ? '<span class="count approvals-count" data-approvals-badge hidden></span>' : "";
        html += '<a class="' + cls + '" href="' + it.href + '"' +
          (active ? ' aria-current="page"' : "") +
          ' data-base-label="' + JONE.esc(it.label) + '">' +
          '<span data-icon="' + it.icon + '"></span>' + JONE.esc(it.label) + badge + "</a>";
      });
      html += "</div>";
    });
    /* Nothing to do when the menu already on screen IS this menu — that is
       what stops the sidebar visibly reloading on every navigation. */
    const painted = container.getAttribute("data-nav-html");
    writeNavSnapshot(navSnapshotRole(), html);
    if (painted === html) {
      const here = current.split("/").pop() || "index.html";
      container.querySelectorAll("a.dash-nav-item").forEach((a) => {
        const href = (a.getAttribute("href") || "").split("?")[0].split("#")[0];
        const on = href === here;
        a.classList.toggle("is-active", on);
        if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
      });
      container.removeAttribute("data-nav-snapshot");
      container.setAttribute("data-nav-html", html);
      return;
    }
    container.innerHTML = html;
    container.removeAttribute("data-nav-snapshot");
    container.setAttribute("data-nav-html", html);
    JONE.icons.inject(container);
  }

  /* A first visit has no snapshot: show quiet placeholder bars instead of an
     empty column while the role's menu is decided, so nothing can be shown
     that the reader is not entitled to. */
  function navSkeleton(containerSel) {
    const c = document.querySelector(containerSel);
    if (!c || c.getAttribute("data-nav-html") || c.children.length) return;
    let html = "";
    for (let i = 0; i < 4; i++) html += '<div class="dash-nav-skeleton" aria-hidden="true"></div>';
    c.innerHTML = '<div class="dash-nav-group" role="status" aria-label="Loading navigation">' + html + "</div>";
  }

  /* ------------------------- Role / user header ---------------------------- */
  function renderUser(containerSel) {
    const c = document.querySelector(containerSel);
    if (!c) return;
    const user = (window.Auth && window.Auth.state && window.Auth.state.user) || {};
    const name = user.full_name || user.name || user.username || user.email || "Staff";
    const roleRaw = String(user.role || "staff").toLowerCase().replace(/_/g, " ");
    const role = roleRaw.charAt(0).toUpperCase() + roleRaw.slice(1);
    /* The identity block is the caller's OWN profile link. Sign-out stays a
       separate control, so the two can never be confused or swallowed. */
    c.innerHTML =
      '<a class="dash-user-link" href="profile.html" aria-label="Open my profile (' + JONE.esc(name) + ')">' +
        (user.profile_image_url
          ? '<img class="dash-avatar" src="' + JONE.esc(user.profile_image_url) + '" alt="" loading="lazy" onerror="this.style.display=\'none\';this.nextElementSibling.style.display=\'inline-flex\';">' : '') +
        '<div class="dash-avatar"' + (user.profile_image_url ? ' style="display:none;"' : '') + '>' + JONE.esc(JONE.initials(name)) + "</div>" +
        '<div class="dash-user-copy"><div class="dash-user-name">' + JONE.esc(name) + '</div><div class="dash-user-role">' + JONE.esc(role) + "</div></div>" +
      "</a>";
  }

  /* ------------------------------- Sidebar toggle --------------------------
     THE single dashboard drawer initialization path (spec §3). Idempotent:
     calling it twice never attaches duplicate listeners, so the hamburger
     can never double-toggle. Listeners are delegated on document so they
     survive the icon injector rewriting the toggle button's children, and the
     backdrop element is created here if the page shell didn't include one. */
  let sidebarWired = false;
  /* Sticky topbar elevation.
     IMPORTANT: the dashboard scrolls inside .dash-main (the .dash grid is
     height:100dvh + overflow:hidden), so a window scroll listener would never
     fire here. We observe the real scroll container instead, and fall back to
     the window for any page that is not inside the dashboard shell. */
  let topbarWired = false;
  function setupStickyTopbar() {
    if (topbarWired) return;
    const topbar = document.querySelector(".dash-topbar");
    if (!topbar) return;
    topbarWired = true;

    const scroller = document.querySelector(".dash-main");
    const readTop = () => (scroller ? scroller.scrollTop : window.scrollY);

    const apply = () => topbar.classList.toggle("scrolled", readTop() > 4);
    const onScroll = JONE.throttle(apply, 80);

    (scroller || window).addEventListener("scroll", onScroll, { passive: true });
    apply();   // correct state on load (e.g. restored scroll position)
  }

  function setupSidebar() {
    const sidebar = document.querySelector(".dash-sidebar");
    if (!sidebar) return;

    let backdrop = document.querySelector(".dash-sidebar-backdrop");
    if (!backdrop) {
      backdrop = document.createElement("div");
      backdrop.className = "dash-sidebar-backdrop";
      backdrop.setAttribute("aria-hidden", "true");
      document.body.appendChild(backdrop);
    }
    const toggleBtn = () => document.querySelector(".dash-menu-toggle");
    const t0 = toggleBtn();
    if (t0) {
      t0.setAttribute("aria-expanded", "false");
      t0.setAttribute("aria-controls", "dash-sidebar");
      if (!t0.getAttribute("aria-label")) t0.setAttribute("aria-label", "Open menu");
    }
    if (!sidebar.id) sidebar.id = "dash-sidebar";

    // Desktop collapse control + persisted state (independent of the mobile
    // drawer; styled desktop-only so mobile is never affected by it).
    setupSidebarCollapse();

    if (sidebarWired) return;   // never attach the document listeners twice
    sidebarWired = true;

    function setOpen(open) {
      const bd = document.querySelector(".dash-sidebar-backdrop") || backdrop;
      sidebar.classList.toggle("open", open);
      bd.classList.toggle("open", open);
      document.body.classList.toggle("drawer-open", open);
      const t = toggleBtn();
      if (t) {
        t.setAttribute("aria-expanded", open ? "true" : "false");
        t.setAttribute("aria-label", open ? "Close menu" : "Open menu");
      }
      if (open) {
        const first = sidebar.querySelector("a, button");
        if (first) { try { first.focus({ preventScroll: true }); } catch (_) { first.focus(); } }
      } else if (t && document.activeElement && sidebar.contains(document.activeElement)) {
        try { t.focus({ preventScroll: true }); } catch (_) { t.focus(); }
      }
    }
    const isOpen = () => sidebar.classList.contains("open");

    document.addEventListener("click", (e) => {
      if (e.target.closest(".dash-menu-toggle")) {
        e.preventDefault();
        setOpen(!isOpen());
        return;
      }
      // Tap backdrop or a nav link closes the drawer.
      if (e.target.closest(".dash-sidebar-backdrop") || e.target.closest(".dash-sidebar a")) {
        if (isOpen()) setOpen(false);
      }
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && isOpen()) setOpen(false);
    });
  }

  /* ===================== Desktop sidebar collapse =========================
     The ONLY desktop collapse manager — deliberately separate from the
     mobile drawer state in setupSidebar() (.open). Two independent states:

       desktop  body[data-sidebar="expanded"|"collapsed"]  (CSS min-width:1025px)
       mobile   sidebar.open + backdrop                     (CSS max-width:1024px)

     The collapsed styling is fully gated behind the desktop breakpoint, so a
     saved "collapsed" preference can NEVER affect the mobile drawer. The
     preference is a plain UI key — it never touches auth/booking storage. */
  const SIDEBAR_PREF_KEY = "jone.dashboard.sidebar";

  function sidebarPref() {
    const v = JONE.storage.get(SIDEBAR_PREF_KEY, null);
    return v === "collapsed" ? "collapsed" : "expanded";
  }

  function paintSidebarCollapse(state) {
    const collapsed = state === "collapsed";
    document.body.setAttribute("data-sidebar", collapsed ? "collapsed" : "expanded");
    const btn = document.querySelector("[data-sidebar-collapse]");
    if (btn) {
      btn.setAttribute("aria-expanded", collapsed ? "false" : "true");
      const label = collapsed ? "Expand sidebar" : "Collapse sidebar";
      btn.setAttribute("aria-label", label);
      btn.setAttribute("title", label);
      btn.innerHTML = '<span data-icon="' + (collapsed ? "chevronRight" : "chevronLeft") + '" data-size="18"></span>';
      JONE.icons.inject(btn);
    }
  }

  let collapseWired = false;
  function setupSidebarCollapse() {
    const sidebar = document.querySelector(".dash-sidebar");
    if (!sidebar) return;

    // Wrap the "Sign out" text once so collapsed CSS can show the icon alone;
    // the accessible name stays complete either way.
    const logout = sidebar.querySelector("[data-logout]");
    if (logout && !logout.querySelector(".dash-logout-label")) {
      const label = document.createElement("span");
      label.className = "dash-logout-label";
      [...logout.childNodes].forEach((n) => {
        if (n.nodeType === 3 && n.textContent.trim()) label.appendChild(n);
      });
      if (label.textContent.trim()) {
        label.textContent = label.textContent.trim();
        logout.appendChild(label);
      }
      if (!logout.getAttribute("aria-label")) {
        logout.setAttribute("aria-label", logout.textContent.replace(/\s+/g, " ").trim() || "Sign out");
      }
    }

    // One shared control for every dashboard page — injected here so the
    // checked-in shells never duplicate it. Hidden on mobile by CSS.
    if (!sidebar.querySelector("[data-sidebar-collapse]")) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "dash-sidebar-collapse";
      btn.setAttribute("data-sidebar-collapse", "");
      btn.setAttribute("aria-expanded", "true");
      btn.setAttribute("aria-label", "Collapse sidebar");
      btn.setAttribute("aria-controls", "dash-sidebar");
      btn.innerHTML = '<span data-icon="chevronLeft" data-size="18"></span>';
      // Sits top-right of the brand/logo header, opposite the wordmark.
      const brand = sidebar.querySelector(".dash-sidebar-brand");
      if (brand) {
        brand.appendChild(btn);
      } else {
        const footer = sidebar.querySelector(".dash-sidebar-footer");
        sidebar.insertBefore(btn, footer || null);
      }
      JONE.icons.inject(btn);
    }

    paintSidebarCollapse(sidebarPref());

    if (collapseWired) return;  // one delegated listener, never duplicated
    collapseWired = true;
    document.addEventListener("click", (e) => {
      const t = e.target.closest("[data-sidebar-collapse]");
      if (!t) return;
      e.preventDefault();
      const next = sidebarPref() === "collapsed" ? "expanded" : "collapsed";
      JONE.storage.set(SIDEBAR_PREF_KEY, next);
      paintSidebarCollapse(next);
    });
  }

  /* ---------------------- Unread notification badge -----------------------
     One centralized refresh path (spec §21): a single request per page load
     (plus explicit refreshes after read/mark-all actions), fanned out to
     every badge target — sidebar item, bottom-nav item, topbar control. */
  /* Approvals badge: how many decisions are waiting for this user. The
     backend only counts queues the caller may decide, so the number is
     always personal. Failures are silent — the badge is a convenience. */
  let approvalsBadgeInflight = null;
  function refreshApprovalsBadge() {
    if (!document.querySelector("[data-approvals-badge]") || !window.API || !window.APP_CONFIG) return;
    const endpoint = (window.APP_CONFIG.API_ENDPOINTS || {}).reportsApprovals;
    if (!endpoint || approvalsBadgeInflight) return;
    approvalsBadgeInflight = window.API.get(endpoint).then((res) => {
      const total = Number((res && res.data && res.data.total_pending) || 0);
      // Query at paint time: the sidebar re-renders once capabilities load,
      // and painting into the replaced nodes would lose the count.
      document.querySelectorAll("[data-approvals-badge]").forEach((badge) => {
        badge.textContent = total > 99 ? "99+" : String(total);
        badge.hidden = total <= 0;
      });
    }).catch(() => { /* badge is a convenience; the Approvals page is the source of truth */ })
      .finally(() => { approvalsBadgeInflight = null; });
  }

  const notifBadge = (() => {
    let lastCount = null;
    let inflight = null;

    /* Mirror the unread count onto the installed app icon (Badging API).
       Feature-detected and failure-tolerant: unsupported browsers (all of
       iOS Safari, Firefox) simply keep the in-page badge.
       LIMITATION: this only runs while the app is open. Badging a CLOSED app
       needs a push subscription + service-worker push handler, which this
       project deliberately does not run. */
    function paintAppBadge(count) {
      try {
        if (count > 0 && typeof navigator.setAppBadge === "function") {
          navigator.setAppBadge(count).catch(() => {});
        } else if (typeof navigator.clearAppBadge === "function") {
          navigator.clearAppBadge().catch(() => {});
        }
      } catch (_) { /* never let badging break the dashboard */ }
    }

    function clearAppBadge() { paintAppBadge(0); }

    function paint(count) {
      lastCount = count;
      paintAppBadge(count);
      const label = count > 99 ? "99+" : String(count);
      document.querySelectorAll("[data-notif-badge]").forEach((el) => {
        el.textContent = label;
        el.hidden = !(count > 0);
        const host = el.closest("a, button");
        if (host) {
          const base = host.getAttribute("data-base-label") || "Notifications";
          host.setAttribute("aria-label", count > 0 ? base + " (" + count + " unread)" : base);
        }
      });
    }

    async function refresh(force) {
      if (!window.Auth || !window.Auth.isAuthenticated()) return 0;
      if (inflight && !force) return inflight;   // de-duplicate concurrent callers
      inflight = (async () => {
        try {
          const res = await window.API.getUnreadCount();
          const count = (res.data && Number(res.data.unread_count)) || 0;
          paint(count);
          return count;
        } catch (_) {
          return lastCount || 0;   // keep last honest value; no retry storm
        } finally {
          inflight = null;
        }
      })();
      return inflight;
    }

    // Pages that already know the fresh value (notifications page) push it
    // here instead of causing another request.
    function set(count) { paint(Math.max(0, Number(count) || 0)); }

    return { refresh, set, get: () => lastCount, paintAppBadge, clearAppBadge };
  })();

  /* -------------------------- Mobile bottom nav ---------------------------
     Fixed bottom navigation for phones (spec §8). Settings is appended ONLY
     for admins — role comes from the authenticated profile and the backend
     enforces authorization regardless. */
  /* The bottom bar is the same promise as the sidebar: each entry is filtered
     through navItemAllowed, which requires the access registry to admit this
     department to the target page. No entry carries its own role list. */
  const BOTTOM_NAV = [
    { label: "Dashboard", href: "index.html", icon: "layout" },
    { label: "Bookings", href: "bookings.html", icon: "calendar" },
    { label: "Availability", href: "availability.html", icon: "grid" },
    { label: "Notifications", href: "notifications.html", icon: "bell", badge: true },
    { label: "Settings", href: "settings.html", icon: "settings", role: "admin" },
  ];;

  /* Topbar bell with unread badge — same centralized badge fan-out. */
  function renderTopbarBell() {
    const right = document.querySelector(".dash-topbar-right");
    if (!right || right.querySelector("[data-topbar-bell]")) return;
    const a = document.createElement("a");
    a.href = "notifications.html";
    a.className = "btn-icon btn-ghost dash-topbar-bell";
    a.setAttribute("data-topbar-bell", "");
    a.setAttribute("data-base-label", "Notifications");
    a.setAttribute("aria-label", "Notifications");
    a.innerHTML = '<span data-icon="bell" data-size="19"></span><span class="notif-count" data-notif-badge hidden></span>';
    right.insertBefore(a, right.firstChild);
    JONE.icons.inject(a);
  }

  function renderBottomNav() {
    if (document.querySelector(".dash-bottom-nav")) return;   // once per page
    const page = (location.pathname.split("/").pop() || "index.html");
    const items = BOTTOM_NAV.filter(navItemAllowed);
    const nav = document.createElement("nav");
    nav.className = "dash-bottom-nav";
    nav.setAttribute("aria-label", "Dashboard quick navigation");
    nav.innerHTML = items.map((it) => {
      const active = page === it.href;
      return '<a class="dash-bottom-item' + (active ? " is-active" : "") + '" href="' + it.href + '"' +
        (active ? ' aria-current="page"' : "") +
        ' data-base-label="' + JONE.esc(it.label) + '" aria-label="' + JONE.esc(it.label) + '">' +
        '<span class="dash-bottom-icon"><span data-icon="' + it.icon + '" data-size="22"></span>' +
        (it.badge ? '<span class="notif-count" data-notif-badge hidden></span>' : "") +
        '</span><span class="dash-bottom-label">' + JONE.esc(it.label) + "</span></a>";
    }).join("");
    document.body.appendChild(nav);
    document.body.classList.add("has-bottom-nav");
    JONE.icons.inject(nav);
  }

  /* ------------------------ Data-state renderers -------------------------- */
  // Central loading / empty / error states so dashboard pages never show fake
  // records or blank space. States only appear for genuine API outcomes.
  // Detect whether a target is a table/tbody (row-based) or a generic container.
  function isTable(el) {
    return el && (el.tagName === "TBODY" || el.tagName === "TABLE" || el.tagName === "TR");
  }
  function stateBody(icon, title, msg, extra) {
    const ic = icon ? '<span data-icon="' + JONE.esc(icon) + '" data-size="42"></span>' : '';
    const m = msg ? '<p>' + JONE.esc(msg) + '</p>' : '';
    /* h2 keeps the empty state one level below the page/panel heading that is
       already on screen; the .h3 class preserves the previous visual size.
       An h3 here skipped a level whenever the surrounding panel had no h2
       (audit N11, heading-order). */
    return '<div class="empty-state">' + ic + '<h2 class="h3">' + JONE.esc(title) + '</h2>' + m + (extra || '') + '</div>';
  }

  function genericSkeleton() {
    return '<div class="loading-skeleton" role="status" aria-live="polite">' +
      '<span class="visually-hidden">Loading</span>' +
      '<div class="loading-skeleton-lines" aria-hidden="true">' +
        '<span class="skeleton skeleton-line loading-skeleton-line-wide"></span>' +
        '<span class="skeleton skeleton-line loading-skeleton-line-mid"></span>' +
        '<span class="skeleton skeleton-line loading-skeleton-line-short"></span>' +
      '</div>' +
    '</div>';
  }

  function tableSkeleton(colspan) {
    const widths = ["88%", "66%", "78%", "52%", "70%", "60%", "82%", "48%"];
    let rows = '<tr class="visually-hidden"><td colspan="' + colspan + '" role="status" aria-live="polite">Loading</td></tr>';
    for (let row = 0; row < 3; row += 1) {
      rows += '<tr class="table-skeleton-row" aria-hidden="true">';
      for (let col = 0; col < colspan; col += 1) {
        rows += '<td><span class="skeleton skeleton-line" style="width:' + widths[(row + col) % widths.length] + '"></span></td>';
      }
      rows += '</tr>';
    }
    return rows;
  }

  const DATA = {
    apiBaseConfigured() {
      return !!(window.APP_CONFIG && window.APP_CONFIG.API_BASE_URL);
    },
    // Real column count from the table's own header, so loading/empty/error
    // rows always span the full width regardless of the table layout.
    /* Payload -> array of records.
       Paginated contract endpoints hand back `data: [...]` (already an array),
       while a few named-key endpoints hand back `{results: [...]}`. Reading
       `.results` first discarded the paginated array and rendered an empty
       table for data that had in fact loaded. */
    rows(payload) {
      if (Array.isArray(payload)) return payload;
      if (payload && Array.isArray(payload.results)) return payload.results;
      if (payload && Array.isArray(payload.items)) return payload.items;
      if (payload && Array.isArray(payload.data)) return payload.data;
      return [];
    },
    colCount(el) {
      const table = el && el.closest ? el.closest("table") : null;
      const headRow = table && table.querySelector("thead tr");
      const n = headRow ? headRow.children.length : 0;
      return n || 8;
    },
    loading(el, kind = "table") {
      if (!el) return;
      const tbl = isTable(el);
      // Skeletons preserve the destination layout while data is in flight;
      // errors and empty responses below replace them with honest, retryable
      // states. ``kind`` stays accepted for existing dashboard callers.
      el.innerHTML = tbl ? tableSkeleton(DATA.colCount(el)) : genericSkeleton(kind);
    },
    empty(el, icon, title, msg, colspan) {
      if (!el) return;
      const tbl = isTable(el);
      el.innerHTML = tbl
        ? '<tr><td colspan="' + (colspan || DATA.colCount(el)) + '">' + stateBody(icon, title, msg) + '</td></tr>'
        : stateBody(icon, title, msg);
      if (icon || title) JONE.icons.inject(el);
    },
    error(el, title, msg, colspan, showRetry = true, onRetry = null) {
      if (!el) return;
      const retry = showRetry ? '<button class="btn btn-sm btn-outline" type="button" data-retry style="margin-top:0.75rem;">Try again</button>' : '';
      const tbl = isTable(el);
      el.innerHTML = tbl
        ? '<tr><td colspan="' + (colspan || DATA.colCount(el)) + '">' + stateBody("alertTriangle", title, msg, retry) + '</td></tr>'
        : stateBody("alertTriangle", title, msg, retry);
      if (showRetry) {
        const btn = el.querySelector("[data-retry]");
        if (btn) btn.addEventListener("click", () => {
          if (typeof onRetry === "function") onRetry();
          else location.reload();
        });
      }
    },
    // Wrap a list target: show loading, then either rows / empty / error.
    async loadList(container, cells, opts) {
      const { icon, emptyTitle, emptyMsg, errorTitle, errorMsg, loadFn, mapRow, colspan } = opts;
      DATA.loading(container, "table");
      try {
        const res = await loadFn();
        const list = DATA.rows(res);
        if (!list.length) {
          DATA.empty(container, icon, emptyTitle, emptyMsg, colspan || cells);
          return [];
        }
        container.innerHTML = list.map(mapRow).join("");
        JONE.icons.inject(container);
        return list;
      } catch (err) {
        DATA.error(container, errorTitle || "We couldn't load this data.", (err && err.message) || errorMsg || "", colspan || cells);
        return null;
      }
    }
  };

  /* ======================================================================
     REUSABLE SERVER-SIDE PAGINATION
     Exactly ONE pager for every dashboard list. A page calls
       JONE.dashboard.renderPagination(container, meta, { onPage })
     after each API load; the control renders only the UI and reports the
     requested page back through onPage — the page then re-requests the same
     endpoint with the new `page` (the database paginates, never the browser).

       meta — the envelope pagination block
              { count, page, page_size, total_pages, next, previous }
              (res.pagination) or the normalizeList() result
              ({ pageSize, totalPages, … }).

     idempotent: re-render freely after each load; the click listener is
     delegated and attached exactly once per container.
     ====================================================================== */

  /* The rows-per-page every dashboard list requests. Single source of truth:
     APP_CONFIG.PAGE_SIZE, which matches the backend's default page size. */
  function pageSize() {
    const configured = parseInt(
      (window.APP_CONFIG && window.APP_CONFIG.PAGE_SIZE) || 10, 10
    );
    return configured > 0 ? configured : 10;
  }

  /* Accepts either pagination shape and derives anything missing. */
  function pagerMeta(meta) {
    if (!meta || typeof meta !== "object") return null;
    const page = Math.max(1, parseInt(meta.page, 10) || 1);
    const size = Math.max(
      1, parseInt(meta.page_size != null ? meta.page_size : meta.pageSize, 10) || pageSize()
    );
    let totalPages = meta.total_pages != null ? meta.total_pages : meta.totalPages;
    totalPages = totalPages == null ? null : Math.max(1, parseInt(totalPages, 10) || 1);
    const count = meta.count != null && !isNaN(parseInt(meta.count, 10))
      ? Math.max(0, parseInt(meta.count, 10)) : null;
    if (totalPages == null && count != null) totalPages = Math.max(1, Math.ceil(count / size));
    if (totalPages == null) totalPages = page;
    return { page: Math.min(page, totalPages), pageSize: size, totalPages, count };
  }

  /* Compact numbered window: page ±1 plus both ends, nulls = ellipses. */
  function pagerPageNumbers(page, totalPages) {
    if (totalPages <= 7) return Array.from({ length: totalPages }, (_, i) => i + 1);
    const seq = [1, 2];
    const start = Math.max(3, page - 1);
    const end = Math.min(totalPages - 2, page + 1);
    if (start > 3) seq.push(null);
    for (let p = start; p <= end; p++) seq.push(p);
    if (end < totalPages - 2) seq.push(null);
    seq.push(totalPages - 1, totalPages);
    return seq;
  }

  /* Pure HTML builder (unit-testable without a live DOM). */
  function paginationHTML(meta) {
    const m = pagerMeta(meta);
    if (!m || m.totalPages <= 1) return "";
    let range;
    if (m.count != null) {
      const first = m.count === 0 ? 0 : (m.page - 1) * m.pageSize + 1;
      const last = Math.min(m.count, m.page * m.pageSize);
      range = "Showing " + first + "–" + last + " of " + m.count;
    } else {
      range = "Page " + m.page + " of " + m.totalPages;
    }
    let html = '<span class="muted" aria-live="polite">' + JONE.esc(range) + "</span>";
    html += '<button type="button" data-page="' + (m.page - 1) + '" aria-label="Previous page"' +
      (m.page <= 1 ? " disabled" : "") + '>' +
      '<span data-icon="chevronLeft" data-size="15"></span><span class="page-label">Previous</span></button>';
    html += '<span class="page-nums">';
    pagerPageNumbers(m.page, m.totalPages).forEach(function (n) {
      if (n == null) { html += '<span class="page-ellipsis" aria-hidden="true">\u2026</span>'; return; }
      const active = n === m.page;
      html += '<button type="button" class="page-num' + (active ? " is-active" : "") + '" data-page="' + n + '"' +
        (active ? ' aria-current="page" disabled' : "") +
        ' aria-label="Page ' + n + (active ? " (current)" : "") + '">' + n + "</button>";
    });
    html += "</span>";
    html += '<button type="button" data-page="' + (m.page + 1) + '" aria-label="Next page"' +
      (m.page >= m.totalPages ? " disabled" : "") + '>' +
      '<span class="page-label">Next</span><span data-icon="chevronRight" data-size="15"></span></button>';
    return html;
  }

  function renderPagination(container, meta, opts) {
    if (!container) return;
    opts = opts || {};
    if (typeof opts.onPage === "function") container.__jonePagerOnPage = opts.onPage;
    container.innerHTML = paginationHTML(meta);
    JONE.icons.inject(container);
    if (container.__jonePagerWired) return;
    container.__jonePagerWired = true;
    container.addEventListener("click", function (e) {
      const btn = e.target && e.target.closest ? e.target.closest("[data-page]") : null;
      if (!btn || btn.disabled || !container.contains(btn)) return;
      const next = parseInt(btn.getAttribute("data-page"), 10);
      if (!next || next < 1 || typeof container.__jonePagerOnPage !== "function") return;
      container.__jonePagerOnPage(next);
    });
  }

  /* ----------------------- Generic helpers for pages ----------------------- */
  function statusPill(status, textOrOverride) {
    const s = (status || "").toLowerCase().replace(/[\s_]+/g, "_");
    const label = textOrOverride || String(status || "").replace(/[_-]+/g, " ").toUpperCase();
    return '<span class="status-pill status-' + JONE.esc(s) + '">' + JONE.esc(label) + "</span>";
  }

  function badge(text) {
    return '<span class="badge">' + JONE.esc(text) + "</span>";
  }

  /* Render bookmarks/counts for topbar notice of low stock etc. */
  function topbar(title, subtitle, actionsHTML) {
    const t = document.querySelector("[data-dash-title]");
    if (t) t.innerHTML = "<h1>" + JONE.esc(title) + "</h1>" + (subtitle ? "<p>" + JONE.esc(subtitle) + "</p>" : "");
    const a = document.querySelector("[data-topbar-actions]");
    if (a && actionsHTML) a.innerHTML = actionsHTML;
  }

  /* Visibility-aware near-real-time refresh for operational queues. Polling is
     bounded, single-flight, skipped offline/while hidden, and always removable.
     It only re-reads the authoritative API; it never stores business state. */
  function startLiveRefresh(callback, intervalMs, options) {
    options = options || {};
    if (typeof callback !== "function") return function () {};
    const interval = Math.min(120000, Math.max(5000, Number(intervalMs) || 15000));
    let stopped = false;
    let inFlight = false;
    const visible = () => !document.visibilityState || document.visibilityState === "visible";
    const tick = () => {
      if (stopped || inFlight || !visible() || (navigator && navigator.onLine === false)) return;
      inFlight = true;
      let result;
      try { result = callback(); }
      catch (error) {
        inFlight = false;
        if (typeof options.onError === "function") options.onError(error);
        return;
      }
      Promise.resolve(result).catch((error) => {
        if (typeof options.onError === "function") options.onError(error);
      }).finally(() => { inFlight = false; });
    };
    const timer = setInterval(tick, interval);
    const onVisibility = () => { if (visible() && options.refreshOnVisible) tick(); };
    const onOnline = () => { if (options.refreshOnVisible) tick(); };
    document.addEventListener("visibilitychange", onVisibility);
    if (window.addEventListener) window.addEventListener("online", onOnline);
    if (options.runImmediately) tick();
    return function stopLiveRefresh() {
      if (stopped) return;
      stopped = true;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibility);
      if (window.removeEventListener) window.removeEventListener("online", onOnline);
    };
  }

  /* Boot a dashboard page: guard auth, render sidebar + user, mark active.
     Production ALWAYS requires real authentication — there is no demo bypass.
     If a backend-less visual preview is ever required during development it must
     be enabled explicitly through window.APP_CONFIG.DEV_PREVIEW (default off)
     and never surfaces in a deployed build. */
  function boot(minRole, options) {
    options = options || {};
    const currentPage = String(location.pathname || "").split("/").pop();
    const pageRule = pageAccessFor(currentPage);
    const guardOpts = {};
    if (Array.isArray(options.allowCapabilities)) {
      guardOpts.capabilities = options.allowCapabilities;
    } else if (pageRule && Array.isArray(pageRule.allowCapabilities)) {
      guardOpts.capabilities = pageRule.allowCapabilities;
    }
    if (!window.Auth.guard(minRole, guardOpts)) return false;
    /* The menu is painted from this role's snapshot when one exists (already
       done by the pre-paint script, in the same paint as the page); otherwise
       it is rendered ONCE, after the capability read settles, so a limited
       account is never shown links the fallback would remove a moment later. */
    const snapshotPainted = !!document.querySelector("[data-dash-nav][data-nav-snapshot]");
    const capsReady = !!(window.Auth && window.Auth.state && window.Auth.state.capabilitiesLoaded);
    const canDefer = !!(window.Auth && typeof window.Auth.loadCapabilities === "function");
    if (!snapshotPainted) navSkeleton("[data-dash-nav]");
    /* A menu whose entries include CAPABILITY gates must not be painted from
       the role fallback alone: that is the window in which a limited account
       could read links the real capability read then removes. Render now only
       when the capabilities are already known (or cannot be fetched at all);
       otherwise the single reconciliation pass below paints it. */
    if (capsReady || !canDefer) renderSidebar("[data-dash-nav]");
    renderUser("[data-dash-user]");
    setupSidebar();
    setupStickyTopbar();
    renderTopbarBell();
    renderBottomNav();
    window.JONE.nav && window.JONE.nav.initDashboardNav();
    if (window.JONE.nav) window.JONE.nav.markActive(document);
    if (window.Auth && typeof window.Auth.loadCapabilities === "function") {
      /* One reconciliation pass, whether the read succeeds or fails: the
         role-filtered menu remains the safe fallback when capabilities are
         unavailable, and the pass writes nothing when nothing changed. */
      window.Auth.loadCapabilities().then(() => {
        renderSidebar("[data-dash-nav]");
        window.JONE.nav && window.JONE.nav.initDashboardNav();
        if (window.JONE.nav) window.JONE.nav.markActive(document);
        refreshApprovalsBadge();
      }).catch(() => {
        renderSidebar("[data-dash-nav]");
        window.JONE.nav && window.JONE.nav.initDashboardNav();
        if (window.JONE.nav) window.JONE.nav.markActive(document);
      });
    }
    // Most pages need one badge request, fanned out to every badge target.
    // A page that already fetches an authoritative unread count can defer this
    // and call notifBadge.set(count), avoiding a duplicate API round trip.
    if (!options.deferNotificationBadge) notifBadge.refresh();
    refreshApprovalsBadge();
    enhanceScrollRegions();
    const subCtx = window.Auth && typeof window.Auth.getSubdomainContext === "function"
      ? window.Auth.getSubdomainContext() : null;
    if (subCtx && subCtx.code && !options.skipDepartmentBanner) {
      renderDepartmentSummaryBanner(subCtx.code, subCtx);
    }
    return true;
  }

  async function renderDepartmentSummaryBanner(deptCode, subCtx) {
    const main = document.querySelector("main.dash-content");
    if (!main || document.getElementById("dept-portal-summary-banner")) return null;
    const banner = document.createElement("section");
    banner.id = "dept-portal-summary-banner";
    banner.className = "panel";
    banner.style.marginBottom = "1rem";
    const title = (subCtx && subCtx.label) || String(deptCode || "Department");
    banner.innerHTML =
      '<div class="panel-head">' +
        '<div><h2>' + JONE.esc(title) + '</h2><p class="caption muted" data-dept-banner-sub>Department portal summary &amp; live attendance status</p></div>' +
        '<div class="panel-actions">' + (canOpenPage("workforce.html")
          ? '<a class="btn btn-sm btn-outline" href="workforce.html">Attendance &amp; Shifts</a>' : "") + '</div>' +
      '</div>' +
      '<div class="panel-body" data-dept-banner-metrics></div>';
    main.insertBefore(banner, main.firstChild);
    try {
      const base = window.APP_CONFIG && window.APP_CONFIG.API_ENDPOINTS && window.APP_CONFIG.API_ENDPOINTS.departments;
      if (!base || !window.API || typeof window.API.get !== "function") return banner;
      const res = await window.API.get(base + encodeURIComponent(deptCode) + "/dashboard-summary/");
      const data = (res && res.data) || {};
      const metrics = data.metrics || {};
      const metricBox = banner.querySelector("[data-dept-banner-metrics]");
      if (metricBox) {
        const entries = [
          ["Active Department Staff", data.active_staff_count != null ? data.active_staff_count : "—"],
          ["Staff Currently On Duty", data.on_duty_count != null ? data.on_duty_count : "—"],
        ];
        Object.keys(metrics).forEach((k) => {
          entries.push([k.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase()), metrics[k]]);
        });
        metricBox.innerHTML = '<div class="grid grid-4" style="gap:0.75rem;">' + entries.slice(0, 8).map((pair) =>
          '<div class="card card-pad"><div class="caption muted">' + JONE.esc(pair[0]) + '</div><div style="font-size:1.2rem;font-weight:700;margin-top:0.2rem;">' + JONE.esc(String(pair[1])) + '</div></div>'
        ).join("") + '</div>';
      }
      return data;
    } catch (_) {
      return banner;
    }
  }

  /* A table that scrolls sideways must also be reachable without a pointer and
     announced as a named region (WCAG 2.1.1 / 4.1.2). Pages that ship the
     attributes statically (e.g. POS, terminals) are left untouched; the rest
     are upgraded here, with the name taken from the panel heading. */
  function enhanceScrollRegions(root) {
    (root || document).querySelectorAll(".table-wrap").forEach(function (wrap) {
      if (!wrap.hasAttribute("tabindex")) wrap.setAttribute("tabindex", "0");
      if (!wrap.getAttribute("role")) wrap.setAttribute("role", "region");
      if (wrap.getAttribute("aria-label")) return;
      var panel = wrap.closest(".panel");
      var head = panel && panel.querySelector(".panel-head h2, .panel-head h3");
      var name = head && head.textContent ? head.textContent.trim() : "";
      wrap.setAttribute("aria-label", (name ? name + " — " : "") + "table, scroll sideways to see every column");
    });
  }

  /* ------------------------- Image upload field ----------------------------
     Premium drop-zone used by any dashboard form that uploads a picture
     (field type "imagefile"). Shows the CURRENT image when editing, previews a
     newly chosen file immediately, validates type/size client-side for fast
     feedback (the backend stays authoritative) and supports removing the
     existing image where the API allows it.

     Contract with formModal():
       - the chosen File is appended to FormData under the field's own name
       - when the user removes an existing image, `removeName` is appended as
         "true" (the backend field that deletes it, e.g. remove_image)
       - choosing a new file always supersedes a pending removal, so an old
         image can never be submitted by accident. */
  /* Every MIME type a browser may report for an allowed photo, plus the
     extensions the same photo may carry. Browsers derive `File.type` from the
     file name using the OPERATING SYSTEM's MIME table, so the very same JPEG
     arrives as "image/jpeg", "image/jpg", "image/pjpeg" or "" (unknown) —
     while a PNG is essentially always "image/png". A strict whitelist on the
     MIME string therefore rejected valid JPG/JPEG uploads and accepted PNGs,
     which is exactly the reported asymmetry. Type is only ever a hint here; the
     bytes are decoded by the preview probe below and by the backend. */
  const IMAGE_TYPES = [
    "image/jpeg", "image/jpg", "image/pjpeg", "image/x-citrix-jpeg",
    "image/png", "image/x-png", "image/webp",
  ];
  const IMAGE_EXTENSIONS = ["jpg", "jpeg", "jpe", "jfif", "pjpeg", "png", "webp"];
  const IMAGE_EXT_LABEL = "JPG, PNG or WebP";

  function imageExtension(name) {
    var match = /\.([A-Za-z0-9]+)$/.exec(String(name || ""));
    return match ? match[1].toLowerCase() : "";
  }

  /* Positive evidence that a file is NOT a photo. Anything outside this list is
     merely "unrecognised" and is allowed through to the decode probe (and to the
     server, which always decodes): refusing on an unrecognised MIME is what
     broke JPG uploads in the first place. */
  const NON_IMAGE_TYPE_PREFIXES = ["video/", "audio/", "text/", "font/"];
  const NON_IMAGE_TYPES = [
    "application/pdf", "application/zip", "application/x-zip-compressed",
    "application/x-rar-compressed", "application/x-7z-compressed",
    "application/msword", "application/vnd.ms-excel", "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/x-msdownload", "application/x-sh", "application/octet-stream.wrong",
  ];

  function looksLikeNonImage(type) {
    if (!type) return false;
    if (NON_IMAGE_TYPES.indexOf(type) !== -1) return true;
    return NON_IMAGE_TYPE_PREFIXES.some(function (prefix) {
      return type.indexOf(prefix) === 0;
    });
  }

  /* Should this file be offered to the uploader at all?
     Returns null when it is acceptable, or a sentence explaining why not.
     The backend remains authoritative (it decodes the bytes); this exists so a
     valid JPG is never blocked in the browser and an obvious mistake is
     explained before anything is sent. */
  function imageFileIssue(file, maxMB) {
    if (!file) return "Select an image first.";
    var limit = maxMB || 5;
    var type = String(file.type || "").toLowerCase().trim();
    var ext = imageExtension(file.name);
    var typeOk = IMAGE_TYPES.indexOf(type) !== -1;
    var extOk = IMAGE_EXTENSIONS.indexOf(ext) !== -1;
    // An unrecognised or absent MIME is NOT evidence of a bad file — a camera
    // file can arrive as "blob" with no type at all. Reject only on positive
    // evidence: the name states a different format, or the type is a known
    // non-image family. Everything else reaches the decode probe and the server.
    if (!typeOk && !extOk && (ext !== "" || looksLikeNonImage(type))) {
      return "Unsupported format. Use " + IMAGE_EXT_LABEL + ".";
    }
    if (!file.size) return "That file is empty. Choose the image again.";
    if (file.size > limit * 1024 * 1024) {
      return "That image is " + formatBytes(file.size) + ". The maximum is " + limit +
        " MB — resize it (or ask an administrator about MAX_UPLOAD_MB) and try again.";
    }
    return null;
  }

  /* One shared accept list, so every file input offers the same formats. */
  const IMAGE_ACCEPT = IMAGE_TYPES.concat(IMAGE_EXTENSIONS.map(function (ext) {
    return "." + ext;
  })).join(",");

  function formatBytes(bytes) {
    if (!bytes && bytes !== 0) return "";
    if (bytes < 1024) return bytes + " B";
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(0) + " KB";
    return (bytes / (1024 * 1024)).toFixed(1) + " MB";
  }

  function buildImageField(f, currentUrl) {
    const maxMB = f.maxMB || 5;
    const wrap = document.createElement("div");
    wrap.className = "field img-field";
    wrap.dataset.fmField = f.name;

    const label = document.createElement("label");
    label.className = "field-label";
    label.setAttribute("for", "fm-" + f.name);
    label.textContent = f.label + (f.required ? " *" : "");
    wrap.appendChild(label);

    const zone = document.createElement("div");
    zone.className = "img-drop";

    const input = document.createElement("input");
    input.type = "file";
    input.id = "fm-" + f.name;
    input.name = f.name;
    input.accept = f.accept || IMAGE_ACCEPT;
    input.className = "img-drop-input";
    if (f.required && !currentUrl) input.required = true;

    const preview = document.createElement("div");
    preview.className = "img-drop-preview";
    const thumb = document.createElement("img");
    thumb.alt = "";
    thumb.loading = "lazy";
    const meta = document.createElement("div");
    meta.className = "img-drop-meta";
    const metaName = document.createElement("div");
    metaName.className = "img-drop-name";
    const metaInfo = document.createElement("div");
    metaInfo.className = "caption img-drop-info";
    meta.appendChild(metaName);
    meta.appendChild(metaInfo);
    const actions = document.createElement("div");
    actions.className = "img-drop-actions";
    const changeBtn = document.createElement("button");
    changeBtn.type = "button";
    changeBtn.className = "btn btn-sm btn-outline";
    changeBtn.textContent = "Change";
    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "btn btn-sm btn-outline";
    removeBtn.textContent = "Remove";
    actions.appendChild(changeBtn);
    if (f.removeName) actions.appendChild(removeBtn);
    preview.appendChild(thumb);
    preview.appendChild(meta);
    preview.appendChild(actions);

    const empty = document.createElement("div");
    empty.className = "img-drop-empty";
    empty.innerHTML =
      '<span class="img-drop-icon" data-icon="image" data-size="22"></span>' +
      '<div class="img-drop-cta"><strong>Select an image</strong>' +
      '<span class="caption">' + IMAGE_EXT_LABEL + " &middot; up to " + maxMB + " MB</span></div>";

    const err = document.createElement("div");
    err.className = "field-error";

    zone.appendChild(input);
    zone.appendChild(empty);
    zone.appendChild(preview);
    wrap.appendChild(zone);
    if (f.help) {
      const help = document.createElement("div");
      help.className = "hint";
      help.textContent = f.help;
      wrap.appendChild(help);
    }
    wrap.appendChild(err);

    // state: "empty" | "current" (server image) | "selected" (new file) | "removed"
    const state = { mode: currentUrl ? "current" : "empty", file: null, objectUrl: null };

    function releaseObjectUrl() {
      if (state.objectUrl) { URL.revokeObjectURL(state.objectUrl); state.objectUrl = null; }
    }
    function paint() {
      const showPreview = state.mode === "current" || state.mode === "selected";
      zone.classList.toggle("has-image", showPreview);
      preview.style.display = showPreview ? "" : "none";
      empty.style.display = showPreview ? "none" : "";
      removeBtn.textContent = state.mode === "selected" && currentUrl ? "Undo" : "Remove";
      if (state.mode === "current") {
        thumb.src = currentUrl;
        metaName.textContent = "Current image";
        metaInfo.textContent = "Select a new file to replace it.";
      } else if (state.mode === "selected" && state.file) {
        thumb.src = state.objectUrl;
        metaName.textContent = state.file.name;
        metaInfo.textContent = formatBytes(state.file.size) + " · ready to upload";
      } else if (state.mode === "removed") {
        empty.querySelector(".img-drop-cta strong").textContent = "Image will be removed";
      }
    }
    function fail(message) {
      err.textContent = message;
      err.style.display = "block";
      wrap.classList.add("has-error");
    }
    function clearError() {
      err.textContent = "";
      err.style.display = "none";
      wrap.classList.remove("has-error");
    }

    function reject(message) {
      input.value = "";
      releaseObjectUrl();
      state.file = null;
      state.mode = currentUrl ? "current" : "empty";
      paint();
      fail(message);
    }

    function accept(file) {
      clearError();
      if (!file) return;
      // Type is a hint, never the verdict: imageFileIssue() accepts a valid
      // .jpg/.jpeg whatever MIME the OS reports, and the decode probe below
      // (plus the backend) proves the file really is an image.
      const issue = imageFileIssue(file, maxMB);
      if (issue) return reject(issue);
      releaseObjectUrl();
      state.file = file;
      state.objectUrl = URL.createObjectURL(file);
      state.mode = "selected";
      paint();

      // Confirm the bytes really are a decodable image (catches a renamed or
      // truncated file before it is ever uploaded).
      const probe = new Image();
      const token = state.objectUrl;
      probe.onload = () => {
        if (state.objectUrl !== token) return;      // superseded by a newer pick
        metaInfo.textContent =
          formatBytes(file.size) + " · " + probe.naturalWidth + "×" + probe.naturalHeight + " · ready to upload";
      };
      probe.onerror = () => {
        if (state.objectUrl !== token) return;
        reject("That file isn't a readable image. Please choose a valid " + IMAGE_EXT_LABEL + " file.");
      };
      probe.src = state.objectUrl;
    }

    input.addEventListener("change", () => accept(input.files && input.files[0]));
    changeBtn.addEventListener("click", () => input.click());
    removeBtn.addEventListener("click", () => {
      clearError();
      if (state.mode === "selected") {
        // Undo the pending selection — restore the server image if there is one.
        releaseObjectUrl();
        state.file = null;
        input.value = "";
        state.mode = currentUrl ? "current" : "empty";
      } else {
        state.mode = currentUrl ? "removed" : "empty";
      }
      paint();
    });
    ["dragenter", "dragover"].forEach((evt) =>
      zone.addEventListener(evt, (e) => { e.preventDefault(); zone.classList.add("is-dragging"); }));
    ["dragleave", "drop"].forEach((evt) =>
      zone.addEventListener(evt, (e) => { e.preventDefault(); zone.classList.remove("is-dragging"); }));
    zone.addEventListener("drop", (e) => {
      const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (file) {
        try { input.files = e.dataTransfer.files; } catch (_) {}
        accept(file);
      }
    });

    paint();
    return {
      wrap,
      /* Append this field's contribution to the outgoing FormData. */
      appendTo(formData) {
        if (state.mode === "selected" && state.file) {
          formData.append(f.name, state.file, state.file.name);
        } else if (state.mode === "removed" && f.removeName) {
          formData.append(f.removeName, "true");
        }
      },
      hasFile: () => state.mode === "selected",
      isRequiredMissing: () => !!f.required && state.mode !== "selected" && state.mode !== "current",
      showError: fail,
      dispose: releaseObjectUrl
    };
  }

  /* --------------------------- Modal form builder --------------------------
     Shared create/edit dialog for dashboard CRUD pages.
     opts: {
       title, submitText,
       fields: [{ name, label, type: text|number|date|select|checkbox|textarea|file|imagefile,
                  options:[{value,label}], value, required, placeholder, help, step, accept,
                  // imagefile only:
                  currentUrl,      // existing image shown as "current" when editing
                  removeName,      // backend flag appended as "true" on removal
                  maxMB }],        // client-side size guard (backend is authoritative)
       values: {name: value},           // prefill (edit mode)
       multipart: bool,                 // include file inputs -> FormData
       onSubmit(values, formData) -> Promise   // throw to keep the dialog open
     }
     Field errors from the backend envelope ({errors:{field:[msgs]}}) are shown
     inline; the dialog only closes after onSubmit resolves. */
  function formModal(opts) {
    return new Promise((resolve) => {
      const backdrop = document.createElement("div");
      backdrop.className = "modal";
      backdrop.innerHTML = '<div class="modal-backdrop" data-fm-cancel></div>';

      const panel = document.createElement("div");
      panel.className = "modal-panel" + (opts.wide ? " modal-lg" : "");
      panel.setAttribute("role", "dialog");
      panel.setAttribute("aria-modal", "true");
      panel.setAttribute("aria-label", opts.title || "Form");

      const head = document.createElement("div");
      head.className = "modal-head";
      head.innerHTML = '<h3 style="font-size:var(--fs-md);"></h3>' +
        '<button class="btn-icon btn-ghost modal-close" type="button" data-fm-cancel aria-label="Close">' +
        JONE.icons.get("x") + "</button>";
      head.querySelector("h3").textContent = opts.title || "";

      const form = document.createElement("form");
      form.className = "modal-body";
      form.noValidate = true;

      const errBox = document.createElement("div");
      errBox.className = "field-error";
      errBox.style.cssText = "display:none;margin-bottom:0.75rem;font-weight:500;";

      // Image drop-zones are tracked so their files can be added to FormData.
      const imageFields = {};

      (opts.fields || []).forEach((f) => {
        if (f.type === "imagefile") {
          const current = f.currentUrl || (opts.values ? opts.values[f.name + "_url"] : null) || null;
          const built = buildImageField(f, current);
          imageFields[f.name] = built;
          form.appendChild(built.wrap);
          return;
        }
        if (f.type === "custom") {
          // Caller-rendered widget (e.g. the booking stay calendar). The field
          // owns its own DOM via f.render(mount, form), reports its value via
          // f.getValue() (an object is merged into the submitted values) and
          // may block submission via f.validate() returning an error message.
          const wrap = document.createElement("div");
          wrap.className = "field";
          wrap.dataset.fmField = f.name;
          if (f.label) {
            const label = document.createElement("div");
            label.className = "field-label";
            label.textContent = f.label + (f.required ? " *" : "");
            wrap.appendChild(label);
          }
          const mount = document.createElement("div");
          wrap.appendChild(mount);
          if (f.help) {
            const help = document.createElement("div");
            help.className = "hint";
            help.textContent = f.help;
            wrap.appendChild(help);
          }
          const ferr = document.createElement("div");
          ferr.className = "field-error";
          wrap.appendChild(ferr);
          form.appendChild(wrap);
          if (typeof f.render === "function") {
            try { f.render(mount, form); } catch (_) {}
          }
          return;
        }
        const wrap = document.createElement("div");
        wrap.className = "field";
        wrap.dataset.fmField = f.name;
        const pre = opts.values ? opts.values[f.name] : f.value;   // prefill (edit mode)
        const label = document.createElement("label");
        label.className = "field-label";
        label.setAttribute("for", "fm-" + f.name);
        label.textContent = f.label + (f.required ? " *" : "");
        wrap.appendChild(label);

        if (f.type === "checks") {
          // Checkbox group — values[f.name] ends up as an array of selected values.
          const group = document.createElement("div");
          group.className = "check-grid";
          group.style.cssText = "display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:0.4rem 0.9rem;padding-top:0.2rem;";
          const preArr = Array.isArray(pre) ? pre.map(String) : [];
          (f.options || []).forEach((o) => {
            const row = document.createElement("label");
            row.style.cssText = "display:flex;align-items:center;gap:0.5rem;font-size:var(--fs-sm);cursor:pointer;";
            const cb = document.createElement("input");
            cb.type = "checkbox";
            cb.dataset.fmCheck = f.name;
            cb.value = o.value;
            cb.checked = preArr.indexOf(String(o.value)) !== -1;
            const sp = document.createElement("span");
            sp.textContent = o.label;
            row.appendChild(cb);
            row.appendChild(sp);
            group.appendChild(row);
          });
          wrap.innerHTML = "";
          wrap.appendChild(label);
          wrap.appendChild(group);
          const ferr2 = document.createElement("div");
          ferr2.className = "field-error";
          wrap.appendChild(ferr2);
          form.appendChild(wrap);
          return;
        }

        let input;
        if (f.type === "select") {
          input = document.createElement("select");
          input.className = "select";
          (f.options || []).forEach((o) => {
            const op = document.createElement("option");
            op.value = o.value;
            op.textContent = o.label;
            input.appendChild(op);
          });
        } else if (f.type === "textarea") {
          input = document.createElement("textarea");
          input.className = "textarea";
          input.rows = f.rows || 3;
        } else if (f.type === "checkbox") {
          input = document.createElement("input");
          input.type = "checkbox";
          input.style.width = "auto";
          input.style.marginRight = "0.5rem";
        } else {
          input = document.createElement("input");
          input.className = "input";
          input.type = f.type || "text";
          if (f.step) input.step = f.step;
          if (f.min != null) input.min = f.min;
          if (f.max != null) input.max = f.max;
          if (f.accept) input.accept = f.accept;
        }
        input.id = "fm-" + f.name;
        input.name = f.name;
        if (f.placeholder) input.placeholder = f.placeholder;
        if (f.required) input.required = true;
        if (f.type === "checkbox") input.checked = pre === true || pre === "true";
        else if (pre != null && pre !== "" && f.type !== "file") input.value = pre;

        if (f.type === "checkbox") {
          const row = document.createElement("div");
          row.style.cssText = "display:flex;align-items:center;padding:0.45em 0;";
          row.appendChild(input);
          row.appendChild(label);
          label.style.marginBottom = "0";
          label.style.cssText = "font-size:var(--fs-sm);font-weight:500;letter-spacing:0;text-transform:none;margin-bottom:0;cursor:pointer;";
          wrap.innerHTML = "";
          wrap.appendChild(row);
        } else {
          wrap.appendChild(input);
        }

        if (f.help) {
          const help = document.createElement("div");
          help.className = "hint";
          help.textContent = f.help;
          wrap.appendChild(help);
        }
        const ferr = document.createElement("div");
        ferr.className = "field-error";
        wrap.appendChild(ferr);
        form.appendChild(wrap);
      });

      form.appendChild(errBox);

      const foot = document.createElement("div");
      foot.style.cssText = "display:flex;gap:0.6rem;justify-content:flex-end;padding-top:0.5rem;";
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "btn btn-outline";
      cancel.textContent = "Cancel";
      cancel.setAttribute("data-fm-cancel", "");
      const submit = document.createElement("button");
      submit.type = "submit";
      submit.className = "btn btn-accent";
      submit.textContent = opts.submitText || "Save";
      foot.appendChild(cancel);
      foot.appendChild(submit);
      form.appendChild(foot);

      panel.appendChild(head);
      // Optional read-only context (e.g. the payment summary) rendered above
      // the form. `onRender(panel)` lets a caller inject it and wire listeners.
      if (typeof opts.onRender === "function") {
        try { opts.onRender(panel); } catch (_) {}
      }
      panel.appendChild(form);
      backdrop.appendChild(panel);
      document.body.appendChild(backdrop);
      document.body.classList.add("modal-open");
      requestAnimationFrame(() => backdrop.classList.add("open"));
      JONE.icons.inject(panel);
      const first = form.querySelector("input, select, textarea");
      if (first) first.focus();

      let closed = false;
      function close(result) {
        if (closed) return;
        closed = true;
        document.removeEventListener("keydown", onKey);
        // Release any preview object URLs held by image drop-zones.
        Object.keys(imageFields).forEach((k) => imageFields[k].dispose());
        backdrop.remove();
        if (!document.querySelector(".modal.open")) document.body.classList.remove("modal-open");
        resolve(result || null);
      }
      function onKey(e) { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(null); } }
      document.addEventListener("keydown", onKey);
      backdrop.addEventListener("click", (e) => {
        if (e.target.closest("[data-fm-cancel]")) close(null);
      });

      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!JONE.guardSubmit(submit)) return;
        // Clear old errors
        errBox.style.display = "none";
        form.querySelectorAll("[data-fm-field]").forEach((w) => {
          w.classList.remove("has-error");
          const fe = w.querySelector(".field-error");
          if (fe) fe.style.display = "none";
        });
        if (!form.checkValidity()) { form.reportValidity(); JONE.releaseGuard(submit); return; }

        // Required image fields are validated here (a drop-zone has no native
        // constraint once an existing image is already present).
        let imageMissing = false;
        Object.keys(imageFields).forEach((key) => {
          if (imageFields[key].isRequiredMissing()) {
            imageFields[key].showError("Please select an image.");
            imageMissing = true;
          }
        });
        if (imageMissing) { JONE.releaseGuard(submit); return; }

        // Custom fields validate themselves (e.g. the stay calendar requires
        // both dates). A returned string is shown as that field's error.
        let customInvalid = false;
        (opts.fields || []).forEach((f) => {
          if (f.type !== "custom" || typeof f.validate !== "function") return;
          const problem = f.validate();
          const w = form.querySelector('[data-fm-field="' + f.name + '"]');
          const fe = w && w.querySelector(".field-error");
          if (problem) {
            customInvalid = true;
            if (w) w.classList.add("has-error");
            if (fe) { fe.textContent = problem; fe.style.display = "block"; }
          } else if (fe) {
            if (w) w.classList.remove("has-error");
            fe.style.display = "none";
          }
        });
        if (customInvalid) { JONE.releaseGuard(submit); return; }

        const values = {};
        let formData = null;
        // A picked image forces multipart regardless of the caller's default.
        const hasImagePayload = Object.keys(imageFields).length > 0;
        if (opts.multipart || hasImagePayload) formData = new FormData();
        (opts.fields || []).forEach((f) => {
          if (f.type === "imagefile") {
            if (formData) imageFields[f.name].appendTo(formData);
            return;
          }
          if (f.type === "custom") {
            if (typeof f.getValue === "function") {
              const custom = f.getValue();
              // A custom field contributes its value(s) by returning a PLAIN
              // OBJECT; each key becomes a submitted value. Anything else
              // (a string, a number, null) used to be spread by Object.keys(),
              // which turned "06" into values["0"]="0", values["1"]="6" and
              // silently dropped the real field — the exact physical room never
              // reached the server. Refuse to invent values instead: a caller
              // that returns a non-object gets nothing rather than garbage.
              if (custom && typeof custom === "object" && !Array.isArray(custom)) {
                Object.keys(custom).forEach((k) => {
                  values[k] = custom[k];
                  if (formData && custom[k] !== "" && custom[k] != null) formData.append(k, custom[k]);
                });
              }
            }
            return;
          }
          if (f.type === "checks") {
            const checked = Array.from(form.querySelectorAll('[data-fm-check="' + f.name + '"]:checked')).map((c) => c.value);
            values[f.name] = checked.map(Number);
            if (formData) checked.forEach((v) => formData.append(f.name, v));
            return;
          }
          const el = form.elements[f.name];
          if (!el) return;
          if (f.type === "checkbox") {
            values[f.name] = el.checked;
            if (formData) formData.append(f.name, el.checked);
          } else if (f.type === "file") {
            if (el.files && el.files[0]) {
              values[f.name] = el.files[0];
              // A file can only travel in a multipart body. If the caller asked
              // for a plain JSON form, upgrade it here instead of throwing
              // ("Cannot read properties of null") and losing the upload.
              if (!formData) formData = new FormData();
              formData.append(f.name, el.files[0], el.files[0].name);
            }
          } else {
            values[f.name] = el.value;
            if (formData && el.value !== "") formData.append(f.name, el.value);
          }
        });

        try {
          const out = await opts.onSubmit(values, formData);
          JONE.releaseGuard(submit);
          if (!closed) close(out === undefined ? true : out);
        } catch (err) {
          JONE.releaseGuard(submit);
          // Field-level errors from the backend envelope (supports nested objects such as guest.*)
          const errs = err && err.data && err.data.errors;
          if (errs && typeof errs === "object") {
            const flatErrs = {};
            Object.keys(errs).forEach((k) => {
              const val = errs[k];
              if (val && typeof val === "object" && !Array.isArray(val)) {
                Object.keys(val).forEach((subKey) => {
                  flatErrs[k + "_" + subKey] = val[subKey];
                  if (!(subKey in flatErrs)) flatErrs[subKey] = val[subKey];
                });
              } else {
                flatErrs[k] = val;
              }
            });
            const aliasMap = {
              first_name: "guest_first_name",
              last_name: "guest_last_name",
              email: "guest_email",
              phone: "guest_phone",
              check_in: "stay_dates",
              check_out: "stay_dates"
            };
            const seenWidgets = new Set();
            Object.keys(flatErrs).forEach((k) => {
              let w = form.querySelector('[data-fm-field="' + k + '"]');
              if (!w && aliasMap[k]) {
                w = form.querySelector('[data-fm-field="' + aliasMap[k] + '"]');
              }
              const rawVal = flatErrs[k];
              const msg = Array.isArray(rawVal) ? rawVal.join(" ") : String(rawVal || "");
              if (!msg) return;
              if (w) {
                if (seenWidgets.has(w)) return;
                seenWidgets.add(w);
                w.classList.add("has-error");
                const fe = w.querySelector(".field-error");
                if (fe) { fe.textContent = msg; fe.style.display = "block"; }
              } else {
                errBox.textContent = msg;
                errBox.style.display = "block";
              }
            });
            if (!errBox.textContent) { errBox.textContent = "Please review the highlighted fields."; errBox.style.display = "block"; }
          } else {
            const msg = (err && err.message) || "The request failed. Please try again.";
            errBox.textContent = msg;
            errBox.style.display = "block";
            JONE.ui.toast(msg, "error");
          }
        }
      });
    });
  }


  /* ======================================================================
     OPERATIONAL COMPONENTS
     Shared across pages so a behaviour is implemented once and the whole
     console behaves identically. Every component talks to the API layer
     (never raw fetch) and treats the backend response as the only truth.
     ====================================================================== */

  /* --------------------------- Permission helpers -------------------------
     These are UX hints ONLY. They hide controls a role cannot use; the
     backend re-checks every write with its own permission classes, so a
     tampered localStorage role changes what a user SEES, never what they
     can DO. */
  function currentRole() {
    const user = (window.Auth && window.Auth.state && window.Auth.state.user) || {};
    return String(user.role || "").toUpperCase();
  }
  function hasRole(role) {
    return !!(window.Auth && window.Auth.hasRole && window.Auth.hasRole(role));
  }
  /* Exact operational-role check, used for every MANAGEMENT-tier gate below.
     Auth.hasRole() walks a seniority ladder (guest < receptionist <
     general_manager < admin) and runs BOTH sides through the retired-role alias
     table, so asking that ladder about the retired title "manager" only ever
     worked by accident: the alias resolved it to "general_manager". The alias table is a data-migration detail,
     not a permission model — these gates name the roles the server actually
     accepts (backend MANAGER_ROLES = ADMIN, MANAGER, GENERAL_MANAGER), so the
     control appears for exactly the roles whose request the API will honour. */
  const MANAGEMENT_ROLES = ["admin", "general_manager"];
  const ADMIN_ROLES = ["admin"];
  function hasAnyRole(roles) {
    if (window.Auth && typeof window.Auth.hasAnyRole === "function") {
      return !!window.Auth.hasAnyRole(roles);
    }
    /* Fallback for an Auth that only knows the ladder: exact match on the
       normalised role, never a rank comparison. */
    const current = String(
      (window.Auth && window.Auth.state && window.Auth.state.role) || ""
    ).toLowerCase();
    return !!current && roles.indexOf(current) !== -1;
  }
  /** Rooms / room-types: staff may read, only the management tier may write. */
  function canManageRooms() { return hasAnyRole(MANAGEMENT_ROLES); }
  /** Account administration is admin-only. */
  function canManageStaff() { return hasAnyRole(ADMIN_ROLES); }

  /* --------------------------- Money formatting --------------------------- */
  function money(value, currency) {
    if (value === null || value === undefined || value === "") return null;
    return JONE.formatNaira(value, currency ? { currency } : undefined);
  }

  /* ======================================================================
     DESK CASH DRAWER — the acting cashier's OWN open CashSession.

     Every cash collection in the system (check-out settlement, laundry, POS
     tender) requires the reference of the session belonging to the person
     taking the money. The front desk could not create one, and the only screen
     that offered it was the POS console, so the receipt-holders were asked to
     type a reference that did not exist.

     This helper is the ONE place a desk page asks "what drawer do I have open?".
     It reads the scoped list endpoint (a caller without financial reporting
     only ever sees their own sessions, so no cross-cashier exposure), opens and
     closes through the POS session endpoints, and paints a banner that states
     the drawer, its expected cash, and the actions available.

     Nothing here decides policy: capabilities gate the actions and the server
     refuses anything it would refuse anyway.
     ====================================================================== */
  const deskCash = (function () {
    let current = null;              // the cashier's own OPEN session, or null
    let known = false;               // has a read completed at least once?
    let loading = null;              // in-flight read, shared by concurrent callers

    function ownEmail() {
      const auth = window.Auth;
      const user = (auth && auth.state && auth.state.user) || {};
      return String(user.email || "").toLowerCase();
    }

    function normalise(row) {
      if (!row) return null;
      return {
        reference: String(row.reference || ""),
        status: String(row.status || ""),
        expected_cash: row.expected_cash,
        opening_float: row.opening_float,
        business_date: row.business_date || "",
        cashier_email: row.cashier_email || "",
      };
    }

    function rowMatchesEmail(row) {
      const email = ownEmail();
      if (!email) return true;    // no identity yet: accept the scoped answer
      return String(row.cashier_email || "").toLowerCase() === email;
    }

    /* Read the cashier's own open drawer. Safe to call repeatedly. */
    function refresh() {
      if (loading) return loading;
      loading = window.API.list("financeCashSessions", { status: "OPEN", page_size: 100 })
        .then((response) => {
          const rows = (response && response.data) || [];
          const mine = rows.filter(rowMatchesEmail);
          current = normalise(mine[0] || null);
          known = true;
          return current;
        })
        .catch(() => {
          // A failed read must never look like "no drawer": it clears the
          // cached reference so nothing is collected against a stale one.
          current = null;
          known = false;
          return null;
        })
        .finally(() => { loading = null; });
      return loading;
    }

    function session() { return current; }
    function hasLoaded() { return known; }

    function canOpen() {
      const auth = window.Auth;
      return !!(auth && auth.hasCapability && auth.hasCapability("cash_session.open"));
    }

    function canClose() {
      const auth = window.Auth;
      return !!(auth && auth.hasCapability && auth.hasCapability("cash_session.close"));
    }

    /* The reference a cash collection must carry.
       Empty string when there is no open drawer, so a caller can refuse the
       collection instead of sending a blank reference the server will reject. */
    function requireReference() {
      return (current && current.reference) || "";
    }

    async function openDrawer(float) {
      const amount = String(float == null || float === "" ? "" : float).trim();
      const payload = amount ? { opening_float: amount } : {};
      const response = await window.API.openPosCashSession(payload);
      current = normalise((response && response.data) || null);
      known = true;
      return current;
    }

    async function closeDrawer(countedCash, notes) {
      if (!current || !current.reference) throw new Error("There is no open drawer to close.");
      const payload = {};
      if (countedCash != null && countedCash !== "") payload.counted_cash = String(countedCash);
      if (notes) payload.notes = String(notes);
      const response = await window.API.closePosCashSession(current.reference, payload);
      current = null;
      known = true;
      return (response && response.data) || null;
    }

    /* Paint the drawer banner into `host`. `opts.note` explains what cash on
       THIS page is used for, so the requirement is not mysterious. */
    function renderBanner(host, opts = {}) {
      if (!host) return;
      const session = current;
      const note = opts.note ? JONE.esc(opts.note) : "";
      if (session && session.reference) {
        host.innerHTML =
          '<div class="pos-summary" style="gap:.6rem;flex-wrap:wrap;">' +
            '<span class="badge" data-desk-cash-state="open">Drawer open</span>' +
            '<strong data-desk-cash-reference>' + JONE.esc(session.reference) + '</strong>' +
            '<span class="caption">Expected cash ' + JONE.esc(money(session.expected_cash, "NGN") || "₦0.00") + '</span>' +
          '</div>' +
          (note ? '<p class="caption" style="margin:.35rem 0 0;">' + note + '</p>' : "") +
          '<div style="display:flex;gap:.5rem;flex-wrap:wrap;margin-top:.6rem;">' +
            (canClose() ? '<button class="btn btn-sm btn-outline" type="button" data-desk-cash-close>Close drawer</button>' : "") +
          '</div>';
        const closeBtn = host.querySelector("[data-desk-cash-close]");
        if (closeBtn) closeBtn.addEventListener("click", () => promptClose(host, opts));
        return;
      }
      // No open drawer.
      host.innerHTML =
        '<div class="pos-summary" style="gap:.6rem;flex-wrap:wrap;">' +
          '<span class="badge" data-desk-cash-state="closed">No drawer open</span>' +
        '</div>' +
        '<p class="caption" style="margin:.35rem 0 0;">' +
          (known
            ? "Cash taken on this page must go into your own open drawer. Open one before recording a cash payment."
            : "Drawer status could not be read. Refresh before taking cash.") +
        '</p>' +
        (note ? '<p class="caption" style="margin:.2rem 0 0;">' + note + '</p>' : "") +
        '<div style="display:flex;gap:.5rem;flex-wrap:wrap;margin-top:.6rem;">' +
          (canOpen() ? '<button class="btn btn-sm btn-accent" type="button" data-desk-cash-open>Open drawer</button>' : "") +
        '</div>';
      const openBtn = host.querySelector("[data-desk-cash-open]");
      if (openBtn) openBtn.addEventListener("click", () => promptOpen(host, opts));
    }

    async function promptOpen(host, opts) {
      const result = await formModal({
        title: "Open your cash drawer",
        submitText: "Open drawer",
        fields: [{
          name: "opening_float",
          label: "Opening float (₦)",
          type: "number",
          required: true,
          help: "The cash already in the drawer before any collection. The close count is compared against this plus everything taken.",
        }],
        onSubmit: async (values) => {
          await openDrawer(values.opening_float);
          return { message: "Drawer opened." };
        },
      });
      if (result) { renderBanner(host, opts); JONE.ui.toast("Cash drawer opened.", "success"); }
    }

    async function promptClose(host, opts) {
      const result = await formModal({
        title: "Close your cash drawer",
        submitText: "Close drawer",
        fields: [
          { name: "counted_cash", label: "Cash counted in the drawer (₦)", type: "number", required: true },
          { name: "notes", label: "Notes (optional)", type: "textarea", rows: 2 },
        ],
        onSubmit: async (values) => {
          const closed = await closeDrawer(values.counted_cash, values.notes);
          const variance = Number((closed && closed.variance) || 0);
          return {
            message: variance === 0
              ? "Drawer balanced and closed."
              : "Drawer closed with a variance of " + (money(closed.variance, "NGN") || closed.variance) + ".",
          };
        },
      });
      if (result) { renderBanner(host, opts); refresh().then(() => renderBanner(host, opts)); }
    }

    /* Fill every [data-desk-cash-prefill] field on the page with the drawer
       reference, so a cash form never asks the operator to type it. */
    function prefill(root) {
      const scope = root || document;
      const reference = requireReference();
      Array.prototype.forEach.call(scope.querySelectorAll("[data-desk-cash-prefill]"), (input) => {
        if (reference) {
          input.value = reference;
          input.readOnly = true;
        } else {
          input.readOnly = false;
        }
      });
      return reference;
    }

    return {
      refresh, session, hasLoaded, canOpen, canClose,
      requireReference, openDrawer, closeDrawer, renderBanner, prefill,
    };
  })();

  /* ======================================================================
     PAYMENT MODAL — the focused "Record payment" dialog.
     Opened directly after a manual booking is created and from any booking
     row. It never reloads the surrounding list: it submits to
     POST /api/admin/payments/record/, refreshes itself from the returned
     booking snapshot and hands the caller the fresh state through
     opts.onRecorded(booking, payment) so the row can be updated in place.
     ====================================================================== */
  const OFFLINE_PROVIDERS = [
    { value: "CASH", label: "Cash" },
    { value: "POS", label: "POS / Card" },
    { value: "BANK_TRANSFER", label: "Bank transfer" },
  ];

  /* Statuses whose booking can still legitimately take money at the desk.
     Mirrors the backend rule in payments.services.record_offline_payment. */
  const PAYABLE_BOOKING_STATUSES = ["PENDING", "CONFIRMED", "CHECKED_IN"];

  /* Whether the "Record payment" control should be offered at all.

     A payment that is already settled must not present the action: the
     backend refuses it (PaymentAlreadyCompletedError / INVALID_BOOKING_STATE),
     so showing the button only invites an error. The rule is derived from the
     authoritative booking snapshot — outstanding balance AND a status that can
     still accept money — never from a client-side flag.
     This is the single place the rule lives; every console page calls it. */
  function canRecordPayment(booking) {
    if (!booking) return false;
    const status = String(booking.status || "").toUpperCase();
    if (status && PAYABLE_BOOKING_STATUSES.indexOf(status) === -1) return false;
    const paymentStatus = String(booking.payment_status || "").toUpperCase();
    if (paymentStatus === "PAID" || paymentStatus === "REFUNDED") return false;
    const due = Number(booking.amount_due != null ? booking.amount_due : 0);
    return Number.isFinite(due) && due > 0;
  }

  function paymentModal(booking, opts = {}) {
    opts = opts || {};
    const b = booking || {};
    const due = Number(b.amount_due != null ? b.amount_due : 0);
    const total = Number(b.total_amount != null ? b.total_amount : 0);
    const paid = Number(b.amount_paid != null ? b.amount_paid : 0);
    const currency = b.currency || "NGN";
    const guest = b.guest || {};
    const guestName = guest.full_name || b.guest_name ||
      ([guest.first_name, guest.last_name].filter(Boolean).join(" ") || "Guest");
    const rooms = (b.room_numbers && b.room_numbers.length)
      ? b.room_numbers.join(", ")
      : (b.room_type_name || "—");

    let latest = b;   // refreshed from every successful response
    let cashFingerprint = "", cashAttemptKey = "";

    return formModal({
      title: "Record payment",
      submitText: "Record payment",
      wide: false,
      fields: [
        {
          name: "amount", label: "Amount received", type: "number",
          required: true, step: "0.01", min: "1",
          value: due > 0 ? String(due) : "",
          placeholder: "0.00",
          help: "Enter exactly what the guest handed over. The server validates it against the outstanding balance.",
        },
        {
          name: "provider", label: "Payment method", type: "select",
          required: true, value: "CASH", options: OFFLINE_PROVIDERS,
        },
        {
          name: "notes", label: "Notes (optional)", type: "textarea",
          placeholder: "e.g. settled at the front desk, receipt issued",
        },
      ],
      onRender(panel) {
        if (!panel) return;
        const summary = document.createElement("div");
        summary.className = "pay-modal-summary";
        summary.innerHTML =
          '<div class="pay-modal-hero">' +
            '<span class="pay-modal-hero-label">Outstanding balance</span>' +
            '<span class="pay-modal-hero-amount" data-pay-due>' + JONE.esc(money(latest.amount_due, currency) || "₦0.00") + '</span>' +
          "</div>" +
          '<dl class="pay-modal-facts">' +
            fact("Booking", latest.booking_reference || "—") +
            fact("Guest", guestName) +
            fact("Contact", guest.phone || b.guest_phone || guest.email || b.guest_email || "—") +
            fact("Room", rooms) +
            fact("Stay", [
              latest.check_in ? JONE.formatDate(latest.check_in, "mid") : null,
              latest.check_out ? JONE.formatDate(latest.check_out, "mid") : null,
            ].filter(Boolean).join(" → ") || "—") +
            fact("Status", String(latest.status || "—").replace(/_/g, " ").toUpperCase()) +
            fact("Total", money(total, currency) || "—") +
            fact("Paid to date", money(paid, currency) || "₦0.00") +
          "</dl>";
        const drawerInfo = document.createElement("p");
        drawerInfo.className = "caption";
        drawerInfo.setAttribute("role", "status");
        drawerInfo.textContent = "Checking your open cash drawer…";
        summary.appendChild(drawerInfo);
        panel.insertBefore(summary, panel.querySelector("form"));
        deskCash.refresh().then((drawer) => {
          drawerInfo.textContent = drawer && drawer.reference
            ? "Cash will be recorded in your open drawer " + drawer.reference + "."
            : (deskCash.hasLoaded() ? "Open your own cash drawer before recording a cash payment." : "Could not check your cash drawer; retry before taking cash.");
        });
      },
      onSubmit: async (values) => {
        const payload = {
          booking_reference: b.booking_reference || b.reference,
          amount: String(values.amount),
          provider: values.provider,
          notes: values.notes || "",
        };
        if (!payload.booking_reference) throw new Error("This booking has no reference yet.");
        if (payload.provider === "CASH") {
          const drawer = await deskCash.refresh();
          if (!drawer || !drawer.reference) {
            throw new Error(deskCash.hasLoaded() ? "Open your own cash drawer before recording a cash payment." : "Could not check your cash drawer. Retry before taking cash.");
          }
          payload.cash_session_reference = drawer.reference;
          payload.include_unbilled = false;
          payload.stay_only = true;
          const fingerprint = JSON.stringify([payload.booking_reference, payload.amount, payload.provider, payload.notes, drawer.reference]);
          if (fingerprint !== cashFingerprint) {
            cashFingerprint = fingerprint;
            cashAttemptKey = (window.crypto && window.crypto.randomUUID) ? window.crypto.randomUUID() : (Date.now().toString(36) + "-" + Math.random().toString(36).slice(2));
          }
          payload.idempotency_key = cashAttemptKey;
        }
        const res = await window.API.recordPayment(payload);
        const data = (res && res.data) || {};
        // The backend snapshot is authoritative — never trust client arithmetic.
        if (data.booking) latest = Object.assign({}, latest, data.booking);
        if (typeof data.amount_paid === "string") latest.amount_paid = data.amount_paid;
        if (opts.onRecorded) {
          try { opts.onRecorded(latest, data); } catch (_) {}
        }
        return {
          message: data.replayed ? "This payment was already recorded; nothing was added twice." : (data.booking && Number(data.booking.amount_due) > 0
            ? "Payment recorded. Balance remaining: " + money(data.booking.amount_due, currency) + "."
            : "Payment recorded — this booking is now fully paid."),
        };
      },
    });
  }

  /* ======================================================================
     EXTEND STAY  —  shared by booking details, the guest's active stay and
     the reception desk.

     Verified endpoints:
       POST /api/admin/bookings/{lookup}/extend-quote/   { new_check_out | additional_nights }
       POST /api/admin/bookings/{lookup}/extend-stay/    { …, amount_paid, provider, notes }
       GET  /api/admin/bookings/{lookup}/extensions/

     The rules this screen exists to protect:
       · The guest KEEPS their physical room. If it is already reserved for any
         of the added nights the extension is refused and the conflicting room
         is named — the stay is never silently moved to another room.
       · The price is computed by the server from the rate already agreed on
         this booking. The browser never sends a price; it only reports the
         money actually handed over, and the server checks that figure too.
       · Nothing is recorded, and nothing is marked paid, until the server has
         confirmed the extension AND the payment inside one transaction. A
         failed attempt leaves no extension and no payment — so the desk can
         safely retry instead of having to unpick a half-extension.
     ====================================================================== */
  /* ======================================================================
     GUEST AMENITIES AT CHECK-IN — the missing "record what was handed over"

     Reported from the desk: "There's nowhere to record that tissue, brush,
     paste and soap has been given to the guest checking in." The Amenities
     screen existed, but nothing on the arrival path asked the question, so the
     four items went out of the drawer unrecorded.

     This is that missing step. It is a thin, honest front end over the
     endpoints that already exist — no new API and no second source of truth:

       GET  /api/admin/service-requests/reception/amenities/stock/
            what is actually on the Reception shelf right now
       GET  /api/admin/service-requests/reception/amenities/issues/?booking_id=
            what has already been recorded for THIS stay
       POST /api/admin/service-requests/reception/amenities/issue/
            one immutable issuance + one stock movement per item

     Rules kept:
       · only stock with Main Store issuance evidence at the Reception shelf
         is offered; other shelf balances are not available for hand-over;
       · a quantity can never exceed the shelf — the server checks again and
         its message is the one shown;
       · every line is submitted with a stable idempotency key
         (booking + room + item + service date), so a double tap or a lost reply can
         never record (or deduct) the same amenity twice;
       · a failure is reported as a failure. The modal stays open with the
         items that did go through listed, and nothing claims success.
     ====================================================================== */
  const AMENITY_STOCK_PATH = "/api/admin/service-requests/reception/amenities/stock/";
  const AMENITY_ISSUE_PATH = "/api/admin/service-requests/reception/amenities/issue/";
  const AMENITY_ISSUES_PATH = "/api/admin/service-requests/reception/amenities/issues/";

  /* The four basic amenities, recognised by SKU or name so the desk sees
     "Soap", not "AMN-SOAP (BAR)". Anything else on the Reception shelf is still
     listed — it is real stock and may be handed over too. */
  const BASIC_AMENITIES = [
    { key: "soap", label: "Soap", match: /soap/i },
    { key: "toothbrush", label: "Toothbrush", match: /brush/i },
    { key: "toothpaste", label: "Toothpaste", match: /paste/i },
    { key: "tissue", label: "Tissue", match: /tissue|tissue roll|toilet paper/i },
  ];

  /** Turn a Reception stock payload into the pickable shelf (pure). */
  function amenityIssueCatalogue(payload) {
    const rows = (payload && payload.balances) || [];
    return rows.map((row) => {
      const name = String(row.name || row.sku || "");
      const basic = BASIC_AMENITIES.find((b) => b.match.test(name) || b.match.test(String(row.sku || "")));
      return {
        item_id: row.item_id,
        sku: row.sku || "",
        name: basic ? basic.label : name,
        unit: row.base_unit || "",
        available: Number(row.quantity || 0),
        basic: !!basic,
        order: basic ? BASIC_AMENITIES.findIndex((b) => b.key === basic.key) : BASIC_AMENITIES.length,
      };
    })
      .filter((row) => row.item_id && row.available > 0)
      .sort((a, b) => (a.order - b.order) || a.name.localeCompare(b.name));
  }

  /** Idempotency key: one deliberate issuance per booking × item × day (pure). */
  function amenityIssueKey(bookingLookup, itemId, isoDate) {
    return "checkin:" + String(bookingLookup || "") + ":" + String(itemId || "") + ":" + String(isoDate || "");
  }

  /** Split the desk's picks into submittable lines and the problems with them
   *  (pure — no DOM, no network, so the rule itself is testable). */
  function amenityIssuePlan(catalogue, picks) {
    const byId = {};
    (catalogue || []).forEach((row) => { byId[String(row.item_id)] = row; });
    const lines = [];
    const problems = [];
    Object.keys(picks || {}).forEach((itemId) => {
      const wanted = Number(picks[itemId] || 0);
      if (!(wanted > 0)) return;
      const row = byId[String(itemId)];
      if (!row) {
        problems.push("That item is no longer on the Reception shelf — reload and try again.");
        return;
      }
      if (window.JONE.isWholeQuantityUnit && window.JONE.isWholeQuantityUnit(row.unit) && !Number.isInteger(wanted)) {
        problems.push("Enter a whole quantity of " + row.name + ".");
        return;
      }
      if (wanted > row.available) {
        problems.push("Only " + row.available + " " + (row.unit || "unit") + " of " + row.name +
          " are on the Reception shelf; " + wanted + " requested.");
        return;
      }
      lines.push({ item_id: row.item_id, quantity: wanted, name: row.name, unit: row.unit });
    });
    return { lines, problems };
  }

  /** What was already recorded for this booking, as "Soap ×2" strings (pure). */
  function amenityIssueSummary(issues) {
    const rows = DATA.rows(issues);
    if (!rows.length) return "";
    return rows.map((row) => (row.item_name || row.item_sku || "Item") + " \u00d7 " + window.JONE.trimQuantityValue(row.quantity)).join(", ");
  }

  /**
   * Open the record-what-was-handed-over dialog for one stay.
   * opts: { lookup | bookingReference, guestId, roomNumber, title, allowEmpty }
   * Resolves with { recorded, already, lines } or null when cancelled.
   */
  function amenityIssueModal(opts = {}) {
    opts = opts || {};
    const lookup = opts.lookup || opts.bookingReference || "";
    const toast = (msg, kind) => window.JONE.ui.toast(msg, kind);
    if (!lookup && !opts.guestId) {
      toast("This stay has no booking reference — amenities cannot be recorded against it.", "error");
      return Promise.resolve(null);
    }

    /* A failed booking-detail read must never be reported as "no guest
       record": the booking exists, the REQUEST failed (an expired session, a
       network blip, or a deployed API that is out of step with this frontend).
       Swallowing the rejection and letting the guestId guard below fire is
       exactly how the desk was told a booking had no guest when the real
       problem was the read. Report the real failure instead. */
    function bookingDetailFailed(err) {
      toast("The booking details could not be loaded: " +
        ((err && err.message) || "the request failed") +
        ". Refresh the page and try again.", "error");
      return null;
    }

    /* window.API.get resolves to the response ENVELOPE ({status, ok, data,
       message}), not to the payload — every read below needs the payload, so
       unwrap it exactly the way window.API.unwrap does. Reading the envelope
       as if it were the booking is how the desk was told "no guest record" on
       every click: the booking's fields live one level deeper, under data. */
    const payload = (res) => (window.API.unwrap
      ? window.API.unwrap(res)
      : (res && res.data !== undefined ? res.data : res));

    const detail = lookup
      ? window.API.get("/api/admin/bookings/" + encodeURIComponent(lookup) + "/")
          .then((res) => payload(res))
          .catch(bookingDetailFailed)
      : Promise.resolve(null);

    return detail.then((booking) => {
      /* A null booking from a lookup means the read failed and was already
         reported above — do not fall through to the guest checks. */
      if (lookup && booking === null) return null;
      const guestId = opts.guestId || (booking && booking.guest && booking.guest.id) || null;
      if (!guestId) {
        toast("This booking has no guest record — reload the page and try again.", "error");
        return null;
      }
      const assignments = (booking && booking.room_assignments) || [];
      const rooms = Array.from(new Set(assignments.map((a) => a.room_number).filter(Boolean)));
      const canChooseRoom = !opts.roomNumber && rooms.length > 1;
      const roomNumber = opts.roomNumber || (rooms.length===1 ? rooms[0] : "");
      const bookingId = booking && booking.id;

      return Promise.all([
        window.API.get(AMENITY_STOCK_PATH).then((res) => payload(res)).catch((err) => ({ error: err })),
        bookingId
          ? window.API.get(AMENITY_ISSUES_PATH + "?booking_id=" + encodeURIComponent(bookingId))
              .then((res) => payload(res))
              .catch(() => ({ results: [] }))
          : Promise.resolve({ results: [] }),
      ]).then(([stock, issues]) => {
        if (!stock || stock.error) {
          toast((stock && stock.error && stock.error.message) ||
            "The Reception amenity shelf could not be read.", "error");
          return null;
        }
        const catalogue = amenityIssueCatalogue(stock);
        const already = amenityIssueSummary(issues);

        if (!catalogue.length) {
          /* Never a fake tick-box: say exactly what is missing and where it is
             fixed, and offer the one screen that can fix it. */
          return window.JONE.ui.confirm({
            title: opts.title || "Record amenities given to the guest",
            message: "Reception has no eligible Main Store amenity stock to hand out yet. " +
              "The Store Keeper allocates soap, toothbrush, toothpaste and tissue to Reception on the " +
              "Amenities screen (Allocate tab)." + (already ? " Already recorded for this stay: " + already + "." : ""),
            confirmText: "Open Amenities",
            cancelText: "Close",
          }).then((go) => {
            if (go) window.location.href = "amenities.html";
            return null;
          });
        }

        const picks = {};
        const rowsHtml = catalogue.map((row, index) => (
          '<tr><td><strong>' + window.JONE.esc(row.name) + "</strong>" +
          (row.sku ? ' <span class="caption">' + window.JONE.esc(row.sku) + "</span>" : "") +
          '</td><td class="num">' + window.JONE.esc(String(row.available)) + " " + window.JONE.esc(row.unit) +
          '</td><td style="width:9rem;"><input class="input" type="number" min="0" step="' + (window.JONE.isWholeQuantityUnit(row.unit) ? '1' : '0.0001') + '" value="0" ' +
          'data-amenity-qty="' + row.item_id + '" aria-label="' +
          window.JONE.esc("Quantity of " + row.name + " given") + '"></td></tr>'
        )).join("");

        return window.JONE.dashboard.formModal({
          title: opts.title || "Record amenities given to the guest",
          wide: true,
          submitText: "Record amenities",
          fields: (canChooseRoom ? [{name:"room_number",label:"Physical room",type:"select",required:true,
            options:[{value:"",label:"Choose the room receiving amenities"}].concat(rooms.map((room)=>({value:room,label:room})))}] : []).concat([{
            name: "amenities",
            type: "custom",
            render(mount) {
              mount.innerHTML =
                (already ? '<p class="caption" style="margin:0 0 .5rem;">Recorded earlier for this stay: ' +
                  window.JONE.esc(already) + "</p>" : "") +
                '<div class="table-wrap"><table class="table"><thead><tr><th>Item</th>' +
                '<th class="num">Eligible from Main Store</th><th>Give now</th></tr></thead><tbody>' +
                rowsHtml + "</tbody></table></div>" +
                '<p class="hint" style="margin:.5rem 0 0;">Set how many of each item you handed to the guest. ' +
                "Leave the rest at 0. Each item is recorded once per room per day; the stock leaves Reception " +
                "and the issuance is kept in the amenity history.</p>";
              mount.querySelectorAll("[data-amenity-qty]").forEach((input) => {
                input.addEventListener("input", () => {
                  const id = input.getAttribute("data-amenity-qty");
                  picks[id] = input.value;
                });
                picks[input.getAttribute("data-amenity-qty")] = input.value;
              });
            },
            getValue() { return { amenities: Object.assign({}, picks) }; },
            validate() {
              const plan = amenityIssuePlan(catalogue, picks);
              if (plan.problems.length) return plan.problems[0];
              if (!plan.lines.length) return "Choose at least one amenity to record, or close this window.";
              return null;
            },
          }]),
          onSubmit(values) {
            const selectedRoom=values.room_number || roomNumber;
            const plan = amenityIssuePlan(catalogue, (values && values.amenities) || picks);
            if (!plan.lines.length || plan.problems.length) {
              throw new Error(plan.problems[0] || "Choose at least one amenity to record.");
            }
            const day = (window.JONE.todayISO && window.JONE.todayISO()) || new Date().toISOString().slice(0, 10);
            let recorded = 0;
            let existing = 0;
            const failed = [];

            /* Sequential, deliberately: each call moves real stock, and the desk
               reads one outcome per item rather than a race. */
            const run = (index) => {
              if (index >= plan.lines.length) {
                if (failed.length) {
                  throw new Error(
                    (recorded + existing ? (recorded + existing) + " recorded, but " : "") +
                    failed.length + " could not be recorded: " + failed.join("; ")
                  );
                }
                toast(recorded
                  ? recorded + " amenity item(s) recorded for " + (booking.guest_name || "the guest") + "."
                  : "Those amenities were already recorded for this stay today.", recorded ? "success" : "info");
                return { recorded, already: existing, lines: plan.lines };
              }
              const line = plan.lines[index];
              return window.API.post(AMENITY_ISSUE_PATH, {
                guest_id: guestId,
                booking_id: bookingId || null,
                room_number: selectedRoom,
                item_id: line.item_id,
                quantity: String(line.quantity),
                notes: "Handed over at check-in",
                idempotency_key: selectedRoom
                  ? "checkin-room:" + (booking.booking_reference || lookup || bookingId) + ":" + selectedRoom + ":" + line.item_id + ":" + day
                  : amenityIssueKey(lookup || bookingId, line.item_id, day),
              }).then((data) => {
                const issue = payload(data);
                if (issue && issue.created === false) existing += 1;
                else if (issue && issue.created === true) recorded += 1;
                else failed.push(line.name + ": the server did not confirm the issuance.");
                return run(index + 1);
              }).catch((err) => {
                failed.push(line.name + ": " + ((err && err.message) || "failed"));
                return run(index + 1);
              });
            };
            return run(0);
          },
        });
      });
    });
  }

  /* ======================================================================
     STAY EXTENSION — the pure rules behind the "Extend stay" dialog

     These were inline in the modal, where nothing could test them. Each one
     answers a question the desk actually asks, and each answer used to be
     decided in the middle of DOM code:

       extensionRequestPayload  what exactly goes to /extend-quote/ and
                                /extend-stay/ (a date OR a number of nights);
       extensionPaymentError    is the money handed over valid for this quote?
       extensionNotExtendable   why can this stay not be extended at all?

     Kept as plain functions so the browser and the test harness decide the same
     way — the reported failure ("the date and the nights are failing") could not
     be reproduced from either side while these rules were unreachable.
     ====================================================================== */
  function extensionRequestPayload(dateValue, nightsValue) {
    const date = String(dateValue || "").trim();
    const nightsText = String(nightsValue == null ? "" : nightsValue).trim();
    if (date) return { payload: { new_check_out: date }, mode: "date" };
    if (nightsText) {
      const nights = Number(nightsText);
      if (!isFinite(nights) || Math.floor(nights) !== nights) {
        return { error: "Enter a whole number of nights, e.g. 2." };
      }
      if (nights < 1) return { error: "An extension is at least one night." };
      if (nights > 365) return { error: "An extension cannot be longer than 365 nights." };
      return { payload: { additional_nights: nights }, mode: "nights" };
    }
    return { error: "Choose a new check-out date, or how many nights to add, first." };
  }

  /** The desk's money entry, checked against the server's own quote (pure). */
  function extensionPaymentError(paidRaw, extensionAmount) {
    const raw = String(paidRaw == null ? "" : paidRaw).trim();
    if (raw === "") return null;               // empty = "the guest paid the full cost"
    const paid = Number(raw);
    if (!isFinite(paid) || paid < 0) {
      return "Enter a valid amount received, or leave it empty to record the full cost.";
    }
    const total = Number(extensionAmount);
    if (isFinite(total) && paid > total + 0.0001) {
      return "The guest cannot pay more than the extension costs.";
    }
    return null;
  }

  /** Why the server says this stay cannot be extended (pure; "" when it can). */
  function extensionNotExtendable(history) {
    if (!history || typeof history !== "object") return "";
    if (history.can_extend === false) {
      return history.can_extend_reason ||
        "This stay cannot be extended. Check the booking's status and its assigned room.";
    }
    return "";
  }

  function extendStayModal(booking, opts = {}) {
    opts = opts || {};
    const b = booking || {};
    const lookup = b.booking_reference || b.reference || opts.lookup;
    if (!lookup) {
      JONE.ui.toast("This stay has no booking reference — it cannot be extended.", "error");
      return Promise.resolve(null);
    }
    const currency = b.currency || "NGN";
    const roomsText = (b.room_numbers && b.room_numbers.length)
      ? b.room_numbers.join(", ")
      : ((b.rooms || []).map((r) => (r && (r.room_number || r.number)) || "—").filter(Boolean).join(", ") || "—");

    return new Promise((resolve) => {
      const backdrop = document.createElement("div");
      backdrop.className = "modal";
      backdrop.innerHTML = '<div class="modal-backdrop" data-ex-cancel></div>';
      const panel = document.createElement("div");
      panel.className = "modal-panel modal-lg";
      panel.setAttribute("role", "dialog");
      panel.setAttribute("aria-modal", "true");

      const head = document.createElement("div");
      head.className = "modal-head";
      head.innerHTML = '<h3 style="font-size:var(--fs-md);"></h3>' +
        '<button class="btn-icon btn-ghost modal-close" type="button" data-ex-cancel aria-label="Close">' +
        JONE.icons.get("x") + "</button>";
      head.querySelector("h3").textContent = "Extend stay — " + lookup;

      const body = document.createElement("form");
      body.className = "modal-body";
      body.noValidate = true;
      body.innerHTML = [
        '<div class="review-section">',
        '  <h3 class="h4">Current stay</h3>',
        '  <div class="flex-between"><span class="muted">Room</span><span data-ex-room></span></div>',
        '  <div class="flex-between"><span class="muted">Check-in</span><span data-ex-checkin></span></div>',
        '  <div class="flex-between"><span class="muted">Current check-out</span><span><strong data-ex-checkout></strong></span></div>',
        '  <div class="flex-between" data-ex-original-row><span class="muted">Originally booked until</span><span data-ex-original></span></div>',
        "</div>",
        '<div class="field"><label class="field-label" for="ex-date">New check-out date</label>',
        '  <input class="input" id="ex-date" type="date" data-ex-date>',
        '  <div class="hint">The guest stays in the same room until this date. They check out on this date.</div></div>',
        '<div class="field"><label class="field-label" for="ex-nights">Or add nights instead</label>',
        '  <input class="input" id="ex-nights" type="number" min="1" max="365" step="1" placeholder="e.g. 2" data-ex-nights>',
        '  <div class="hint">Fill in the date OR the number of nights; the other box is cleared.</div>',
        '  <div class="field-error" data-ex-dates-error style="display:none;"></div></div>',
        '<div class="field"><label class="field-label" for="ex-rate-edit">Negotiated nightly rate (optional)</label>',
        '  <input class="input" id="ex-rate-edit" type="number" min="0" step="0.01" placeholder="Use the agreed booking rate" data-ex-rate-edit>',
        '  <div class="hint">Only authorised front-desk staff may change this. Leave blank to use the rate already agreed on the booking; the server recalculates every night and the total.</div></div>',
        '<div class="pay-modal-summary" data-ex-quote style="display:none;">',
        '  <div class="pay-modal-hero"><span class="pay-modal-hero-label">Cost of the extension</span>',
        '    <span class="pay-modal-hero-amount" data-ex-amount>—</span></div>',
        '  <dl class="pay-modal-facts">',
        '    <div class="pay-modal-fact"><dt>Extra nights</dt><dd data-ex-nightsout>—</dd></div>',
        '    <div class="pay-modal-fact"><dt>Rate per night</dt><dd data-ex-rate>—</dd></div>',
        '    <div class="pay-modal-fact"><dt>New check-out</dt><dd data-ex-newco>—</dd></div>',
        '    <div class="pay-modal-fact"><dt>Total nights</dt><dd data-ex-totalnights>—</dd></div>',
        '    <div class="pay-modal-fact"><dt>Balance on booking</dt><dd data-ex-due>—</dd></div>',
        "  </dl>",
        '  <details class="review-section" data-ex-breakdown-row style="margin-top:0.6rem;">',
        '    <summary class="h4" style="cursor:pointer;">Nightly breakdown</summary>',
        '    <div data-ex-breakdown style="margin-top:0.5rem;"></div>',
        "  </details>",
        '  <div class="field-error" data-ex-conflicts style="display:none;white-space:pre-line;"></div>',
        "</div>",
        '<div class="review-section" data-ex-settlement>',
        '  <h3 class="h4">How is the extension paid?</h3>',
        '  <div class="field"><label class="field-label" for="ex-mode">Settlement</label>',
        '    <select class="select" id="ex-mode" data-ex-mode>',
        '      <option value="PAID_FULL">Paid in full now</option>',
        '      <option value="PART_PAID">Part payment now, rest on the guest\u2019s bill</option>',
        '      <option value="ON_CREDIT">On credit \u2014 charge the guest\u2019s folio, collect later</option>',
        '    </select>',
        '    <div class="hint" data-ex-mode-hint>Records the full extension cost as received now.</div></div>',
        '  <div class="field" data-ex-paid-field><label class="field-label" for="ex-paid">Amount received</label>',
        '    <input class="input" id="ex-paid" type="number" min="0" step="0.01" placeholder="0.00" data-ex-paid>',
        '    <div class="hint">Exactly what the guest handed over. Leave it empty to record the full cost; enter less to record a part payment and leave the difference on the booking.</div></div>',
        '  <div class="field" data-ex-method-field><label class="field-label" for="ex-method">Payment method</label>',
        '    <select class="select" id="ex-method" data-ex-method></select></div>',
        '  <div class="alert" data-ex-credit-note hidden style="margin:0 0 0.4rem;background:var(--color-surface-alt,#edf2f7);color:inherit;border-radius:8px;padding:0.6rem 0.75rem;">',
        '    <strong>On credit:</strong> no payment is recorded now. The extension cost is posted to the guest\u2019s folio as an outstanding charge, and is collected through the guest\u2019s bill (check-out / record payment).',
        '  </div>',
        '</div>',
        '<div class="field"><label class="field-label" for="ex-notes">Notes (optional)</label>',
        '  <textarea class="textarea" id="ex-notes" rows="2" data-ex-notes placeholder="e.g. paid cash at the front desk"></textarea></div>',
        '<div class="field-error" data-ex-error style="display:none;font-weight:500;"></div>',
      ].join("");

      const foot = document.createElement("div");
      foot.style.cssText = "display:flex;gap:0.6rem;justify-content:flex-end;padding-top:0.5rem;";
      const cancel = document.createElement("button");
      cancel.type = "button"; cancel.className = "btn btn-outline"; cancel.textContent = "Cancel";
      cancel.setAttribute("data-ex-cancel", "");
      const submit = document.createElement("button");
      submit.type = "submit"; submit.className = "btn btn-accent";
      submit.textContent = "Confirm extension & record payment";
      submit.disabled = true;
      foot.appendChild(cancel); foot.appendChild(submit);
      body.appendChild(foot);

      panel.appendChild(head); panel.appendChild(body);
      backdrop.appendChild(panel);
      document.body.appendChild(backdrop);
      document.body.classList.add("modal-open");
      requestAnimationFrame(() => backdrop.classList.add("open"));
      JONE.icons.inject(panel);

      const q = (sel) => body.querySelector(sel);
      const currencyText = (v) => money(v, currency) || "—";

      q("[data-ex-room]").textContent = roomsText;
      q("[data-ex-checkin]").textContent = b.check_in ? JONE.formatDate(b.check_in, "mid") : "—";
      q("[data-ex-checkout]").textContent = b.check_out ? JONE.formatDate(b.check_out, "mid") : "—";
      /* The minimum is the day AFTER the current check-out: an extension that
         ends on the same day is not an extension. */
      if (b.check_out) q("[data-ex-date]").min = addDaysISO(b.check_out, 1);

      /* Issue 5: the settlement choice separates the extension from payment
         collection. "On credit" posts the extra nights to the guest's folio and
         records nothing as paid; the desk is never forced to take money inside
         this dialog. */
      const modeSelect = q("[data-ex-mode]");
      function extensionMode() {
        return (modeSelect && modeSelect.value) || "PAID_FULL";
      }
      function paintMode() {
        const mode = extensionMode();
        const onCredit = mode === "ON_CREDIT";
        const paidField = q("[data-ex-paid-field]");
        const methodField = q("[data-ex-method-field]");
        const creditNote = q("[data-ex-credit-note]");
        const hint = q("[data-ex-mode-hint]");
        if (paidField) paidField.hidden = onCredit;
        if (methodField) methodField.hidden = onCredit;
        if (creditNote) creditNote.hidden = !onCredit;
        if (hint) {
          hint.textContent = onCredit
            ? "The extra nights are added to the guest's bill as an unpaid charge. Nothing is marked paid."
            : mode === "PART_PAID"
              ? "Enter what the guest hands over now; the remainder stays on the booking and the guest's folio."
              : "Records the full extension cost as received now.";
        }
        submit.textContent = onCredit
          ? "Confirm extension on credit \u2014 charge folio"
          : "Confirm extension & record payment";
      }
      if (modeSelect) modeSelect.addEventListener("change", paintMode);
      paintMode();

      const methodSelect = q("[data-ex-method]");
      OFFLINE_PROVIDERS.forEach((p) => {
        const o = document.createElement("option");
        o.value = p.value; o.textContent = p.label;
        methodSelect.appendChild(o);
      });
      methodSelect.value = "CASH";

      let quote = null;       // the last server quote that priced successfully
      let quoting = false;    // an in-flight quote request
      let history = null;     // { original_check_out, count, can_extend, ... }
      /* The last reason the server gave for refusing to price the extension. Kept
         so pressing Confirm without a price repeats THAT reason instead of
         blaming the empty form ("choose a date first") when a date was chosen and
         the server refused it — the reported "it just says it can't be extended". */
      let lastQuoteError = "";
      /* A stay the server says cannot be extended at all (wrong status, no
         assigned room): its reason must survive later typing attempts. */
      let blockedReason = "";
      /* One retry key per quoted set of dates/rate. The Confirm body stays the
         documented contract; the key travels in the Idempotency-Key header so
         a double click or a lost response cannot take the money twice. */
      let retryKey = "", retrySignature = "", activeSignature = "";

      function newRetryKey() {
        const suffix = (window.crypto && window.crypto.randomUUID)
          ? window.crypto.randomUUID()
          : Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
        return "extend-stay-" + suffix;
      }
      function quotedRequest() {
        const request = extensionRequestPayload(q("[data-ex-date]").value, q("[data-ex-nights]").value);
        const payload = request.error ? null : Object.assign({}, request.payload);
        const rate = String(q("[data-ex-rate-edit]").value || "").trim();
        if (payload && rate !== "") payload.nightly_rate = rate;
        return { request, payload, signature: payload ? JSON.stringify(payload) : "" };
      }
      function ensureRetryKey(signature) {
        if (!retryKey || retrySignature !== signature) {
          retryKey = newRetryKey();
          retrySignature = signature;
        }
        return retryKey;
      }

      function showError(msg) {
        const box = q("[data-ex-error]");
        if (!box) return;
        if (msg) { box.textContent = msg; box.style.display = "block"; }
        else { box.textContent = ""; box.style.display = "none"; }
      }
      function paintQuote() {
        const box = q("[data-ex-quote]");
        if (!quote) { box.style.display = "none"; submit.disabled = true; return; }
        box.style.display = "";
        q("[data-ex-amount]").textContent = currencyText(quote.extension_amount);
        q("[data-ex-nightsout]").textContent = quote.additional_nights + " night" + (quote.additional_nights === 1 ? "" : "s");
        q("[data-ex-rate]").textContent = currencyText(quote.nightly_rate) +
          " × " + (quote.number_of_rooms || 1) + " room" + (quote.number_of_rooms === 1 ? "" : "s");
        q("[data-ex-newco]").textContent = JONE.formatDate(quote.new_check_out, "mid");
        q("[data-ex-totalnights]").textContent = quote.total_nights_after_extension + " nights";
        q("[data-ex-due]").textContent = currencyText(quote.amount_due_before_extension);
        const breakdownBox = q("[data-ex-breakdown]");
        if (breakdownBox) {
          const rows = Array.isArray(quote.nightly_breakdown) ? quote.nightly_breakdown : [];
          breakdownBox.innerHTML = rows.length
            ? '<table class="table" style="width:100%;"><thead><tr><th>Night</th><th>Date</th><th>Rate × rooms</th><th>Amount</th></tr></thead><tbody>' +
              rows.map(function (row) {
                return "<tr><td>" + JONE.esc(row.night_number || "") + "</td><td>" +
                  JONE.esc(row.date ? JONE.formatDate(row.date, "mid") : "") + "</td><td>" +
                  JONE.esc(currencyText(row.nightly_rate)) + " × " + JONE.esc(row.rooms || quote.number_of_rooms || 1) +
                  "</td><td>" + JONE.esc(currencyText(row.amount)) + "</td></tr>";
              }).join("") + "</tbody></table>"
            : '<p class="muted">This deployment did not return a per-night breakdown. The server total above remains authoritative.</p>';
        }
        const conflicts = q("[data-ex-conflicts]");
        if (quote.conflicts && quote.conflicts.length) {
          conflicts.textContent = quote.conflicts.join("\n");
          conflicts.style.display = "block";
        } else {
          conflicts.textContent = ""; conflicts.style.display = "none";
        }
        submit.disabled = !quote.available;
      }

      /* A quote is a preview, recomputed on every keystroke: the desk sees the
         real cost and the real conflict before committing anything. */
      async function refreshQuote() {
        if (blockedReason) { quote = null; paintQuote(); return; }
        const prepared = quotedRequest();
        if (prepared.request.error) { quote = null; activeSignature = ""; paintQuote(); showError(""); return; }
        if (quoting) return;
        const signature = prepared.signature;
        quoting = true;
        submit.disabled = true;
        try {
          const res = await window.API.quoteStayExtension(lookup, prepared.payload);
          quote = (res && res.data) || null;
          activeSignature = quote ? signature : "";
          if (quote) ensureRetryKey(signature);
          /* The desk is told why the guest's own room cannot be extended into —
             naming the conflicting room beats a bare "unavailable". */
          showError("");
          lastQuoteError = "";
          const datesErr = q("[data-ex-dates-error]");
          if (datesErr) { datesErr.textContent = ""; datesErr.style.display = "none"; }
          if (quote) {
            q("[data-ex-paid]").placeholder = quote.extension_amount || "0.00";
            if (!q("[data-ex-paid]").value) q("[data-ex-paid]").value = "";
          }
        } catch (err) {
          quote = null;
          activeSignature = "";
          const msg = (err && err.message) || "The extension could not be priced.";
          lastQuoteError = msg;
          const datesErr = q("[data-ex-dates-error]");
          if (datesErr) { datesErr.textContent = msg; datesErr.style.display = "block"; }
          showError("");
        } finally {
          quoting = false;
          paintQuote();
        }
      }

      let timer = null;
      function scheduleQuote() { clearTimeout(timer); timer = setTimeout(refreshQuote, 250); }
      q("[data-ex-date]").addEventListener("input", () => {
        q("[data-ex-nights]").value = "";
        scheduleQuote();
      });
      q("[data-ex-nights]").addEventListener("input", () => {
        q("[data-ex-date]").value = "";
        scheduleQuote();
      });
      q("[data-ex-rate-edit]").addEventListener("input", () => scheduleQuote());

      // Original check-out, straight from the server's extension history.
      (async () => {
        try {
          const res = await window.API.listStayExtensions(lookup);
          history = (res && res.data) || null;
          if (history && history.original_check_out && history.count > 0) {
            const row = q("[data-ex-original-row]");
            if (row) row.style.display = "";
            q("[data-ex-original]").textContent = JONE.formatDate(history.original_check_out, "mid");
          }
        } catch (_) { /* history is context, not a gate */ }
        /* The history call also reports whether this stay may be extended at
           all (status, assigned room). Saying so BEFORE the desk types a date
           beats a refusal after it: the same answer used to cost a round trip
           and looked like the date was being rejected. */
        const notExtendable = extensionNotExtendable(history);
        if (notExtendable) {
          blockedReason = notExtendable;
          const datesErr = q("[data-ex-dates-error]");
          if (datesErr) { datesErr.textContent = notExtendable; datesErr.style.display = "block"; }
          ["[data-ex-date]", "[data-ex-nights]", "[data-ex-rate-edit]", "[data-ex-paid]"].forEach((sel) => {
            const el = q(sel);
            if (el) el.disabled = true;
          });
          submit.disabled = true;
        }
      })();

      let closed = false;
      function close(result) {
        if (closed) return;
        closed = true;
        clearTimeout(timer);
        document.removeEventListener("keydown", onKey);
        backdrop.remove();
        if (!document.querySelector(".modal.open")) document.body.classList.remove("modal-open");
        resolve(result || null);
      }
      function onKey(e) { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(null); } }
      document.addEventListener("keydown", onKey);
      backdrop.addEventListener("click", (e) => { if (e.target.closest("[data-ex-cancel]")) close(null); });

      body.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!JONE.guardSubmit(submit)) return;
        showError("");
        if (!quote) {
          showError(blockedReason || lastQuoteError ||
            "Choose a new check-out date, or how many nights to add, first.");
          JONE.releaseGuard(submit);
          return;
        }
        if (!quote.available) {
          showError((quote.conflicts || ["The room is not free for the added nights."]).join("\n"));
          JONE.releaseGuard(submit);
          return;
        }
        /* The same rule as the quote, re-applied so a stale field cannot slip a
           different date/night count past the price the desk was shown. */
        const prepared = quotedRequest();
        const request = prepared.request;
        if (request.error) {
          showError(request.error);
          JONE.releaseGuard(submit);
          return;
        }
        if (!quote || activeSignature !== prepared.signature) {
          showError("The dates or rate changed. Wait for the updated server price before confirming.");
          scheduleQuote();
          JONE.releaseGuard(submit);
          return;
        }
        const payload = Object.assign({}, prepared.payload);
        const mode = extensionMode();
        const onCredit = mode === "ON_CREDIT";
        const paidRaw = String(q("[data-ex-paid]").value || "").trim();
        if (onCredit) {
          /* Nothing is collected in this dialog: the extra nights are billed to
             the guest's folio and settled later through the guest's bill. */
          payload.on_credit = true;
        } else {
          if (paidRaw !== "") {
            const moneyProblem = extensionPaymentError(paidRaw, quote.extension_amount);
            if (moneyProblem) {
              showError(moneyProblem + " (" + currencyText(quote.extension_amount) + ")");
              JONE.releaseGuard(submit);
              return;
            }
            payload.amount_paid = paidRaw;
          }
          payload.provider = q("[data-ex-method]").value || "CASH";
        }
        payload.notes = String(q("[data-ex-notes]").value || "").trim();

        submit.disabled = true;
        try {
          const received = onCredit ? 0 : (paidRaw === "" ? Number(quote.extension_amount) : Number(paidRaw));
          if (!onCredit && payload.provider === "CASH" && received > 0) {
            const drawer = await deskCash.refresh();
            if (!drawer || !drawer.reference) {
              const drawerError = new Error(deskCash.hasLoaded() ? "Open your own cash drawer before recording cash for this extension." : "Could not check your cash drawer. Retry before taking cash.");
              drawerError.status = 400; // locally rejected before submitting anything
              throw drawerError;
            }
            payload.cash_session_reference = drawer.reference;
          }
          const res = await window.API.extendStay(lookup, payload, {
            headers: { "Idempotency-Key": ensureRetryKey(activeSignature) }
          });
          const data = (res && res.data) || {};
          JONE.ui.toast(res && res.message ? res.message : "Stay extended.", "success");
          if (opts.onExtended) {
            try { opts.onExtended(data.booking || null, data.extension || null); } catch (_) {}
          }
          close(data);
        } catch (err) {
          /* Nothing was written — the server does the whole extension in one
             transaction — so the desk can correct the figure and try again
             instead of having to undo a half-recorded extension. */
          if (err && err.status === 403) {
            showError(onCredit
              ? "You do not have permission to extend a stay on credit. Ask a manager or administrator."
              : "You do not have permission to extend a stay and take payment for it. Ask a manager or administrator.");
          } else if (!err || !err.status || err.status >= 500 || err.status === 408 || err.status === 429) {
            showError("The extension outcome is unknown. Check the booking and payment records before retrying with the same details; do not take cash again.");
          } else {
            showError(err.message || "The extension was rejected. Check its details before retrying.");
          }
          submit.disabled = false;
        } finally {
          JONE.releaseGuard(submit);
        }
      });

      const dateInput = q("[data-ex-date]");
      if (dateInput) dateInput.focus();
    });
  }

  /* Calendar arithmetic on plain ISO dates (no timezone drift, no library):
     "the day after" is what the minimum extension date has to be. */
  function addDaysISO(isoDate, days) {
    const value = String(isoDate || "").slice(0, 10);
    const parts = value.split("-").map(Number);
    if (parts.length !== 3 || parts.some(isNaN)) return "";
    const d = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2]));
    if (isNaN(d.getTime())) return "";
    d.setUTCDate(d.getUTCDate() + Number(days || 0));
    return d.toISOString().slice(0, 10);
  }

  function fact(label, value) {
    return '<div class="pay-modal-fact"><dt>' + JONE.esc(label) + "</dt><dd>" +
      JONE.esc(value == null || value === "" ? "—" : String(value)) + "</dd></div>";
  }

  /* ======================================================================
     STAFF PROFILE MODAL — complete, credential-free staff card.
     Data: GET /api/admin/users/staff/{id}/ (admins + managers see everyone,
     receptionists only themselves). Nothing is invented client-side.
     ====================================================================== */
  async function staffProfileModal(userId, opts = {}) {
    opts = opts || {};
    openPanel("Loading profile…", '<div class="loading-block"><div class="spinner" role="status"></div></div>');
    let profile;
    try {
      const res = await window.API.getStaffProfile(userId);
      profile = (res && res.data) || {};
    } catch (err) {
      closePanel();
      JONE.ui.toast((err && err.message) || "This staff profile couldn't be loaded.", "error");
      return null;
    }
    const stats = profile.stats || {};
    const fullName = profile.full_name ||
      ([profile.first_name, profile.last_name].filter(Boolean).join(" ") || profile.email || "Staff member");
    const body =
      '<div class="profile-card">' +
        '<div class="profile-identity">' +
          (profile.profile_image_url
            ? '<img class="profile-photo profile-photo-viewer" src="' + JONE.esc(profile.profile_image_url) + '" alt="Profile photo of ' + JONE.esc(fullName) + '" loading="lazy" tabindex="0" role="button" aria-label="View larger profile photo of ' + JONE.esc(fullName) + '" data-profile-lightbox>'
            : '<div class="profile-photo profile-photo-fallback">' + JONE.esc(JONE.initials(fullName)) + "</div>") +
          '<div class="profile-identity-text">' +
            '<h3>' + JONE.esc(fullName) + "</h3>" +
            '<p class="muted">' + JONE.esc(profile.email || "—") + "</p>" +
            '<div class="profile-tags">' +
              statusPill(profile.role || "—", String(profile.role_label || profile.role || "").toUpperCase()) +
              statusPill(profile.is_active ? "active" : "inactive",
                         profile.is_active ? "ACTIVE" : "DEACTIVATED") +
              (profile.email_verified ? "" : statusPill("pending", "EMAIL UNVERIFIED")) +
            "</div>" +
          "</div>" +
        "</div>" +
        '<dl class="profile-grid">' +
          row("Phone", profile.phone) +
          row("Role", profile.role_label || profile.role) +
          row("Account status", profile.is_active ? "Active" : "Deactivated") +
          row("Email verified", profile.email_verified ? "Yes" : "No") +
          row("Staff member", profile.is_staff_member ? "Yes" : "No") +
          row("Date joined", profile.date_joined ? JONE.formatDateTime(profile.date_joined) : "—") +
          row("Last login", profile.last_login ? JONE.formatDateTime(profile.last_login) : "—") +
          row("Last updated", profile.updated_at ? JONE.formatDateTime(profile.updated_at) : "—") +
        "</dl>" +
        '<div class="profile-stats">' +
          stat("Bookings created", stats.bookings_created) +
          stat("Payments recorded", stats.payments_recorded) +
          stat("Actions logged", stats.actions_logged) +
          stat("Last action", stats.last_action_at ? JONE.formatDate(stats.last_action_at, "mid") : "—") +
        "</div>" +
      "</div>";

    const actions = [];
    if (opts.canManage && profile.is_active) {
      actions.push('<button class="btn btn-sm btn-outline" data-sp-edit>Edit</button>');
      actions.push('<button class="btn btn-sm btn-danger" data-sp-deactivate>Deactivate</button>');
    } else if (opts.canManage && !profile.is_active) {
      actions.push('<button class="btn btn-sm btn-outline" data-sp-edit>Edit</button>');
      actions.push('<button class="btn btn-sm btn-accent" data-sp-activate>Activate</button>');
    }
    actions.push('<button class="btn btn-sm btn-ghost" data-sp-close>Close</button>');

    openPanel(fullName, body, actions.join(""), "modal-lg");

    const panel = lastPanel;
    if (!panel) return profile;
    const profilePhoto = panel.querySelector("[data-profile-lightbox]");
    if (profilePhoto) {
      const showProfilePhoto = (event) => {
        event.preventDefault(); event.stopPropagation();
        if (window.JONE && JONE.ui && JONE.ui.lightbox) JONE.ui.lightbox.open([{src: profilePhoto.currentSrc || profilePhoto.src, caption: profilePhoto.alt}], 0);
      };
      profilePhoto.addEventListener("click", showProfilePhoto);
      profilePhoto.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") showProfilePhoto(event); });
      profilePhoto.addEventListener("error", () => { const fallback=document.createElement("div"); fallback.className="profile-photo profile-photo-fallback"; fallback.textContent=JONE.initials(fullName); fallback.setAttribute("aria-label","No profile photo available"); profilePhoto.replaceWith(fallback); }, {once:true});
    }
    const editBtn = panel.querySelector("[data-sp-edit]");
    if (editBtn) {
      editBtn.addEventListener("click", async () => {
        closePanel();
        const ok = await editStaffModal(profile);
        if (ok && opts.onChanged) opts.onChanged();
      });
    }
    const deactivate = panel.querySelector("[data-sp-deactivate]");
    if (deactivate) {
      deactivate.addEventListener("click", async () => {
        const ok = await JONE.ui.confirm({
          title: "Deactivate this account?",
          message: fullName + " will lose dashboard access immediately. Their history is kept.",
          confirmText: "Deactivate", danger: true,
        });
        if (!ok) return;
        await setStaffActive(deactivate, profile, false, opts);
      });
    }
    const activate = panel.querySelector("[data-sp-activate]");
    if (activate) {
      activate.addEventListener("click", () => setStaffActive(activate, profile, true, opts));
    }
    const closeBtn = panel.querySelector("[data-sp-close]");
    if (closeBtn) closeBtn.addEventListener("click", closePanel);
    return profile;
  }

  function row(label, value) {
    return '<div class="profile-row"><dt>' + JONE.esc(label) + "</dt><dd>" +
      JONE.esc(value == null || value === "" ? "—" : String(value)) + "</dd></div>";
  }
  function stat(label, value) {
    return '<div class="profile-stat"><span class="profile-stat-value">' +
      JONE.esc(value == null ? "—" : String(value)) + "</span><span class=\"profile-stat-label\">" +
      JONE.esc(label) + "</span></div>";
  }

  async function setStaffActive(btn, profile, active, opts) {
    if (!JONE.guardSubmit(btn)) return;
    try {
      await window.API.update("users", profile.id, { is_active: active });
      JONE.ui.toast(active ? "Account reactivated." : "Account deactivated.", "success");
      closePanel();
      if (opts && opts.onChanged) opts.onChanged();
    } catch (err) {
      JONE.releaseGuard(btn);
      JONE.ui.toast((err && err.message) || "The account couldn't be updated.", "error");
    }
  }

  /** Edit a staff account (admin only). Reuses formModal so validation and
      backend field errors behave exactly like the rest of the console. */
  function editStaffModal(profile) {
    return formModal({
      title: "Edit staff account",
      submitText: "Save changes",
      values: profile,
      fields: [
        { name: "first_name", label: "First name", type: "text", required: true },
        { name: "last_name", label: "Last name", type: "text", required: true },
        { name: "phone", label: "Phone", type: "tel" },
        {
          name: "role", label: "Role", type: "select", required: true,
          options: [
            { value: "GENERAL_MANAGER", label: "General Manager" },
            { value: "ACCOUNTANT", label: "Accountant" },
            { value: "PROCUREMENT_OFFICER", label: "Admin Manager/Procurement" },
            { value: "CHEF", label: "Chefs" },
            { value: "KITCHEN_ASSISTANT", label: "Kitchen Assistant" },
            { value: "WAITER", label: "Waiters/Waitresses" },
            { value: "PORTER", label: "Porters" },
            { value: "RECEPTIONIST", label: "Receptionist" },
            { value: "HOUSEKEEPING", label: "Housekeepers" },
            { value: "STOREKEEPER", label: "Store Keeper" },
            { value: "SECURITY", label: "Security" },
          ],
        },
      ],
      onSubmit: async (values) => {
        await window.API.update("users", profile.id, values);
        return { message: "Staff account updated." };
      },
    });
  }

  /* ======================================================================
     VIEW ROOMS — the room-type "View Rooms" action.
     Reuses GET /api/admin/rooms/?room_type={id} (staff may read) so no new
     endpoint is needed; the list is the backend's own inventory.
     ====================================================================== */
  async function roomTypeRoomsModal(roomType, opts = {}) {
    const rt = roomType || {};
    openPanel("Rooms — " + (rt.name || "Room type"),
      '<div class="loading-block"><div class="spinner" role="status"></div><p class="muted">Loading rooms…</p></div>');
    let rooms = [];
    try {
      const res = await window.API.list("rooms", {
        room_type: rt.id || rt.slug, page_size: 200,
      });
      rooms = window.API.normalizeList(res.data, res.pagination).items ||
        (res.data && res.data.results) || res.data || [];
    } catch (err) {
      closePanel();
      JONE.ui.toast((err && err.message) || "The rooms for this room type couldn't be loaded.", "error");
      return;
    }
    const body = rooms.length
      ? '<div class="room-board">' + rooms.map((r) => {
          const status = String(r.status || "").toLowerCase().replace(/_/g, " ");
          const hk = r.housekeeping_status ? String(r.housekeeping_status).toLowerCase().replace(/_/g, " ") : "";
          return '<div class="room-tile">' +
            '<div class="room-no">' + JONE.esc(r.room_number) + "</div>" +
            '<div class="room-type">' + (r.floor ? "Floor " + JONE.esc(r.floor) : "") + "</div>" +
            statusPill(r.status || "unknown", status.toUpperCase()) +
            (hk ? '<div class="room-type" style="margin-top:0.3rem;">Housekeeping: ' + JONE.esc(hk) + "</div>" : "") +
            (r.is_active ? "" : '<div class="room-type" style="color:var(--color-danger);">Retired</div>') +
            "</div>";
        }).join("") + "</div>"
      : '<div class="empty-state"><span data-icon="bed"></span><h2 class="h3">No rooms yet</h2>' +
        "<p>No physical rooms have been added to this room type yet.</p></div>";
    openPanel("Rooms — " + (rt.name || "Room type"),
      '<p class="muted" style="margin-bottom:0.9rem;">' + rooms.length + " room" +
      (rooms.length === 1 ? "" : "s") + " in " + JONE.esc(rt.name || "this type") + ".</p>" + body,
      '<button class="btn btn-sm btn-ghost" data-rt-rooms-close>Close</button>', "modal-lg");
    const panel = lastPanel;
    const closeBtn = panel && panel.querySelector("[data-rt-rooms-close]");
    if (closeBtn) closeBtn.addEventListener("click", closePanel);
    if (panel) JONE.icons.inject(panel);
  }

  /* ======================================================================
     GUEST PROFILE MODAL — complete guest record + stay history.
     Uses GET /api/admin/guests/{id}/ (role-aware: the ID number is masked
     for receptionists by the backend; the frontend never un-masks it).
     ====================================================================== */
  async function guestProfileModal(guestId, opts = {}) {
    opts = opts || {};
    openPanel("Guest profile", '<div class="loading-block"><div class="spinner" role="status"></div></div>');
    let g;
    try {
      const res = await window.API.getOne("guests", guestId);
      g = (res && res.data) || {};
    } catch (err) {
      closePanel();
      JONE.ui.toast((err && err.message) || "This guest profile couldn't be loaded.", "error");
      return null;
    }
    const name = g.full_name || ([g.first_name, g.last_name].filter(Boolean).join(" ") || "Guest");
    const location = [g.city, g.state, g.country].filter(Boolean).join(", ");
    const history = g.bookings || [];
    const body =
      '<div class="profile-card">' +
        '<div class="profile-identity">' +
          '<div class="profile-photo profile-photo-fallback">' + JONE.esc(JONE.initials(name)) + "</div>" +
          '<div class="profile-identity-text"><h3>' + JONE.esc(name) + "</h3>" +
            '<p class="muted">' + JONE.esc([g.email, g.phone].filter(Boolean).join(" · ") || "—") + "</p>" +
            '<div class="profile-tags">' +
              statusPill("checked_in", (g.bookings_count != null ? g.bookings_count : history.length) +
                " booking" + ((g.bookings_count != null ? g.bookings_count : history.length) === 1 ? "" : "s")) +
              (g.has_account ? statusPill("confirmed", "HAS ACCOUNT") : statusPill("pending", "NO ACCOUNT")) +
            "</div>" +
          "</div>" +
        "</div>" +
        '<dl class="profile-grid">' +
          row("Email", g.email) +
          row("Phone", g.phone) +
          row("Address", [g.address, location].filter(Boolean).join(", ")) +
          row("ID type", g.identification_type_label || g.identification_type) +
          row("ID number", g.identification_number || "—") +
          row("Guest since", g.created_at ? JONE.formatDate(g.created_at, "mid") : "—") +
          row("Last booking", g.last_booking_at ? JONE.formatDateTime(g.last_booking_at) : "—") +
          row("Special requests", g.special_requests) +
          row("Total paid", money(g.total_spent, "NGN")) +
          row("Outstanding", money(g.outstanding_balance, "NGN")) +
        "</dl>" +
      "</div>" +
      '<h4 class="profile-section-title">Booking &amp; stay history</h4>' +
      (history.length
        ? '<div class="table-wrap"><table class="table"><thead><tr>' +
            "<th>Reference</th><th>Room</th><th>Stay</th><th>Total</th><th>Paid</th><th>Status</th>" +
          "</tr></thead><tbody>" + history.map((b) =>
            "<tr>" +
              '<td><a href="booking-details.html?ref=' + encodeURIComponent(b.booking_reference) + '">' +
                JONE.esc(b.booking_reference) + "</a></td>" +
              "<td>" + JONE.esc((b.room_numbers && b.room_numbers.length)
                ? b.room_numbers.join(", ") : (b.room_type_name || "—")) +
                (b.room_type_name ? '<div class="caption">' + JONE.esc(b.room_type_name) + "</div>" : "") +
              "</td>" +
              "<td>" + JONE.esc([
                b.check_in ? JONE.formatDate(b.check_in, "mid") : "",
                b.check_out ? JONE.formatDate(b.check_out, "mid") : "",
              ].filter(Boolean).join(" → ")) +
              (b.nights ? '<div class="caption">' + b.nights + " night" + (b.nights === 1 ? "" : "s") + "</div>" : "") +
              "</td>" +
              '<td class="num">' + JONE.esc(money(b.total_amount, b.currency) || "—") + "</td>" +
              '<td class="num">' + JONE.esc(money(b.amount_paid, b.currency) || "₦0.00") + "</td>" +
              "<td>" + statusPill(b.status) + "</td>" +
            "</tr>").join("") + "</tbody></table></div>"
        : '<div class="empty-state"><span data-icon="calendar"></span><h2 class="h3">No bookings yet</h2>' +
          "<p>This guest has no recorded stays.</p></div>");
    openPanel(name, body, '<button class="btn btn-sm btn-ghost" data-gp-close>Close</button>', "modal-lg");
    const panel = lastPanel;
    const closeBtn = panel && panel.querySelector("[data-gp-close]");
    if (closeBtn) closeBtn.addEventListener("click", closePanel);
    if (panel) JONE.icons.inject(panel);
    return g;
  }

  /* A booking reference inside the payment panel is a link to the booking
     screen, so it follows the same two rules as every other booking link: this
     department may open that page (the access registry above) AND the server
     grants booking data. The hand-written role list that used to sit here
     refused a general manager and a front desk supervisor the very link a
     receptionist was shown. */
  function canOpenPaymentBooking() {
    const auth = window.Auth;
    return !!(auth && auth.hasCapability && canOpenPage("booking-details.html") &&
      (auth.hasCapability("booking.read") || auth.hasCapability("booking.manage")));
  }

  /* ----------------------------------------------------------------------
     Payment detail panel (the payments table's "View" action).

     Shows the complete payment record the backend returns — reference,
     booking, guest, method, channel, status, gateway response, transaction id,
     timestamps, staff member and notes. No card details exist in the API and
     none are displayed. The list row is shown immediately so the panel is
     never blank, then refreshed from the detail endpoint.
     ---------------------------------------------------------------------- */
  function paymentDetailBody(p) {
    p = p || {};
    const provider = String(p.provider || "").replace(/_/g, " ").toLowerCase();
    const title = p.reference || "Payment";
    return (
      '<div class="profile-card">' +
        '<div class="profile-identity">' +
          '<div class="profile-identity-text">' +
            "<h3>" + JONE.esc(money(p.amount, p.currency) || "—") + "</h3>" +
            '<p class="muted">' + JONE.esc(title) + "</p>" +
            '<div class="profile-tags">' + statusPill(p.status) +
              (provider ? statusPill("confirmed", provider.toUpperCase()) : "") +
            "</div>" +
          "</div>" +
        "</div>" +
        '<dl class="profile-grid">' +
          row("Guest", p.guest_name) +
          row("Booking", p.booking_reference) +
          row("Method", provider) +
          row("Channel", p.channel) +
          row("Status", p.status) +
          row("Amount", money(p.amount, p.currency)) +
          row("Paid at", p.paid_at ? JONE.formatDateTime(p.paid_at) : "—") +
          row("Recorded", p.created_at ? JONE.formatDateTime(p.created_at) : "—") +
          row("Transaction ID", p.transaction_id) +
          row("Recorded by", p.staff_email) +
          row("Gateway response", p.gateway_response) +
          row("Notes", p.notes) +
        "</dl>" +
      "</div>"
    );
  }

  async function paymentDetailPanel(paymentId, rowData) {
    const initial = rowData || {};
    const heading = "Payment " + (initial.reference || "");
    openPanel(
      heading.trim(),
      rowData
        ? paymentDetailBody(initial)
        : '<div class="loading-block"><div class="spinner" role="status"></div></div>',
      '<button class="btn btn-sm btn-ghost" data-pd-close>Close</button>' +
      (initial.booking_reference && canOpenPaymentBooking()
        ? ' <a class="btn btn-sm btn-outline" href="booking-details.html?ref=' +
          encodeURIComponent(initial.booking_reference) + '">Open booking</a>'
        : "")
    );
    const wire = () => {
      const panel = lastPanel;
      if (!panel) return;
      const close = panel.querySelector("[data-pd-close]");
      if (close) close.addEventListener("click", closePanel);
      JONE.icons.inject(panel);
    };
    wire();

    let payment = initial;
    try {
      const res = await window.API.getOne("payments", paymentId);
      payment = Object.assign({}, initial, (res && res.data) || {});
    } catch (err) {
      if (!rowData) {
        closePanel();
        JONE.ui.toast((err && err.message) || "This payment couldn't be loaded.", "error");
        return null;
      }
      // The row we already have is authoritative enough to keep on screen.
    }
    const body = lastPanel && lastPanel.querySelector("[data-panel-body]");
    if (body) {
      body.innerHTML = paymentDetailBody(payment);
      JONE.icons.inject(body);
    }
    return payment;
  }

  /* ======================================================================
     Minimal generic panel host for the read-only dialogs above.
     Uses the same .modal markup + focus handling as formModal so the look,
     the escape/backdrop behaviour and mobile rendering stay identical.
     ====================================================================== */
  let lastPanel = null;
  function closePanel() {
    if (panelHost) {
      panelHost.remove();
      panelHost = null;
      lastPanel = null;
      document.body.classList.remove("modal-open");
      document.removeEventListener("keydown", panelKeydown, true);
    }
  }
  let panelHost = null;
  function panelKeydown(e) {
    // A top-level image viewer owns Escape while it is open; do not close the
    // underlying staff profile panel at the same time.
    if (e.key === "Escape" && !(JONE.ui && JONE.ui.lightbox && JONE.ui.lightbox.wrap && JONE.ui.lightbox.wrap.classList.contains("open"))) closePanel();
  }

  function openPanel(title, html, actionsHTML, sizeClass) {
    closePanel();
    panelHost = document.createElement("div");
    panelHost.className = "modal open";
    panelHost.innerHTML =
      '<div class="modal-backdrop" data-panel-close></div>' +
      '<div class="modal-panel ' + (sizeClass || "") + '" role="dialog" aria-modal="true" aria-label="' +
      JONE.esc(title) + '">' +
        '<div class="modal-head"><h3 style="font-size:var(--fs-md);">' + JONE.esc(title) + "</h3>" +
        '<button class="btn-icon btn-ghost modal-close" type="button" data-panel-close aria-label="Close">' +
        JONE.icons.get("x") + "</button></div>" +
        '<div class="modal-body" data-panel-body>' + html + "</div>" +
        (actionsHTML ? '<div class="modal-foot" data-panel-foot>' + actionsHTML + "</div>" : "") +
      "</div>";
    document.body.appendChild(panelHost);
    document.body.classList.add("modal-open");
    lastPanel = panelHost.querySelector(".modal-panel");
    panelHost.querySelectorAll("[data-panel-close]").forEach((n) =>
      n.addEventListener("click", closePanel));
    document.addEventListener("keydown", panelKeydown, true);
    const closeBtn = panelHost.querySelector(".modal-close");
    if (closeBtn) closeBtn.focus({ preventScroll: true });
    JONE.icons.inject(panelHost);
    return lastPanel;
  }

  window.JONE = window.JONE || {};
  window.JONE.dashboard = {
    renderSidebar, renderUser, setupSidebar, setupStickyTopbar, renderTopbarBell, renderBottomNav,
    navItemAllowed, notifBadge, statusPill, boot, renderDepartmentSummaryBanner, startLiveRefresh, topbar, NAV, badge, DATA, formModal,
    canOpenPage, pageAccessFor, PAGE_ACCESS,
    /* Sidebar cache: the inline pre-paint script and the tests resolve the
       menu through these, never through a hand-built list. */
    navSnapshot: { paint: paintNavSnapshot, read: readNavSnapshot, write: writeNavSnapshot, role: navSnapshotRole, key: NAV_SNAPSHOT_KEY },
    /* Shared read-only dialog host. Pages that need a details/drill-down dialog
       (expense details, receipt details, audit details) use this instead of
       building their own modal: one markup, one ESC/backdrop contract, one focus
       move, one mobile rendering. `body` returns the live body element so a page
       can show a skeleton first and swap in the fetched content. */
    panel: {
      open(title, html, actionsHTML, sizeClass) { return openPanel(title, html, actionsHTML, sizeClass); },
      close() { closePanel(); },
      body() { return panelHost ? panelHost.querySelector("[data-panel-body]") : null; },
    },
    /* Test-only seeds: pure sidebar-collapse state mappers (Node harness). */
    _test: {
      sidebarPrefState: (v) => (v === "collapsed" ? "collapsed" : "expanded"),
      sidebarNext: (state) => (state === "collapsed" ? "expanded" : "collapsed"),
      sidebarLabelFor: (collapsed) => ({
        aria: collapsed ? "Expand sidebar" : "Collapse sidebar",
        icon: collapsed ? "chevronRight" : "chevronLeft",
        expanded: collapsed ? "false" : "true",
      }),
    },
    // List pagination (requests pages from the API; never slices in-browser)
    renderPagination, paginationHTML, pageSize,
    // Operational components
    currentRole, hasRole, hasAnyRole, canManageRooms, canManageStaff, money,
    MANAGEMENT_ROLES, ADMIN_ROLES,
    /* Image-upload contract shared by every dashboard uploader. */
    imageFileIssue, imageExtension, IMAGE_ACCEPT, IMAGE_TYPES, IMAGE_EXTENSIONS,
    IMAGE_EXT_LABEL, formatBytes,
    paymentModal, canRecordPayment, staffProfileModal, editStaffModal, roomTypeRoomsModal,
    /* Check-in amenities: the record-what-was-handed-over step + its pure rules. */
    amenityIssueModal, amenityIssueCatalogue, amenityIssuePlan, amenityIssueSummary, amenityIssueKey,
    extendStayModal, extensionRequestPayload, extensionPaymentError, extensionNotExtendable,
    deskCash,
    guestProfileModal, paymentDetailPanel, openPanel, closePanel,
  };
})();
