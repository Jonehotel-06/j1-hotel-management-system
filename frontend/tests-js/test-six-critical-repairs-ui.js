/* Regression tests for the 6 critical hotel-operations repairs (frontend).
   Run from /frontend: node --test tests-js/test-critical-repairs-ui.js */
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { makeContext, loadScript, FRONTEND } = require("./harness");

const read = (rel) => fs.readFileSync(path.join(FRONTEND, rel), "utf8");

test("sticky headers CSS covers .table-sticky-wrap, .table-wrap.table-scroll and .bs-table-wrap", () => {
  const css = read("css/dashboard.css");
  assert.match(css, /\.table-sticky-wrap/);
  assert.match(css, /position:\s*sticky;\s*top:\s*0;/);
  assert.match(css, /@media print[\s\S]*\.table-sticky-wrap/);

  const barStore = read("dashboard/bar-store.html");
  assert.match(barStore, /\.bs-table-wrap\{[^}]*overflow:auto[^}]*max-height:/);
  assert.match(barStore, /\.bs-table thead th\{[^}]*z-index:3/);
  assert.match(barStore, /\.bs-table thead \.bs-sticky\{z-index:4\}/);
  assert.doesNotMatch(barStore, /nth-child\(even\)\s*\.bs-sticky\{background:var\(--color-surface-alt,rgba/);

  const inv = read("dashboard/inventory.html");
  assert.ok((inv.match(/table-sticky-wrap/g) || []).length >= 11, "Inventory tables must use table-sticky-wrap");
  assert.match(inv, /class="table-wrap table-scroll"/, "Profitability wrapper class must remain intact");
});

test("inventory.html exposes Category order modal and opening stock effective_date", () => {
  const inv = read("dashboard/inventory.html");
  assert.match(inv, /data-inv-categories/);
  assert.match(inv, /inventoryCategoriesReorder/);
  assert.match(inv, /inventorySettings/);
  assert.match(inv, /name:\s*"effective_date"/);
});

test("bar-store.html and bar-store.js preserve 12 bin-card columns and repair session lifecycle", () => {
  const html = read("dashboard/bar-store.html");
  for (const heading of [
    "Item Name", "Opening Stocks", "New Stocks", "Total Stocks", "Quantity Sold",
    "Unit Price", "Amount Sold That Day", "Complementary", "Damage",
    "Closing Stock", "History", "Edit",
  ]) {
    assert.ok(html.includes(`>${heading}</th>`), `Missing Bar Store heading: ${heading}`);
  }
  assert.match(html, /id="bs-category-filter"/);

  const js = read("js/bar-store.js");
  assert.match(js, /id="bs-open-date"/, "Open Stock modal must provide a stock date picker");
  assert.doesNotMatch(js, /create\("barStoreSessions",\s*\{\s*\}\)/, "Must not blindly POST {} to open session");
  assert.match(js, /setModalError/, "Modals must show inline errors instead of closing/toasting blindly");
  assert.match(js, /data-bs-jump-current/, "Historical view should offer Back to current button");
  assert.doesNotMatch(js, /"Try a wider date range or clear the filters\.",\s*7\)/, "Sessions table has 6 columns");
});

test("pos.html wires category move up/down reordering to posMenuCategoriesReorder", () => {
  const pos = read("dashboard/pos.html");
  const cfg = read("js/config.js");
  assert.match(cfg, /posMenuCategoriesReorder:\s*"\/api\/admin\/pos\/menu\/categories\/reorder\/"/);
  assert.match(pos, /data-pos-move-category="up"/);
  assert.match(pos, /data-pos-move-category="down"/);
  assert.match(pos, /posMenuCategoriesReorder/);
});

test("settings.html exposes opening_stock_commencement_date", () => {
  const settings = read("dashboard/settings.html");
  assert.match(settings, /id="st-opening-stock-date"/);
  assert.match(settings, /name="opening_stock_commencement_date"/);
  assert.match(settings, /"opening_stock_commencement_date"/);
});

test("dashboard.js & auth.js admit combined Storekeeper+Accountant via capabilities while keeping single roles isolated", () => {
  const ctx = makeContext();
  ctx.window.API = { setTokenProvider() {}, getToken() { return null; }, list() {}, get() {} };
  ctx.window.APP_CONFIG = {
    API_ENDPOINTS: {},
    STORAGE: { THEME: "jone.theme", AUTH: "jone.auth", BOOKING: "jone.booking.draft", SESSION: "jone.session", TERMINAL: "jone.terminal.reference" },
  };
  loadScript(ctx, "js/utils.js");
  loadScript(ctx, "js/auth.js");
  loadScript(ctx, "js/dashboard.js");
  const { Auth, JONE } = ctx.window;

  // Regular storekeeper (no Accountant capability) cannot open accounting.html or payments.html.
  Auth.state.role = "storekeeper";
  Auth.state.capabilities = ["inventory.manage", "inventory.record", "bar_store.view"];
  Auth.state.capabilitiesLoaded = true;
  assert.equal(JONE.dashboard.canOpenPage("inventory.html"), true);
  assert.equal(JONE.dashboard.canOpenPage("bar-store.html"), true);
  assert.equal(JONE.dashboard.canOpenPage("accounting.html"), false);
  assert.equal(JONE.dashboard.canOpenPage("payments.html"), false);

  // Storekeeper with Accountant capabilities CAN open both sets of screens.
  Auth.state.capabilities = [
    "inventory.manage", "inventory.record", "bar_store.view",
    "reports.financial.view", "payment.read", "payroll.view",
  ];
  assert.equal(JONE.dashboard.canOpenPage("inventory.html"), true);
  assert.equal(JONE.dashboard.canOpenPage("bar-store.html"), true);
  assert.equal(JONE.dashboard.canOpenPage("accounting.html"), true);
  assert.equal(JONE.dashboard.canOpenPage("accounting-ledger.html"), true);
  assert.equal(JONE.dashboard.canOpenPage("payments.html"), true);
  assert.equal(JONE.dashboard.canOpenPage("receipts.html"), true);
  assert.equal(JONE.dashboard.canOpenPage("payroll.html"), true);
  // Still denied unrelated admin-only screens!
  assert.equal(JONE.dashboard.canOpenPage("settings.html"), false);
  assert.equal(JONE.dashboard.canOpenPage("audit-logs.html"), false);

  // Accountant with Storekeeper capabilities can open Inventory & Bar Store too.
  Auth.state.role = "accountant";
  Auth.state.capabilities = ["reports.financial.view", "payment.read", "inventory.manage", "bar_store.view"];
  assert.equal(JONE.dashboard.canOpenPage("accounting.html"), true);
  assert.equal(JONE.dashboard.canOpenPage("inventory.html"), true);
  assert.equal(JONE.dashboard.canOpenPage("bar-store.html"), true);
  assert.equal(JONE.dashboard.canOpenPage("settings.html"), false);
});

test("staff-profile.html exposes Assign Combined Duty preset control", () => {
  const sp = read("dashboard/staff-profile.html");
  assert.match(sp, /id="sp-btn-duty-preset"/);
  assert.match(sp, /duty_preset/);
  assert.match(sp, /Additional Combined Duties/);
});
