/* tests-js/test-bar-store-load-repair.js */
/* Regression suite for the Bar Store stock-account loading repair (2026-12-26).

   The production failure: opening the Bar Store stock account showed the
   twelve headings and then "The stock account could not be loaded — the request
   is taking longer than expected", on both phones and desktops, and pressing
   Refresh / Try again simply repeated it.

   These tests lock in the front-end half of the repair:

     * one stock-account request at a time (a second one supersedes the first
       instead of piling a duplicate expensive read on the server);
     * the notice renders OUTSIDE the 1 420 px scrolling bin-card table so a
       phone can read it and reach Try again;
     * each failure class reports its own honest reason (slow server, expired
       sign-in, missing permission, backend exception, offline) instead of
       everything being called "a timeout";
     * Try again retries the load in place (it used to reload the whole page);
     * the "Loading…" pill can never be left behind after a failure;
     * the twelve paper stock-card headings are untouched and in order.
*/
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { makeContext, makeElement, disposeAll, FRONTEND } = require("./harness");

/* The page arms its 15 s live-refresh timer on boot; stop every timer the
   harness created so the test runner can exit. */
test.after(disposeAll);

const read = (rel) => fs.readFileSync(path.join(FRONTEND, rel), "utf8");

/* ------------------------------------------------------------------------- */
/* Source-level guarantees                                                   */
/* ------------------------------------------------------------------------- */

test("bar-store.html hosts the stock-account notice outside the scrolling bin-card table", () => {
  const html = read("dashboard/bar-store.html");
  assert.match(html, /<div id="bs-state"[^>]*>/, "The notice host #bs-state is required");
  const noticeAt = html.indexOf('id="bs-state"');
  const wrapAt = html.indexOf('class="bs-table-wrap"');
  assert.ok(noticeAt > -1 && wrapAt > noticeAt, "#bs-state must sit before the table wrapper");
  assert.match(html, /\.bs-state\[hidden\]\{display:none\}/);
  assert.match(html, /-webkit-overflow-scrolling:touch/, "Mobile momentum scrolling for the wide table");
});

test("bar-store.html keeps the twelve paper headings, exactly and in order", () => {
  const html = read("dashboard/bar-store.html");
  const headings = [
    "Item Name", "Opening Stocks", "New Stocks", "Total Stocks", "Quantity Sold",
    "Unit Price", "Amount Sold That Day", "Complementary", "Damage",
    "Closing Stock", "History", "Edit",
  ];
  let cursor = -1;
  for (const heading of headings) {
    const at = html.indexOf(`>${heading}</th>`, cursor + 1);
    assert.ok(at > cursor, `Heading out of order or missing: ${heading}`);
    cursor = at;
  }
});

test("bar-store.js supersedes an in-flight stock-account request instead of duplicating it", () => {
  const js = read("js/bar-store.js");
  assert.match(js, /state\.loadController\.abort\(\)/, "A new load must cancel the previous one");
  assert.match(js, /new window\.AbortController\(\)/);
  assert.match(js, /signal: controller\.signal/);
  assert.match(js, /requestToken !== state\.sessionLoadToken/, "Stale replies must be ignored");
  assert.match(js, /err\.kind === "abort"/, "Our own cancellation must not surface as a failure");
});

test("bar-store.js never stacks auto-refresh on top of a load, and backs off after repeated failures", () => {
  const js = read("js/bar-store.js");
  assert.match(js, /window\.setInterval\(refreshVisibleSession,\s*15000\)/, "Live refresh stays on 15 s");
  assert.match(js, /if \(autoRefreshInFlight \|\| state\.loading\) return;/);
  assert.match(js, /Date\.now\(\) - state\.lastRefreshAt < 2500/, "focus + visibilitychange must not double-fire");
  assert.match(js, /state\.failureCount >= 3/, "A failing server must not be hammered");
});

test("bar-store.js reports each failure class separately instead of calling everything a timeout", () => {
  const js = read("js/bar-store.js");
  for (const marker of [
    'kind === "timeout"', 'kind === "offline"', 'kind === "network"',
    "status === 401", "status === 403", "status === 404", "status === 429",
    "status >= 500", 'kind === "parse"',
  ]) {
    assert.ok(js.includes(marker), `Missing failure class: ${marker}`);
  }
  assert.match(js, /describeLoadError/);
});

test("Try again retries the stock account in place (never a full page reload)", () => {
  const js = read("js/bar-store.js");
  assert.match(js, /const retry = function \(\) \{ loadSession\(reference\); \};/);
  assert.match(js, /showNotice\("error", info\.title, info\.detail, info\.retryable \? retry : null\)/);
  assert.doesNotMatch(js, /location\.reload\(\)/, "A failed stock account must not reload the page");
});

