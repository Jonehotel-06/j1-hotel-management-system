/* js/bar-store.js */
/* ==========================================================================
   Bar Store daily stock account (bin card) — page controller.

   The page mirrors the hotel's paper stock card exactly:

     Item Name | Opening Stocks | New Stocks | Total Stocks | Quantity Sold |
     Unit Price | Amount Sold That Day | Complementary | Damage |
     Closing Stock | History | Edit

   Sessions are opened and closed BY HAND (never automatically). Every figure
   comes from the backend's stock ledger inside the session's accounting
   window — this file renders what the server computed and posts operator
   intents back; it never calculates balances on its own.
   ========================================================================== */
(function () {
  "use strict";

  const DATA = (window.JONE && JONE.dashboard && JONE.dashboard.DATA) || {};
  const ZERO = "0.0000";

  const state = {
    status: null,
    session: null,
    rows: [],
    summary: null,
    approvers: [],
    selfCanApprove: false,
    permissions: { can_view: true, can_operate: false, can_approve: false },
    loading: false,
    sessionLoadToken: 0,
  };

  /* ------------------------------------------------------------------ */
  /* Small helpers                                                       */
  /* ------------------------------------------------------------------ */

  const $ = (sel) => document.querySelector(sel);

  function esc(value) {
    return JONE.esc(value == null ? "" : String(value));
  }

  function qty(value) {
    if (value == null || value === "") return "—";
    const n = Number(value);
    if (!isFinite(n)) return esc(value);
    return n.toLocaleString("en-NG", { maximumFractionDigits: 4 });
  }

  function money(value) {
    if (value == null || value === "") return "—";
    return JONE.formatNaira(value);
  }

  function when(value, withTime) {
    if (!value) return "—";
    return withTime ? JONE.formatDateTime(value) : JONE.formatDate(value);
  }

  function canOperate() {
    return !!(window.Auth && Auth.hasCapability && Auth.hasCapability("bar_store.operate"));
  }

  function canApprove() {
    return !!(window.Auth && Auth.hasCapability && Auth.hasCapability("bar_store.adjust.approve"));
  }

  function activeSession() {
    return state.session || null;
  }

  function sessionOpen() {
    const s = activeSession();
    return !!(s && s.is_open);
  }

  /* ------------------------------------------------------------------ */
  /* Loading                                                             */
  /* ------------------------------------------------------------------ */

  async function loadStatus() {
    try {
      const response = await window.API.list("barStoreStatus");
      state.status = (response && response.data) || null;
      state.permissions = (state.status && state.status.permissions) || state.permissions;
    } catch (err) {
      JONE.ui.toast((err && err.message) || "The Bar Store status could not be loaded.", "error");
      return;
    }
  }

  async function loadSession(reference, opts) {
    const tbody = $("#bs-rows");
    const requestToken = ++state.sessionLoadToken;
    if (tbody && !(opts && opts.quiet)) DATA.loading(tbody);
    try {
      const response = await window.API.barStoreSessionDetail(reference, {
        search: ($("#bs-search") && $("#bs-search").value.trim()) || "",
      });
      if (requestToken !== state.sessionLoadToken) return;
      const payload = (response && response.data) || {};
      state.session = payload.session || null;
      state.rows = payload.rows || [];
      state.summary = payload.summary || null;
      renderAll();
    } catch (err) {
      if (requestToken !== state.sessionLoadToken) return;
      if (tbody) {
        DATA.error(tbody, "The stock account could not be loaded",
          (err && err.message) || "Please try again in a moment.", 12);
      } else {
        JONE.ui.toast((err && err.message) || "The stock account could not be loaded.", "error");
      }
    }
  }

  async function loadApprovers() {
    try {
      const response = await window.API.list("barStoreApprovers");
      const data = (response && response.data) || {};
      state.approvers = data.approvers || [];
      state.selfCanApprove = !!data.self_can_approve;
    } catch (err) {
      state.approvers = [];
    }
  }

  async function refresh() {
    await loadStatus();
    const s = state.status;
    if (s && s.active_session) {
      await loadSession(s.active_session.reference);
    } else if (s && s.latest_session) {
      await loadSession(s.latest_session.reference);
    } else {
      state.session = null;
      state.rows = [];
      state.summary = null;
      renderAll();
    }
  }

  let autoRefreshTimer = null;
  let autoRefreshInFlight = false;

  function startAutoRefresh() {
    if (autoRefreshTimer !== null) return;
    const refreshVisibleSession = async function () {
      if (autoRefreshInFlight || document.visibilityState === "hidden") return;
      const current = activeSession();
      if (!current) return;
      autoRefreshInFlight = true;
      try {
        await loadSession(current.reference, { quiet: true });
      } finally {
        autoRefreshInFlight = false;
      }
    };
    autoRefreshTimer = window.setInterval(refreshVisibleSession, 15000);
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState !== "hidden") refreshVisibleSession();
    });
    window.addEventListener("focus", refreshVisibleSession);
  }

  /* ------------------------------------------------------------------ */
  /* Rendering                                                           */
  /* ------------------------------------------------------------------ */

  function renderBanner() {
    const host = $("#bs-banner");
    if (!host) return;
    const s = activeSession();
    const status = state.status || {};
    const open = sessionOpen();
    const locName = status.location ? status.location.name : "Bar Store";
    const commDate = status.opening_stock_commencement_date || "";
    const currentRef = (status.active_session && status.active_session.reference) ||
      (status.latest_session && status.latest_session.reference) || "";
    const viewingOlder = !!(s && currentRef && s.reference !== currentRef);
    let html = "";
    if (!s) {
      html += '<span class="bs-pill bs-pill-idle">No stock account yet</span>';
      html += '<span><span class="caption">Open the first stock account for ' + esc(locName) +
        " to start the daily bin card.</span>" +
        (commDate ? '<br><small class="caption">Opening stock commencement date: <strong>' + esc(when(commDate)) + "</strong></small>" : "") +
        "</span>";
    } else {
      html += '<span class="bs-pill ' + (open ? "bs-pill-open" : "bs-pill-closed") + '">' +
        (open ? "STOCK OPEN" : "STOCK CLOSED") + "</span>";
      html += '<span><strong>Stock account for ' + esc(when(s.session_date)) + "</strong>" +
        (viewingOlder ? ' <button class="btn btn-sm btn-outline" type="button" data-bs-jump-current style="margin-left:.4rem;">Back to current</button>' : "") +
        '<br><small class="caption">' + esc(s.reference) +
        " · opened " + esc(when(s.opened_at, true)) + " by " + esc(s.opened_by || "—") +
        (s.closed_at ? " · closed " + esc(when(s.closed_at, true)) + " by " + esc(s.closed_by || "—") : "") +
        (commDate ? " · commencement " + esc(when(commDate)) : "") +
        "</small></span>";
    }
    host.innerHTML = html;

    const openBtn = $("#bs-open");
    const closeBtn = $("#bs-close");
    const compBtn = $("#bs-comp");
    const damageBtn = $("#bs-damage");
    const editable = canOperate();
    if (openBtn) openBtn.hidden = !editable || !!status.has_open_session;
    if (closeBtn) closeBtn.hidden = !editable || !open;
    if (compBtn) compBtn.hidden = !editable || !open;
    if (damageBtn) damageBtn.hidden = !editable || !open;
  }

  function populateCategoryFilter() {
    const select = $("#bs-category-filter");
    if (!select) return;
    const prev = select.value;
    const seen = new Set();
    const names = [];
    const configured = (state.status && Array.isArray(state.status.category_order)) ? state.status.category_order : [];
    configured.forEach(function (c) {
      const n = String((c && c.name) || "").trim();
      const k = n.toLowerCase();
      if (n && !seen.has(k)) { seen.add(k); names.push(n); }
    });
    state.rows.forEach(function (r) {
      const n = String(r.category || "").trim();
      const k = n.toLowerCase();
      if (n && !seen.has(k)) { seen.add(k); names.push(n); }
    });
    select.innerHTML = '<option value="">All categories (configured order)</option>' +
      names.map(function (n) { return '<option value="' + esc(n.toLowerCase()) + '">' + esc(n) + "</option>"; }).join("");
    if (prev && Array.from(select.options).some(function (o) { return o.value === prev; })) select.value = prev;
  }

  function renderRows() {
    const tbody = $("#bs-rows");
    if (!tbody) return;
    populateCategoryFilter();
    const catFilter = ($("#bs-category-filter") && $("#bs-category-filter").value) || "";
    const rows = catFilter
      ? state.rows.filter(function (r) { return String(r.category || "").trim().toLowerCase() === catFilter; })
      : state.rows;
    if (!rows.length) {
      DATA.empty(tbody, "inbox", catFilter ? "No stock items in this category" : "No stock items on this page yet",
        catFilter ? "Choose another category or clear the filter." : "Items appear as stock arrives, is sold, is given out or is damaged.", 12);
      return;
    }
    const open = sessionOpen();
    const editable = canOperate();
    tbody.innerHTML = rows.map(function (row) {
      const price = row.unit_price == null ? "—" : money(row.unit_price);
      const adjustNote = Number(row.adjustments_net || 0) !== 0
        ? '<br><small class="caption" title="POS returns, authorised corrections and other legitimate ledger movements inside this session.">adj ' + esc(qty(row.adjustments_net)) + "</small>"
        : "";
      const catLabel = row.category ? (esc(row.category) + " · ") : "";
      return "<tr>" +
        '<td class="bs-sticky"><strong>' + esc(row.item_name) + "</strong>" +
          '<br><small class="caption">' + catLabel + esc(row.item_sku) + " · per " + esc(row.unit_label || row.base_unit) + "</small></td>" +
        '<td class="num">' + esc(qty(row.opening)) + "</td>" +
        '<td class="num">' + esc(qty(row.new_stock)) + "</td>" +
        '<td class="num"><strong>' + esc(qty(row.total)) + "</strong></td>" +
        '<td class="num">' + esc(qty(row.quantity_sold)) + "</td>" +
        '<td class="num">' + price + "</td>" +
        '<td class="num">' + money(row.sales_amount) + "</td>" +
        '<td class="num">' + esc(qty(row.complementary)) + "</td>" +
        '<td class="num">' + esc(qty(row.damage)) + "</td>" +
        '<td class="num"><strong>' + esc(qty(row.closing)) + "</strong>" + adjustNote + "</td>" +
        "<td>" +
          '<button class="btn btn-sm btn-outline" type="button" data-bs-history="' + esc(row.item_id) + '">History</button>' +
        "</td>" +
        "<td>" +
          (editable && open
            ? '<button class="btn btn-sm btn-outline" type="button" data-bs-edit="' + esc(row.item_id) + '">Edit</button>'
            : '<span class="caption">' + (open ? "View only" : "Closed") + "</span>") +
        "</td>" +
      "</tr>";
    }).join("");
  }

  function renderSummary() {
    const host = $("#bs-summary");
    if (!host) return;
    const summary = state.summary;
    if (!summary) { host.innerHTML = ""; return; }
    const financial = summary.financial_summary || null;
    const session = activeSession() || {};
    const units = (summary.per_unit || []).map(function (t) {
      return '<tr><td><strong>' + esc(t.unit) + "</strong></td>" +
        '<td class="num">' + esc(qty(t.opening)) + "</td>" +
        '<td class="num">' + esc(qty(t.new_stock)) + "</td>" +
        '<td class="num">' + esc(qty(t.total)) + "</td>" +
        '<td class="num">' + esc(qty(t.quantity_sold)) + "</td>" +
        '<td class="num">' + esc(qty(t.complementary)) + "</td>" +
        '<td class="num">' + esc(qty(t.damage)) + "</td>" +
        '<td class="num">' + esc(qty(t.adjustments_net)) + "</td>" +
        '<td class="num"><strong>' + esc(qty(t.closing)) + "</strong></td></tr>";
    }).join("");
    const recon = (summary.reconciliation_detail || []).map(function (r) {
      return "<li>" + esc(r.item_name) + ": expected " + esc(qty(r.expected)) +
        ", counted " + esc(qty(r.physical)) + " (" + esc(qty(r.difference)) + ") — " +
        esc(r.reason) + " · authorised by " + esc(r.approved_by || "—") + "</li>";
    }).join("");
    const financialCard = function (label, value, isTotal) {
      return '<div class="bs-financial-card' + (isTotal ? ' bs-financial-card-total' : '') + '">' +
        '<span>' + esc(label) + '</span><strong>' + money(value) + '</strong></div>';
    };
    const financialDetail = function (label, value) {
      return '<div class="bs-financial-detail"><span class="caption">' + esc(label) +
        '</span><br><strong>' + money(value) + '</strong></div>';
    };
    const financialMarkup = financial
      ? '<section class="bs-financial-summary" aria-label="Bar Store session sales financial summary">' +
          '<div class="bs-financial-heading"><div><h3>BAR STORE — SESSION SALES SUMMARY</h3>' +
            '<p class="caption">Session ' + esc(financial.session_reference || session.reference || '—') +
            ' · ' + esc(when(financial.session_date || session.session_date)) + '</p>' +
            '<p class="caption">Financial window: ' + esc(when(financial.window_start, true)) +
            ' → ' + esc(when(financial.window_end, true)) + '</p>' +
            '<p class="caption">Opened ' + esc(when(session.opened_at, true)) + ' by ' +
            esc(session.opened_by || '—') + (session.closed_at ? ' · Closed ' +
            esc(when(session.closed_at, true)) + ' by ' + esc(session.closed_by || '—') :
            ' · Session open') + '</p></div></div>' +
          '<div class="bs-financial-grid">' +
            financialCard('Cash Received', financial.cash_received, false) +
            financialCard('POS/Card Received', financial.pos_card_received, false) +
            financialCard('Bank Transfer Received', financial.bank_transfer_received, false) +
            financialCard('Total Amount Sold', financial.total_amount_sold, true) +
          '</div>' +
          '<div class="bs-financial-details" aria-label="Session financial accountability details">' +
            financialDetail('Total captured tenders received', financial.total_received) +
            financialDetail('Other payment methods received', financial.other_received) +
            financialDetail('Gross posted Bar sales charges', financial.sales_value_before_returns) +
            financialDetail('Posted sales returns / credits', financial.sales_returns) +
            financialDetail('Sales charges reversed', financial.sales_reversals) +
            financialDetail('Return credits reversed', financial.sales_return_reversals) +
            financialDetail('Cash collections reversed', financial.cash_collections_reversed) +
            financialDetail('POS/Card collections reversed', financial.pos_card_collections_reversed) +
            financialDetail('Bank-transfer collections reversed', financial.bank_transfer_collections_reversed) +
            financialDetail('Other collections reversed', financial.other_collections_reversed) +
            financialDetail('Cash refunds paid', financial.cash_refunded) +
            financialDetail('POS/Card refunds paid', financial.pos_card_refunded) +
            financialDetail('Bank-transfer refunds paid', financial.bank_transfer_refunded) +
            financialDetail('Other refunds paid', financial.other_refunded) +
            financialDetail('Cash refund reversals received', financial.cash_refund_reversals_received) +
            financialDetail('POS/Card refund reversals received', financial.pos_card_refund_reversals_received) +
            financialDetail('Bank-transfer refund reversals received', financial.bank_transfer_refund_reversals_received) +
            financialDetail('Other refund reversals received', financial.other_refund_reversals_received) +
            financialDetail('Net received after refunds and reversals', financial.net_received) +
            financialDetail('Outstanding balance on this session’s sales', financial.outstanding_balance) +
            financialDetail('Pending refunds from returns in this session', financial.pending_refunds) +
          '</div>' +
          '<p class="caption bs-financial-note">Sales value and captured tenders are recorded as gross events; posted returns, refunds, and their reversals are shown separately. ' +
            'Only active posted charges, return credits, and collections affect current outstanding balances.</p>' +
        '</section>'
      : '<div class="notice warning" role="note">The session financial summary is not available in the current response.</div>';
    host.innerHTML = financialMarkup +
      '<div class="bs-summary-grid">' +
        "<div><span class=\"caption\">Stock-card sales amount</span><br><strong class=\"bs-money\">" +
          money(summary.sales_revenue) + "</strong></div>" +
        "<div><span class=\"caption\">Complimentary records</span><br><strong>" + esc(summary.complementary_records) + "</strong></div>" +
        "<div><span class=\"caption\">Damage records</span><br><strong>" + esc(summary.damage_records) + "</strong></div>" +
        "<div><span class=\"caption\">Reconciliation differences</span><br><strong>" + esc(summary.reconciliation_count) +
          "</strong> <span class=\"caption\">(net " + esc(qty(summary.reconciliation_discrepancy_net)) + ")</span></div>" +
      "</div>" +
      '<div class="table-wrap"><table class="table table-tight"><thead><tr>' +
        "<th>Unit</th><th class=\"num\">Opening</th><th class=\"num\">New stock</th><th class=\"num\">Total</th>" +
        "<th class=\"num\">Sold</th><th class=\"num\">Complimentary</th><th class=\"num\">Damage</th>" +
        "<th class=\"num\">Adjustments</th><th class=\"num\">Closing</th>" +
      "</tr></thead><tbody>" + (units || '<tr><td colspan="9" class="caption">No quantities recorded.</td></tr>') + "</tbody></table></div>" +
      (recon ? '<div class="notice warning" role="note"><strong>Reconciliation differences:</strong><ul>' + recon + "</ul></div>" : "");
  }

  function renderAll() {
    renderBanner();
    renderRows();
    renderSummary();
  }

  /* ------------------------------------------------------------------ */
  /* Item history (History column)                                       */
  /* ------------------------------------------------------------------ */

  async function openHistory(itemId) {
    const row = state.rows.find(function (r) { return String(r.item_id) === String(itemId); }) || {};
    const body = document.createElement("div");
    body.innerHTML = '<p class="caption">Loading the complete stock history…</p>';
    JONE.ui.modal.open({
      title: "Stock history · " + (row.item_name || row.item_sku || "item"),
      body: body,
      size: "modal-lg",
    });
    try {
      const response = await window.API.barStoreItemHistory(itemId, {
        session: (activeSession() && activeSession().reference) || "",
      });
      const data = (response && response.data) || {};
      const lines = (data.session_lines || []).map(function (line) {
        return "<tr>" +
          "<td>" + esc(line.session_reference) + '<br><small class="caption">' + esc(when(line.session_date)) + " · " + esc(line.status) + "</small></td>" +
          '<td class="num">' + esc(qty(line.opening)) + "</td>" +
          '<td class="num">' + esc(qty(line.new_stock)) + "</td>" +
          '<td class="num">' + esc(qty(line.quantity_sold)) + "</td>" +
          '<td class="num">' + esc(qty(line.complementary)) + "</td>" +
          '<td class="num">' + esc(qty(line.damage)) + "</td>" +
          '<td class="num">' + esc(qty(line.adjustments_net)) + "</td>" +
          '<td class="num"><strong>' + esc(qty(line.closing)) + "</strong></td>" +
          '<td class="num">' + (line.unit_price == null ? "—" : money(line.unit_price)) + "</td>" +
          '<td class="num">' + money(line.sales_amount) + "</td>" +
          "<td>" + esc(line.opened_by || "—") + (line.closed_by ? " → " + esc(line.closed_by) : "") + "</td>" +
        "</tr>";
      }).join("");
      const movements = (data.movements || []).map(function (m) {
        return "<tr>" +
          "<td>" + esc(when(m.occurred_at, true)) + "</td>" +
          "<td>" + esc(m.type) + (m.bar_workflow ? ' <span class="caption">(' + esc(m.bar_workflow) + ")</span>" : "") + "</td>" +
          '<td class="num">' + esc(qty(m.quantity_delta)) + "</td>" +
          "<td>" + esc(m.reference) + "</td>" +
          "<td>" + esc(m.source_reference || m.pos_order || "—") + "</td>" +
          "<td>" + esc(m.actor || "—") + "</td>" +
          "<td>" + esc(m.notes || "") + "</td>" +
        "</tr>";
      }).join("");
      const comps = (data.complementary || []).map(function (r) {
        return "<li>" + esc(when(r.occurred_at, true)) + " — " + esc(qty(r.quantity)) + " to " +
          esc(r.recipient) + " (" + esc(r.reason) + ") · authorised by " + esc(r.approved_by || "—") + "</li>";
      }).join("");
      const damages = (data.damages || []).map(function (r) {
        return "<li>" + esc(when(r.occurred_at, true)) + " — " + esc(qty(r.quantity)) + " (" + esc(r.category) +
          ") " + esc(r.reason) + " · responsible: " + esc(r.responsible_staff || "—") + "</li>";
      }).join("");
      const recons = (data.reconciliations || []).map(function (r) {
        return "<li>" + esc(when(r.occurred_at, true)) + " — expected " + esc(qty(r.expected)) +
          ", counted " + esc(qty(r.physical)) + " · " + esc(r.reason) + " · authorised by " + esc(r.approved_by || "—") + "</li>";
      }).join("");
      body.innerHTML =
        '<h4 class="h5">Bin-card pages</h4>' +
        '<div class="table-wrap"><table class="table table-tight"><thead><tr>' +
          "<th>Session</th><th class=\"num\">Opening</th><th class=\"num\">New</th><th class=\"num\">Sold</th>" +
          "<th class=\"num\">Comp.</th><th class=\"num\">Damage</th><th class=\"num\">Adj.</th><th class=\"num\">Closing</th>" +
          "<th class=\"num\">Unit price</th><th class=\"num\">Sales amount</th><th>Staff</th>" +
        "</tr></thead><tbody>" + (lines || '<tr><td colspan="11" class="caption">No sessions recorded yet.</td></tr>') + "</tbody></table></div>" +
        '<h4 class="h5">Stock movement ledger</h4>' +
        '<div class="table-wrap"><table class="table table-tight"><thead><tr>' +
          "<th>Date / time</th><th>Movement</th><th class=\"num\">Quantity</th><th>Reference</th>" +
          "<th>Source</th><th>Staff</th><th>Notes</th>" +
        "</tr></thead><tbody>" + (movements || '<tr><td colspan="7" class="caption">No movements recorded yet.</td></tr>') + "</tbody></table></div>" +
        (comps ? "<h4 class=\"h5\">Complimentary</h4><ul>" + comps + "</ul>" : "") +
        (damages ? "<h4 class=\"h5\">Damages</h4><ul>" + damages + "</ul>" : "") +
        (recons ? "<h4 class=\"h5\">Reconciliation differences</h4><ul>" + recons + "</ul>" : "") +
        '<p class="caption">Historical figures are frozen at closing and never change when prices, names or stock change later.</p>';
    } catch (err) {
      body.innerHTML = '<div class="notice error" role="alert">' +
        esc((err && err.message) || "The stock history could not be loaded.") + "</div>";
    }
  }

  /* ------------------------------------------------------------------ */
  /* Open / close the stock account                                      */
  /* ------------------------------------------------------------------ */

  function qtyStep(unit) {
    if (window.JONE && typeof JONE.isWholeQuantityUnit === "function") {
      return JONE.isWholeQuantityUnit(unit) ? "1" : "0.0001";
    }
    return "0.0001";
  }

  function nextDateISO(dateStr) {
    const parts = String(dateStr || "").split("-").map(Number);
    if (parts.length !== 3 || parts.some(isNaN)) return "";
    const dt = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2] + 1));
    return dt.toISOString().slice(0, 10);
  }

  function todayISO() {
    if (window.JONE && typeof JONE.hotelToday === "function") return JONE.hotelToday();
    return new Date().toISOString().slice(0, 10);
  }

  function setModalError(body, message) {
    let box = body.querySelector("[data-bs-modal-error]");
    if (!box) {
      box = document.createElement("div");
      box.className = "notice error";
      box.setAttribute("role", "alert");
      box.setAttribute("data-bs-modal-error", "");
      box.style.marginTop = "0.75rem";
      body.appendChild(box);
    }
    box.textContent = message || "";
    box.hidden = !message;
  }

  function openStock() {
    const status = state.status || {};
    const latest = status.latest_session || null;
    const commDate = status.opening_stock_commencement_date || "";
    const today = todayISO();
    let defaultDate = today;
    let closedNote = "";
    if (!latest && commDate && defaultDate < commDate) defaultDate = commDate;
    if (latest && !latest.is_open && latest.session_date >= defaultDate) {
      defaultDate = nextDateISO(latest.session_date) || defaultDate;
      closedNote = '<div class="notice info" role="note">The stock account for <strong>' +
        esc(when(latest.session_date)) + '</strong> is already closed and stays permanently on record. ' +
        'Select the next unrecorded stock day (suggested: <strong>' + esc(defaultDate) + "</strong>).</div>";
    }
    if (commDate && defaultDate < commDate) defaultDate = commDate;

    const body = document.createElement("div");
    body.innerHTML =
      "<p>Opening stocks will be taken from the previous closing balance (or the verified starting stock for the first account). The account stays open until someone closes it by hand.</p>" +
      closedNote +
      (commDate
        ? '<p class="caption">Opening stock commencement date: <strong>' + esc(when(commDate)) +
          "</strong> — accounts cannot be dated earlier than this date.</p>"
        : "") +
      '<div class="field"><label class="field-label" for="bs-open-date">Stock date</label>' +
        '<input class="input" id="bs-open-date" type="date" required value="' + esc(defaultDate) + '"' +
        (commDate ? ' min="' + esc(commDate) + '"' : "") + "></div>" +
      '<div class="field"><label class="field-label" for="bs-open-notes">Notes (optional)</label>' +
        '<input class="input" id="bs-open-notes" type="text" maxlength="500" placeholder="Opening shift notes…"></div>';

    const footer = document.createElement("div");
    footer.innerHTML =
      '<button class="btn btn-outline" type="button" data-bs-open-cancel>Cancel</button>' +
      '<button class="btn" type="button" data-bs-open-confirm>Open Stock</button>';
    JONE.ui.modal.open({ title: "Open the Bar Store stock account", body: body, footer: footer });
    footer.querySelector("[data-bs-open-cancel]").addEventListener("click", function () { JONE.ui.modal.close(); });
    const confirmBtn = footer.querySelector("[data-bs-open-confirm]");
    confirmBtn.addEventListener("click", async function () {
      if (confirmBtn.disabled) return;
      const dateInput = body.querySelector("#bs-open-date");
      const notesInput = body.querySelector("#bs-open-notes");
      const sessionDate = (dateInput && dateInput.value) || "";
      if (!sessionDate) { setModalError(body, "Select the stock date to open."); return; }
      confirmBtn.disabled = true;
      setModalError(body, "");
      try {
        const response = await window.API.create("barStoreSessions", {
          session_date: sessionDate,
          notes: (notesInput && notesInput.value.trim()) || "",
        });
        JONE.ui.toast((response && response.message) || "Stock account opened.", "success");
        JONE.ui.modal.close();
        await refresh();
      } catch (err) {
        setModalError(body, (err && err.message) || "The stock account could not be opened.");
        confirmBtn.disabled = false;
      }
    });
  }

  function closeStockModal() {
    const s = activeSession();
    if (!s) return;
    const body = document.createElement("div");
    const rows = state.rows.map(function (row) {
      return "<tr>" +
        "<td>" + esc(row.item_name) + '<br><small class="caption">' + esc(row.item_sku) + "</small></td>" +
        '<td class="num">' + esc(qty(row.opening)) + "</td>" +
        '<td class="num">' + esc(qty(row.new_stock)) + "</td>" +
        '<td class="num">' + esc(qty(row.quantity_sold)) + "</td>" +
        '<td class="num">' + esc(qty(row.complementary)) + "</td>" +
        '<td class="num">' + esc(qty(row.damage)) + "</td>" +
        '<td class="num"><strong>' + esc(qty(row.closing)) + "</strong></td>" +
        '<td><input class="input" type="number" min="0" step="' + qtyStep(row.base_unit) + '" data-bs-count="' + esc(row.item_id) + '" placeholder="counted" aria-label="Physical count for ' + esc(row.item_name) + '"></td>' +
        '<td><input class="input" type="text" data-bs-count-reason="' + esc(row.item_id) + '" placeholder="reason if different" aria-label="Reason for the difference on ' + esc(row.item_name) + '"></td>' +
      "</tr>";
    }).join("");
    body.innerHTML =
      '<p>Review the day\'s stock account before closing. If you counted the physical stock, enter the counted quantity for any item — a difference is recorded as an authorised reconciliation and is <strong>never</strong> silently forced onto the balance.</p>' +
      '<div class="table-wrap"><table class="table table-tight"><thead><tr>' +
        "<th>Item</th><th class=\"num\">Opening</th><th class=\"num\">New</th><th class=\"num\">Sold</th>" +
        "<th class=\"num\">Comp.</th><th class=\"num\">Damage</th><th class=\"num\">Expected closing</th>" +
        "<th>Physical count</th><th>Reason for difference</th>" +
      "</tr></thead><tbody>" + (rows || '<tr><td colspan="9" class="caption">Nothing to close on this page.</td></tr>') + "</tbody></table></div>" +
      '<div class="field"><label class="field-label" for="bs-close-notes">Closing notes (optional)</label>' +
        '<input class="input" id="bs-close-notes" type="text" maxlength="500"></div>' +
      '<div class="field"><label class="field-label" for="bs-close-count-category">Category for counted differences</label>' +
        '<select class="select" id="bs-close-count-category">' +
          '<option value="SHRINKAGE">Unexplained shrinkage</option>' +
          '<option value="DAMAGE">Found broken / spoiled</option>' +
          '<option value="DATA_CORRECTION">Correction of a recorded entry</option>' +
          '<option value="OTHER">Other approved reason</option></select></div>' +
      approverFieldHtml("bs-close-approver") +
      (canApprove()
        ? ""
        : '<p class="caption">A difference between the expected and counted stock needs an authorising manager (Bar Store approval permission).</p>');

    const footer = document.createElement("div");
    footer.innerHTML =
      '<button class="btn btn-outline" type="button" data-bs-close-cancel>Back</button>' +
      '<button class="btn" type="button" data-bs-close-confirm>Close Stock</button>';
    JONE.ui.modal.open({
      title: "Close the stock account · " + s.reference,
      body: body,
      footer: footer,
      size: "modal-lg",
    });
    footer.querySelector("[data-bs-close-cancel]").addEventListener("click", function () {
      JONE.ui.modal.close();
    });
    const closeConfirmBtn = footer.querySelector("[data-bs-close-confirm]");
    closeConfirmBtn.addEventListener("click", function () {
      submitClose(body, closeConfirmBtn);
    });
  }

  function approverFieldHtml(id) {
    if (state.selfCanApprove) return "";
    const options = state.approvers.map(function (a) {
      return '<option value="' + esc(a.id) + '">' + esc(a.name) + " (" + esc(String(a.role || "").replace(/_/g, " ").toLowerCase()) + ")</option>";
    }).join("");
    return '<div class="field"><label class="field-label" for="' + id + '">Authorised by (approver)</label>' +
      '<select class="select" id="' + id + '"><option value="">Choose the manager who authorised…</option>' + options + "</select></div>";
  }

  async function submitClose(body, btn) {
    if (btn && btn.disabled) return;
    const counts = [];
    const categorySelect = body.querySelector("#bs-close-count-category");
    state.rows.forEach(function (row) {
      const input = body.querySelector('[data-bs-count="' + row.item_id + '"]');
      const reasonInput = body.querySelector('[data-bs-count-reason="' + row.item_id + '"]');
      if (!input || input.value === "") return;
      counts.push({
        item_id: Number(row.item_id),
        physical_quantity: input.value,
        reason: (reasonInput && reasonInput.value) || "",
        category: (categorySelect && categorySelect.value) || "SHRINKAGE",
      });
    });
    const notesInput = body.querySelector("#bs-close-notes");
    const approveSelect = body.querySelector("#bs-close-approver");
    const payload = {
      closing_notes: (notesInput && notesInput.value) || "",
      physical_counts: counts,
    };
    if (approveSelect && approveSelect.value) payload.approved_by_id = Number(approveSelect.value);
    if (btn) btn.disabled = true;
    setModalError(body, "");
    try {
      const response = await window.API.resourceAction(
        "barStoreSessions", activeSession().reference, "close", payload);
      JONE.ui.toast((response && response.message) || "Stock account closed.", "success");
      JONE.ui.modal.close();
      await refresh();
    } catch (err) {
      setModalError(body, (err && err.message) || "The stock account could not be closed.");
      if (btn) btn.disabled = false;
    }
  }

  /* ------------------------------------------------------------------ */
  /* Complimentary / damage / edit forms                                 */
  /* ------------------------------------------------------------------ */

  function itemOptions() {
    return state.rows.map(function (row) {
      return '<option value="' + esc(row.item_id) + '">' + esc(row.item_name) + " (" + esc(row.item_sku) + ")</option>";
    }).join("");
  }

  function complementaryModal() {
    const body = document.createElement("div");
    body.innerHTML =
      "<p>Record stock given out without customer payment (CEO, management or another authorised complimentary account). This reduces stock but is never counted as a sale.</p>" +
      '<div class="field"><label class="field-label" for="bs-comp-item">Item</label>' +
        '<select class="select" id="bs-comp-item">' + itemOptions() + "</select></div>" +
      '<div class="field"><label class="field-label" for="bs-comp-qty">Quantity</label>' +
        '<input class="input" id="bs-comp-qty" type="number" min="0.0001" step="0.0001"></div>' +
      '<div class="field"><label class="field-label" for="bs-comp-recipient">Given to (recipient account)</label>' +
        '<input class="input" id="bs-comp-recipient" type="text" placeholder="CEO, Management, Accountant…"></div>' +
      '<div class="field"><label class="field-label" for="bs-comp-reason">Reason</label>' +
        '<input class="input" id="bs-comp-reason" type="text" maxlength="500"></div>' +
      approverFieldHtml("bs-comp-approver") +
      '<div class="field"><label class="field-label" for="bs-comp-notes">Notes (optional)</label>' +
        '<input class="input" id="bs-comp-notes" type="text" maxlength="500"></div>';
    const footer = document.createElement("div");
    footer.innerHTML =
      '<button class="btn btn-outline" type="button" data-bs-cancel>Cancel</button>' +
      '<button class="btn" type="button" data-bs-save>Record Complimentary</button>';
    JONE.ui.modal.open({ title: "Record complimentary stock", body: body, footer: footer });
    footer.querySelector("[data-bs-cancel]").addEventListener("click", function () { JONE.ui.modal.close(); });
    const saveCompBtn = footer.querySelector("[data-bs-save]");
    saveCompBtn.addEventListener("click", async function () {
      if (saveCompBtn.disabled) return;
      const payload = {
        item_id: Number(body.querySelector("#bs-comp-item").value),
        quantity: body.querySelector("#bs-comp-qty").value,
        recipient: body.querySelector("#bs-comp-recipient").value,
        reason: body.querySelector("#bs-comp-reason").value,
        notes: body.querySelector("#bs-comp-notes").value,
      };
      const approveSelect = body.querySelector("#bs-comp-approver");
      if (approveSelect && approveSelect.value) payload.approved_by_id = Number(approveSelect.value);
      saveCompBtn.disabled = true;
      setModalError(body, "");
      try {
        const response = await window.API.resourceAction(
          "barStoreSessions", activeSession().reference, "complementary", payload);
        JONE.ui.toast((response && response.message) || "Complimentary stock recorded.", "success");
        JONE.ui.modal.close();
        await loadSession(activeSession().reference);
      } catch (err) {
        setModalError(body, (err && err.message) || "The record could not be saved.");
        saveCompBtn.disabled = false;
      }
    });
  }

  function damageModal() {
    const body = document.createElement("div");
    body.innerHTML =
      "<p>Record broken, spoiled or lost stock. Approved damage reduces stock and is never counted as a sale.</p>" +
      '<div class="field"><label class="field-label" for="bs-dmg-item">Item</label>' +
        '<select class="select" id="bs-dmg-item">' + itemOptions() + "</select></div>" +
      '<div class="field"><label class="field-label" for="bs-dmg-qty">Quantity</label>' +
        '<input class="input" id="bs-dmg-qty" type="number" min="0.0001" step="0.0001"></div>' +
      '<div class="field"><label class="field-label" for="bs-dmg-category">Category</label>' +
        '<select class="select" id="bs-dmg-category">' +
          '<option value="BROKEN">Broken</option><option value="SPOILED">Spoiled / expired</option>' +
          '<option value="LOST">Lost</option><option value="OTHER">Other</option></select></div>' +
      '<div class="field"><label class="field-label" for="bs-dmg-reason">Reason</label>' +
        '<input class="input" id="bs-dmg-reason" type="text" maxlength="500"></div>' +
      '<div class="field"><label class="field-label" for="bs-dmg-responsible">Responsible staff</label>' +
        '<input class="input" id="bs-dmg-responsible" type="text" maxlength="120"></div>' +
      approverFieldHtml("bs-dmg-approver") +
      '<div class="field"><label class="field-label" for="bs-dmg-notes">Notes (optional)</label>' +
        '<input class="input" id="bs-dmg-notes" type="text" maxlength="500"></div>';
    const footer = document.createElement("div");
    footer.innerHTML =
      '<button class="btn btn-outline" type="button" data-bs-cancel>Cancel</button>' +
      '<button class="btn" type="button" data-bs-save>Record Damage</button>';
    JONE.ui.modal.open({ title: "Record damage", body: body, footer: footer });
    footer.querySelector("[data-bs-cancel]").addEventListener("click", function () { JONE.ui.modal.close(); });
    const saveDmgBtn = footer.querySelector("[data-bs-save]");
    saveDmgBtn.addEventListener("click", async function () {
      if (saveDmgBtn.disabled) return;
      const payload = {
        item_id: Number(body.querySelector("#bs-dmg-item").value),
        quantity: body.querySelector("#bs-dmg-qty").value,
        category: body.querySelector("#bs-dmg-category").value,
        reason: body.querySelector("#bs-dmg-reason").value,
        responsible_staff: body.querySelector("#bs-dmg-responsible").value,
        notes: body.querySelector("#bs-dmg-notes").value,
      };
      const approveSelect = body.querySelector("#bs-dmg-approver");
      if (approveSelect && approveSelect.value) payload.approved_by_id = Number(approveSelect.value);
      saveDmgBtn.disabled = true;
      setModalError(body, "");
      try {
        const response = await window.API.resourceAction(
          "barStoreSessions", activeSession().reference, "damages", payload);
        JONE.ui.toast((response && response.message) || "Damage recorded.", "success");
        JONE.ui.modal.close();
        await loadSession(activeSession().reference);
      } catch (err) {
        setModalError(body, (err && err.message) || "The record could not be saved.");
        saveDmgBtn.disabled = false;
      }
    });
  }

  function editModal(itemId) {
    const row = state.rows.find(function (r) { return String(r.item_id) === String(itemId); }) || {};
    const body = document.createElement("div");
    body.innerHTML =
      "<p>Record an authorised correction of the stock at hand. The correction is posted to the stock ledger with your name, the reason, the previous and the corrected quantity — the original POS sales are never edited and frozen history never changes.</p>" +
      '<div class="notice info" role="note">' + esc(row.item_name) + " (" + esc(row.item_sku) + ") — calculated closing stock right now: <strong>" +
        esc(qty(row.closing)) + "</strong> " + esc(row.unit_label || row.base_unit) + "</div>" +
      '<div class="field"><label class="field-label" for="bs-edit-qty">Corrected counted quantity</label>' +
        '<input class="input" id="bs-edit-qty" type="number" min="0" step="' + qtyStep(row.base_unit) + '"></div>' +
      '<div class="field"><label class="field-label" for="bs-edit-reason">Reason for the correction</label>' +
        '<input class="input" id="bs-edit-reason" type="text" maxlength="500"></div>' +
      approverFieldHtml("bs-edit-approver") +
      '<div class="field"><label class="field-label" for="bs-edit-notes">Notes (optional)</label>' +
        '<input class="input" id="bs-edit-notes" type="text" maxlength="500"></div>';
    const footer = document.createElement("div");
    footer.innerHTML =
      '<button class="btn btn-outline" type="button" data-bs-cancel>Cancel</button>' +
      '<button class="btn" type="button" data-bs-save>Record Correction</button>';
    JONE.ui.modal.open({ title: "Edit stock record · " + (row.item_name || ""), body: body, footer: footer });
    footer.querySelector("[data-bs-cancel]").addEventListener("click", function () { JONE.ui.modal.close(); });
    const saveEditBtn = footer.querySelector("[data-bs-save]");
    saveEditBtn.addEventListener("click", async function () {
      if (saveEditBtn.disabled) return;
      const payload = {
        item_id: Number(itemId),
        new_quantity: body.querySelector("#bs-edit-qty").value,
        reason: body.querySelector("#bs-edit-reason").value,
        notes: body.querySelector("#bs-edit-notes").value,
      };
      const approveSelect = body.querySelector("#bs-edit-approver");
      if (approveSelect && approveSelect.value) payload.approved_by_id = Number(approveSelect.value);
      saveEditBtn.disabled = true;
      setModalError(body, "");
      try {
        const response = await window.API.resourceAction(
          "barStoreSessions", activeSession().reference, "corrections", payload);
        JONE.ui.toast((response && response.message) || "Stock correction recorded.", "success");
        JONE.ui.modal.close();
        await loadSession(activeSession().reference);
      } catch (err) {
        setModalError(body, (err && err.message) || "The correction could not be saved.");
        saveEditBtn.disabled = false;
      }
    });
  }

  /* ------------------------------------------------------------------ */
  /* Sessions history tab                                                */
  /* ------------------------------------------------------------------ */

  async function loadSessions() {
    const tbody = $("#bs-sessions-rows");
    if (!tbody) return;
    DATA.loading(tbody);
    try {
      const params = {};
      const from = $("#bs-date-from") && $("#bs-date-from").value;
      const to = $("#bs-date-to") && $("#bs-date-to").value;
      const status = $("#bs-status-filter") && $("#bs-status-filter").value;
      const search = $("#bs-session-search") && $("#bs-session-search").value.trim();
      if (from) params.date_from = from;
      if (to) params.date_to = to;
      if (status) params.status = status;
      if (search) params.search = search;
      const response = await window.API.list("barStoreSessions", params);
      const items = (response && response.data) || [];
      if (!items.length) {
        DATA.empty(tbody, "calendar", "No stock accounts match these filters",
          "Try a wider date range or clear the filters.", 6);
        return;
      }
      tbody.innerHTML = items.map(function (s) {
        return "<tr>" +
          "<td><strong>" + esc(when(s.session_date)) + '</strong><br><small class="caption">' + esc(s.reference) + "</small></td>" +
          "<td>" + (s.is_open
            ? '<span class="bs-pill bs-pill-open">OPEN</span>'
            : '<span class="bs-pill bs-pill-closed">CLOSED</span>') + "</td>" +
          "<td>" + esc(s.opened_by || "—") + '<br><small class="caption">' + esc(when(s.opened_at, true)) + "</small></td>" +
          "<td>" + (s.closed_at ? esc(s.closed_by || "—") + '<br><small class="caption">' + esc(when(s.closed_at, true)) + "</small>" : "—") + "</td>" +
          "<td>" + esc(s.closing_notes || s.notes || "—") + "</td>" +
          '<td><button class="btn btn-sm btn-outline" type="button" data-bs-view-session="' + esc(s.reference) + '">View</button></td>' +
        "</tr>";
      }).join("");
    } catch (err) {
      DATA.error(tbody, "The stock accounts could not be loaded",
        (err && err.message) || "Please try again in a moment.", 6);
    }
  }

  /* ------------------------------------------------------------------ */
  /* Tabs + wiring                                                       */
  /* ------------------------------------------------------------------ */

  function selectTab(name) {
    document.querySelectorAll("[data-bs-tab]").forEach(function (btn) {
      const active = btn.getAttribute("data-bs-tab") === name;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll("[data-bs-panel]").forEach(function (panel) {
      panel.hidden = panel.getAttribute("data-bs-panel") !== name;
    });
    if (name === "sessions") loadSessions();
  }

  function wire() {
    document.querySelectorAll("[data-bs-tab]").forEach(function (btn) {
      btn.addEventListener("click", function () { selectTab(btn.getAttribute("data-bs-tab")); });
    });
    const openBtn = $("#bs-open");
    if (openBtn) openBtn.addEventListener("click", openStock);
    const closeBtn = $("#bs-close");
    if (closeBtn) closeBtn.addEventListener("click", closeStockModal);
    const compBtn = $("#bs-comp");
    if (compBtn) compBtn.addEventListener("click", complementaryModal);
    const damageBtn = $("#bs-damage");
    if (damageBtn) damageBtn.addEventListener("click", damageModal);
    const searchBtn = $("#bs-search-apply");
    if (searchBtn) searchBtn.addEventListener("click", function () {
      if (activeSession()) loadSession(activeSession().reference);
    });
    const searchInput = $("#bs-search");
    if (searchInput) searchInput.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && activeSession()) loadSession(activeSession().reference);
    });
    const catFilter = $("#bs-category-filter");
    if (catFilter) catFilter.addEventListener("change", renderRows);
    const todayBtn = $("#bs-today");
    if (todayBtn) todayBtn.addEventListener("click", refresh);
    const filterBtn = $("#bs-sessions-apply");
    if (filterBtn) filterBtn.addEventListener("click", loadSessions);

    document.addEventListener("click", function (e) {
      if (e.target.closest("[data-bs-jump-current]")) { refresh(); return; }
      const hist = e.target.closest("[data-bs-history]");
      if (hist) { openHistory(hist.getAttribute("data-bs-history")); return; }
      const edit = e.target.closest("[data-bs-edit]");
      if (edit) { editModal(edit.getAttribute("data-bs-edit")); return; }
      const view = e.target.closest("[data-bs-view-session]");
      if (view) {
        selectTab("stock");
        loadSession(view.getAttribute("data-bs-view-session"));
      }
    });
  }

  /* ------------------------------------------------------------------ */
  /* Boot                                                                */
  /* ------------------------------------------------------------------ */

  /* The page gate itself is the inline JONE.dashboard.boot([...]) call in
     bar-store.html (kept inline so the department page-access suite can audit
     it from the shipped page source). */
  if (!window.__barStoreAllowed) return;

  wire();
  refresh().then(loadApprovers).finally(startAutoRefresh);
})();
