/* Mini Mart returns, refunds and authoritative thermal receipts.
 *
 * This is deliberately separate from the bar/restaurant POS return screen.
 * Reception has its own scoped Mini Mart capabilities; the server remains the
 * authority for returned value, refund ceilings, stock and receipt state.
 */
(function () {
  "use strict";
  const S = window.ReceptionServices, API = window.API;
  if (!S || !API) return;
  const base = S.base + "reception/minimart/";
  const $ = (s) => document.querySelector(s);
  const esc = JONE.esc, money = JONE.formatNaira;
  let returnBusy = false;

  function can(code) {
    return !!(window.Auth && window.Auth.state && window.Auth.state.capabilitiesLoaded
      ? window.Auth.hasCapability && window.Auth.hasCapability(code)
      : false);
  }
  function roleFallback() {
    const user = window.Auth && window.Auth.state && window.Auth.state.user;
    const role = String((user && user.role) || "").toUpperCase();
    return ["ADMIN", "GENERAL_MANAGER", "MANAGER", "RECEPTIONIST"].indexOf(role) !== -1;
  }
  function allowed(code) {
    if (window.Auth && window.Auth.state && window.Auth.state.capabilitiesLoaded) return can(code);
    return roleFallback();
  }
  function toast(text, kind) { JONE.ui.toast(text, kind || "info"); }
  function unwrap(response) { return S.unwrap(response); }

  function widthPicker() {
    if (!window.JONE || !JONE.ThermalReceipt) {
      return Promise.resolve(null);
    }
    return JONE.dashboard.formModal({
      title: "Mini Mart thermal receipt",
      submitText: "Print",
      fields: [{
        name: "width", label: "Paper width", type: "select", required: true,
        value: JONE.ThermalReceipt.getWidth(),
        options: [
          { value: "80", label: "80 mm thermal roll" },
          { value: "58", label: "58 mm thermal roll" },
        ],
      }],
      onSubmit: async function (values) {
        JONE.ThermalReceipt.setWidth(values.width);
        return { message: "Preparing receipt…" };
      },
    });
  }

  async function printReceipt(reference) {
    if (!window.JONE || !JONE.ThermalReceipt) {
      toast("Thermal receipt module unavailable.", "error"); return;
    }
    let payload;
    try {
      payload = unwrap(await API.get(base + "sales/" + encodeURIComponent(reference) + "/receipt/"));
    } catch (err) {
      toast((err && err.message) || "Receipt could not be loaded.", "error"); return;
    }
    if (!payload.receipt_printable) {
      toast(payload.receipt_blocked_reason || "A paid receipt is not available for this sale.", "warning");
      return;
    }
    const picked = await widthPicker();
    if (!picked) return;
    const width = JONE.ThermalReceipt.getWidth();
    // Re-read before printing: a concurrent return/refund must not leave a
    // stale paid receipt printable. This GET is the current authority.
    try {
      payload = unwrap(await API.get(base + "sales/" + encodeURIComponent(reference) + "/receipt/?width=" + width));
    } catch (err) {
      toast((err && err.message) || "Receipt status could not be confirmed.", "error"); return;
    }
    if (!payload.receipt_printable) {
      toast(payload.receipt_blocked_reason || "The sale changed; receipt printing was stopped.", "warning");
      return;
    }
    // Persist what was handed over, then print the same server payload.
    try {
      const issued = unwrap(await API.post(
        base + "sales/" + encodeURIComponent(reference) + "/receipt/", { width: width }
      ));
      payload = issued.receipt || payload;
    } catch (err) {
      toast((err && err.message) || "The receipt could not be issued.", "error"); return;
    }
    JONE.ThermalReceipt.print(payload, { width: width });
  }

  function returnLineRow(line) {
    return '<div class="mart-return-line" data-sale-line="' + line.sale_line_id + '">' +
      '<label><input type="checkbox" data-return-pick ' + (line.quantity_returnable < 1 ? "disabled" : "") + '> ' +
      '<strong>' + esc(line.item_name) + '</strong> <span class="caption">' + esc(line.item_sku || "") + '</span></label>' +
      '<div class="caption">Sold ' + line.quantity_sold + ' · already returned ' + line.quantity_returned +
      ' · returnable ' + line.quantity_returnable + ' · ' + money(line.returnable_value) + '</div>' +
      '<div class="form-row"><div class="form-group"><label>Quantity to return</label>' +
      '<input type="number" min="1" max="' + line.quantity_returnable + '" step="1" value="' +
      (line.quantity_returnable > 0 ? 1 : 0) + '" data-return-qty ' + (line.quantity_returnable < 1 ? "disabled" : "") + '></div>' +
      '<div class="form-group"><label>Original store</label><input type="text" value="' +
      esc(line.location || "") + '" readonly></div></div></div>';
  }

  function collectedLines(preview) {
    const lines = [];
    document.querySelectorAll("[data-return-pick]:checked").forEach(function (box) {
      const wrap = box.closest("[data-sale-line]");
      const qty = Number(wrap.querySelector("[data-return-qty]").value);
      if (Number.isInteger(qty) && qty > 0) {
        lines.push({ sale_line_id: Number(wrap.dataset.saleLine), quantity: qty });
      }
    });
    return lines;
  }

  async function openReturn(reference) {
    if (returnBusy) return;
    returnBusy = true;
    let preview;
    try {
      preview = unwrap(await API.get(base + "sales/" + encodeURIComponent(reference) + "/return-preview/"));
    } catch (err) {
      toast((err && err.message) || "Return details could not be loaded.", "error");
      returnBusy = false; return;
    }
    if (!preview.returnable) {
      toast("This sale has no returnable items.", "warning");
      returnBusy = false; return;
    }
    const body = JONE.el("div", { class: "mart-return-modal" });
    body.innerHTML =
      '<p class="caption">Sale ' + esc(preview.sale_reference) + ' · original ' + money(preview.original_total) +
      ' · already returned ' + money(preview.returned_amount) + ' · net ' + money(preview.final_total) +
      ' · paid ' + money(preview.amount_paid) + '. Returned value is calculated by the server.</p>' +
      '<div data-return-lines>' + preview.lines.map(returnLineRow).join("") + '</div>' +
      '<div class="form-row"><div class="form-group"><label for="mm-return-reason">Reason *</label>' +
      '<input id="mm-return-reason" type="text" maxlength="255" required placeholder="e.g. Unopened bottle returned"></div>' +
      '<div class="form-group"><label for="mm-return-received">Received by</label>' +
      '<input id="mm-return-received" type="text" maxlength="120" placeholder="Name of person receiving goods"></div></div>' +
      '<div class="form-row"><div class="form-group"><label for="mm-return-method">Refund method</label>' +
      '<select id="mm-return-method"><option value="NONE">No cash refund (bill reduced)</option>' +
      '<option value="CASH">Cash from drawer</option><option value="CARD">Card / POS terminal</option>' +
      '<option value="BANK_TRANSFER">Bank transfer</option></select></div>' +
      '<div class="form-group"><label for="mm-return-session">Cash session</label>' +
      '<input id="mm-return-session" type="text" maxlength="64" placeholder="Only for cash refunds"></div></div>' +
      '<p class="caption">Cash refunds need your own open drawer. Card/bank refunds stay PROCESSING until a provider/bank reference is confirmed. Refunds above the finance threshold need manager approval.</p>' +
      '<div data-return-error class="field-error" role="alert"></div>' +
      '<div class="form-actions"><button type="button" class="btn btn-accent" data-return-submit>Record return</button></div>';
    const modal = JONE.ui.modal.open({ title: "Return Mini Mart goods · " + reference, body: body, size: "modal-lg" });
    body.querySelector("[data-return-submit]").addEventListener("click", async function () {
      if (returnBusy) return;
      const lines = collectedLines(preview);
      const reason = body.querySelector("#mm-return-reason").value.trim();
      const method = body.querySelector("#mm-return-method").value;
      const session = body.querySelector("#mm-return-session").value.trim();
      const error = body.querySelector("[data-return-error]");
      error.textContent = "";
      if (!lines.length) { error.textContent = "Select at least one item and quantity."; return; }
      if (!reason) { error.textContent = "Enter the reason for the return."; return; }
      if (method === "CASH" && !session) { error.textContent = "Enter your own open cash session for a cash refund."; return; }
      const payload = {
        lines: lines, reason: reason, refund_method: method,
        received_by: body.querySelector("#mm-return-received").value.trim(),
        idempotency_key: S.key(),
      };
      if (method === "CASH") payload.cash_session_reference = session;
      returnBusy = true;
      try {
        const result = unwrap(await API.post(
          base + "sales/" + encodeURIComponent(reference) + "/returns/", payload
        ));
        toast(result.created ? "Return recorded." : "This return was already recorded.", "success");
        if (modal && modal.close) modal.close();
        const history = $('[data-mart-history-filter]');
        if (history) history.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
      } catch (err) {
        error.textContent = (err && err.message) || "The return could not be recorded.";
      } finally {
        returnBusy = false;
      }
    });
    returnBusy = false;
  }

  function decorateHistory() {
    const box = $('[data-mart-history]');
    if (!box) return;
    box.querySelectorAll("details").forEach(function (detail) {
      const summary = detail.querySelector("summary");
      if (!summary || detail.dataset.martActions === "1") return;
      const refNode = summary.querySelector("strong");
      const reference = refNode ? refNode.textContent.trim() : "";
      if (!reference) return;
      detail.dataset.martActions = "1";
      const actions = document.createElement("div");
      actions.className = "form-actions mart-history-actions";
      actions.style.marginTop = ".5rem";
      if (allowed("minimart.receipt.print")) {
        const print = document.createElement("button");
        print.type = "button"; print.className = "btn btn-sm btn-outline";
        print.textContent = "Print receipt";
        print.addEventListener("click", function () { printReceipt(reference); });
        actions.appendChild(print);
      }
      if (allowed("minimart.return.record")) {
        const ret = document.createElement("button");
        ret.type = "button"; ret.className = "btn btn-sm btn-outline";
        ret.textContent = "Return / refund";
        ret.addEventListener("click", function () { openReturn(reference); });
        actions.appendChild(ret);
      }
      if (actions.children.length) detail.appendChild(actions);
    });
  }

  function init() {
    const box = $('[data-mart-history]');
    if (box && window.MutationObserver) {
      new MutationObserver(decorateHistory).observe(box, { childList: true, subtree: true });
    }
    decorateHistory();
    if (window.Auth && window.Auth.loadCapabilities) {
      window.Auth.loadCapabilities().then(decorateHistory).catch(function () {});
    }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