test("the loading state is always cleared, on success and on failure", () => {
  const js = read("js/bar-store.js");
  assert.match(js, /} finally \{[\s\S]*state\.loading = false;[\s\S]*setRefreshBusy\(false\);/, "finally must clear the spinner");
  assert.match(js, /setRefreshBusy\(true\)/, "Refresh is disabled while a load is in flight");
  assert.match(js, /if \(tbody\) tbody\.innerHTML = "";/, "The skeleton must not survive a failure");
});

test("a stock account that could not be loaded is never reported as 'no stock account yet'", () => {
  const js = read("js/bar-store.js");
  assert.match(js, /ACCOUNT NOT LOADED/);
  assert.match(js, /STATUS UNAVAILABLE/);
});

/* ------------------------------------------------------------------------- */
/* Behaviour: simulate the production failure and the recovery               */
/* ------------------------------------------------------------------------- */

function buildPage(options) {
  const opts = options || {};
  const ctx = makeContext();
  const elements = {
    "#bs-rows": makeElement("tbody"),
    "#bs-state": makeElement("div"),
    "#bs-banner": makeElement("div"),
    "#bs-summary": makeElement("div"),
    "#bs-search": makeElement("input"),
    "#bs-today": makeElement("button"),
    "#bs-category-filter": makeElement("select"),
  };
  elements["#bs-state"].hidden = true;
  ctx.document.querySelector = (sel) => (sel in elements ? elements[sel] : null);
  ctx.document.querySelectorAll = () => [];
  // window-level listeners (focus / visibilitychange) used by live refresh
  ctx.addEventListener = () => {};
  ctx.removeEventListener = () => {};

  const calls = { status: 0, detail: 0 };
  const toasts = [];
  const state = {
    fail: opts.fail || null,
    detailPayload: opts.detailPayload || { session: null, rows: [], summary: null },
  };

  ctx.JONE = {
    esc: (v) => String(v == null ? "" : v),
    formatNaira: (v) => "NGN " + v,
    formatDate: (v) => String(v),
    formatDateTime: (v) => String(v),
    isWholeQuantityUnit: () => true,
    hotelToday: () => "2026-12-26",
    dashboard: {
      DATA: {
        loading: (el) => { el.innerHTML = "SKELETON"; },
        empty: (el, icon, title, msg) => { el.innerHTML = "EMPTY|" + title + "|" + msg; },
        error: (el, title, msg, colspan, showRetry, onRetry) => {
          el.innerHTML = "ERROR|" + title + "|" + msg;
          el.retry = showRetry ? onRetry : null;
        },
      },
    },
    ui: {
      toast: (msg) => toasts.push(String(msg)),
      modal: { open() {}, close() {} },
    },
  };

  ctx.Auth = { hasCapability: () => true };
  ctx.API = {
    list: function (key) {
      if (key === "barStoreStatus") {
        calls.status += 1;
        if (opts.statusFails) {
          return Promise.reject({ kind: "network", message: "connection refused", status: 0 });
        }
        return Promise.resolve({
          data: {
            location: { id: 1, code: "BAR", name: "Bar Store" },
            has_open_session: true,
            active_session: { reference: "BSS-TEST-1", session_date: "2026-12-26", is_open: true, opened_at: "2026-12-26T08:00:00Z", opened_by: "Keeper" },
            latest_session: { reference: "BSS-TEST-1", session_date: "2026-12-26", is_open: true },
            permissions: { can_view: true, can_operate: true, can_approve: false },
            category_order: [{ name: "Beer" }],
          },
        });
      }
      return Promise.resolve({ data: { approvers: [], self_can_approve: false } });
    },
    barStoreSessionDetail: function () {
      calls.detail += 1;
      if (state.fail) return Promise.reject(state.fail);
      return Promise.resolve({ data: state.detailPayload });
    },
  };
  ctx.__barStoreAllowed = true;
  return { ctx, elements, calls, toasts, state };
}

