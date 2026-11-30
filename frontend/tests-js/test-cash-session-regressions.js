/* Regression tests for cash-session banner sync, PENDING_REVIEW guarding,
   prefill clearing on close, and Accounting / Payroll / Mini Mart / Payments
   cash-session wiring.

   Run from /frontend: node --test tests-js/test-cash-session-regressions.js */
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { makeContext, makeElement, loadScript, disposeAll, FRONTEND } = require("./harness");

test.after(() => disposeAll());

const read = (rel) => fs.readFileSync(path.join(FRONTEND, rel), "utf8");

function bootDashboard(opts) {
  opts = opts || {};
  const ctx = makeContext({ pathname: "/dashboard/payments.html" });
  const prefillInputs = opts.prefillInputs || [];
  const docQueryAll = ctx.document.querySelectorAll.bind(ctx.document);
  ctx.document.querySelectorAll = (selector) => {
    if (selector === "[data-desk-cash-prefill]") return prefillInputs;
    return docQueryAll(selector);
  };
  ctx.window.Auth = {
    state: { user: { email: opts.email || "desk@hotel.test", role: opts.role || "receptionist" } },
    hasCapability: (code) => (opts.caps || ["cash_session.open", "cash_session.close"]).includes(code),
  };
  loadScript(ctx, "js/config.js");
  loadScript(ctx, "js/utils.js");
  loadScript(ctx, "js/dashboard.js");
  return ctx;
}

test("deskCash.refresh isolates via mine=1, detects PENDING_REVIEW, and renders pending banner", async () => {
  const input = makeElement("input");
  input.value = "STALE-OLD";
  input.readOnly = true;
  const ctx = bootDashboard({ prefillInputs: [input] });
  const listCalls = [];
  ctx.window.API = {
    list: async (resource, params) => {
      listCalls.push({ resource, params });
      if (params.status === "OPEN") {
        // Even if another cashier's row appeared, mine=1 + email filters it out.
        return { data: [{ reference: "CSH-OTHER", status: "OPEN", cashier_email: "other@hotel.test" }] };
      }
      if (params.status === "PENDING_REVIEW") {
        return {
          data: [{
            reference: "CSH-PEND-99",
            status: "PENDING_REVIEW",
            cashier_email: "desk@hotel.test",
            variance: "-500.00",
          }],
        };
      }
      return { data: [] };
    },
  };

  const desk = ctx.window.JONE.dashboard.deskCash;
  const open = await desk.refresh();
  assert.equal(open, null);
  assert.equal(listCalls[0].params.mine, 1);
  assert.equal(listCalls[1].params.status, "PENDING_REVIEW");
  assert.equal(listCalls[1].params.mine, 1);
  assert.equal(desk.pendingSession().reference, "CSH-PEND-99");
  assert.equal(input.value, "", "stale prefill must clear when no OPEN drawer exists");
  assert.equal(input.readOnly, false);

  const host = makeElement("div");
  desk.renderBanner(host);
  assert.match(host.innerHTML, /data-desk-cash-state="pending-review"/);
  assert.match(host.innerHTML, /CSH-PEND-99/);
  assert.doesNotMatch(host.innerHTML, /data-desk-cash-open/);
});

test("deskCash.openDrawer rejects non-OPEN responses and notifies listeners + prefills on OPEN", async () => {
  const input = makeElement("input");
  const ctx = bootDashboard({ prefillInputs: [input] });
  const desk = ctx.window.JONE.dashboard.deskCash;
  const events = [];
  desk.onChange((cur, pend) => events.push({ cur: cur && cur.reference, pend: pend && pend.reference }));

  // 1. Guard if server ever returns PENDING_REVIEW from open endpoint.
  ctx.window.API = {
    openPosCashSession: async () => ({
      data: { reference: "CSH-BLOCKED", status: "PENDING_REVIEW", cashier_email: "desk@hotel.test" },
    }),
  };
  await assert.rejects(() => desk.openDrawer("100"), /CSH-BLOCKED/);
  assert.equal(desk.session(), null);
  assert.equal(desk.pendingSession().reference, "CSH-BLOCKED");
  assert.equal(input.value, "");

  // 2. Real OPEN response fills inputs immediately and notifies listeners.
  ctx.window.API = {
    openPosCashSession: async () => ({
      data: { reference: "CSH-OPEN-1", status: "OPEN", expected_cash: "100.00", cashier_email: "desk@hotel.test" },
    }),
    closePosCashSession: async () => ({
      data: { reference: "CSH-OPEN-1", status: "CLOSED", variance: "0.00" },
    }),
  };
  const opened = await desk.openDrawer("100");
  assert.equal(opened.reference, "CSH-OPEN-1");
  assert.equal(input.value, "CSH-OPEN-1");
  assert.equal(input.readOnly, true);
  assert.equal(events[events.length - 1].cur, "CSH-OPEN-1");

  // 3. Closing drawer clears the prefill and notifies listeners.
  await desk.closeDrawer("100", "balanced");
  assert.equal(desk.session(), null);
  assert.equal(input.value, "");
  assert.equal(input.readOnly, false);
  assert.equal(events[events.length - 1].cur, null);
});

test("payments.html, check-out.html, laundry.html, accounting.html, payroll.html, minimart.html, and pos.html mount and sync drawers cleanly", () => {
  const payments = read("dashboard/payments.html");
  assert.match(payments, /DESK\.onChange\(paint\)/);
  assert.match(payments, /form\.reset\(\);\s*syncEvidence\(\);/);
  assert.match(payments, /pendingSession/);

  const checkout = read("dashboard/check-out.html");
  assert.match(checkout, /cash\.onChange\(paint\)/);
  assert.match(checkout, /syncClearanceDrawer/);

  const laundry = read("dashboard/laundry.html");
  assert.match(laundry, /cash\.onChange\(paint\)/);

  const accounting = read("dashboard/accounting.html");
  assert.match(accounting, /data-desk-cash-panel/);
  assert.match(accounting, /mountAccountingDeskCash/);
  assert.match(accounting, /deskCash\.refresh\(\)/);

  const payroll = read("dashboard/payroll.html");
  assert.match(payroll, /data-desk-cash-panel/);
  assert.match(payroll, /mountPayrollDeskCash/);
  assert.match(payroll, /desk\.requireReference/);

  const minimartHtml = read("dashboard/minimart.html");
  assert.match(minimartHtml, /data-desk-cash-panel/);
  assert.match(minimartHtml, /mountMiniMartDeskCash/);

  const minimartJs = read("js/minimart.js");
  assert.match(minimartJs, /desk\.onChange\(\(\)=>\{refresh\(\);\}\)/);
  assert.match(minimartJs, /pendingDrawer\(\)/);

  const pos = read("dashboard/pos.html");
  assert.match(pos, /status:"OPEN",mine:1/);
  assert.match(pos, /status:"PENDING_REVIEW",mine:1/);
  assert.match(pos, /async function openReturnModal\(reference\)\{\s*await loadDrawer\(\);/);
  assert.match(pos, /async function recordRefund\(reference\)\{\s*await loadDrawer\(\);/);
});