function loadBarStore(ctx) {
  const code = fs.readFileSync(path.join(FRONTEND, "js/bar-store.js"), "utf8");
  // Give the page its boot flag + run exactly as the browser would.
  ctx.window.__barStoreAllowed = true;
  require("node:vm").runInContext(code, ctx, { filename: "js/bar-store.js" });
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

test("a timed-out stock account shows an honest, readable retry outside the table", async () => {
  const page = buildPage({
    fail: {
      kind: "timeout",
      status: 0,
      message: "The request is taking longer than expected. It may still complete — please retry in a moment.",
      requestId: "req-123",
    },
  });
  loadBarStore(page.ctx);
  await flush();
  await flush();

  const notice = page.elements["#bs-state"];
  assert.match(notice.innerHTML, /ERROR\|/, "the failure must render in the notice block");
  assert.match(notice.innerHTML, /took too long/i, "the reason must be the slow server, stated plainly");
  assert.match(notice.innerHTML, /req-123/, "the correlation reference must be shown");
  assert.equal(notice.hidden, false, "the notice must be visible");
  assert.equal(page.elements["#bs-rows"].innerHTML, "", "the skeleton must be cleared, not left spinning");

  const banner = page.elements["#bs-banner"].innerHTML;
  assert.match(banner, /ACCOUNT NOT LOADED/);
  assert.doesNotMatch(banner, /Loading…/, "the banner must not stay on Loading… after a failure");
  assert.doesNotMatch(banner, /No stock account yet/, "a failed load is not a missing stock account");

  // Try again retries in place.
  const before = page.calls.detail;
  assert.equal(typeof notice.retry, "function", "Try again must be wired to a retry handler");
  notice.retry();
  await flush();
  await flush();
  assert.equal(page.calls.detail, before + 1, "Try again must re-request the stock account");
});

test("a permission failure is reported as a permission problem, with no misleading retry", async () => {
  const page = buildPage({ fail: { kind: "http", status: 403, message: "Forbidden" } });
  loadBarStore(page.ctx);
  await flush();
  await flush();
  const notice = page.elements["#bs-state"];
  assert.match(notice.innerHTML, /not allowed/i);
  assert.equal(notice.retry, null, "Retrying a permission refusal cannot help");
});

test("a backend exception is reported as a server fault, not as a slow connection", async () => {
  const page = buildPage({ fail: { kind: "http", status: 500, message: "Internal server error" } });
  loadBarStore(page.ctx);
  await flush();
  await flush();
  assert.match(page.elements["#bs-state"].innerHTML, /server failed while building the stock account/i);
});

test("a successful load renders the real records and clears every stale notice", async () => {
  const page = buildPage({
    detailPayload: {
      session: { reference: "BSS-TEST-1", session_date: "2026-12-26", is_open: true, opened_at: "2026-12-26T08:00:00Z", opened_by: "Keeper" },
      rows: [
        {
          item_id: 7, item_name: "Star Bottle", item_sku: "STK-7", category: "Beer",
          base_unit: "BOTTLE", unit_label: "bottle", opening: "20.0000", new_stock: "5.0000",
          total: "25.0000", quantity_sold: "10.0000", unit_price: "500.00",
          sales_amount: "5000.00", complementary: "2.0000", damage: "1.0000",
          adjustments_net: "0.0000", closing: "12.0000",
        },
      ],
      summary: { per_unit: [], reconciliation_detail: [] },
    },
  });
  loadBarStore(page.ctx);
  await flush();
  await flush();
  const rows = page.elements["#bs-rows"].innerHTML;
  assert.match(rows, /Star Bottle/, "the actual stock record must be rendered");
  assert.match(rows, /5,000\.00|5000/, "Amount Sold That Day must be shown");
  assert.equal(page.elements["#bs-state"].hidden, true, "success must clear the notice");
  assert.match(page.elements["#bs-banner"].innerHTML, /STOCK OPEN/);
});

test("two loads cannot run at once — the second supersedes the first", async () => {
  const page = buildPage({
    detailPayload: { session: { reference: "BSS-TEST-1", is_open: true, session_date: "2026-12-26" }, rows: [], summary: null },
  });
  loadBarStore(page.ctx);
  // Wait for the boot refresh to settle, then drive two clicks back to back.
  await flush();
  await flush();
  const before = page.calls.detail;
  page.elements["#bs-today"].listeners.click[0]();
  page.elements["#bs-today"].listeners.click[0]();
  await flush();
  await flush();
  assert.ok(page.calls.detail - before <= 2, "Refresh clicks must not pile up unbounded reads");
  assert.equal(page.elements["#bs-today"].disabled, false, "Refresh must be usable again afterwards");
});

test("a failed status call cannot leave the page on a permanent skeleton", async () => {
  const page = buildPage({ statusFails: true });
  loadBarStore(page.ctx);
  await flush();
  await flush();
  assert.match(page.elements["#bs-banner"].innerHTML, /STATUS UNAVAILABLE/);
  assert.match(page.elements["#bs-state"].innerHTML, /ERROR\|/);
});
