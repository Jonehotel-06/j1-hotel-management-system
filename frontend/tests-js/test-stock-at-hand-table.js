/* Stock at Hand — cumulative spreadsheet contract.

   The page must show Opening Stock, General Total, Last Replenished,
   Last Replenishment Date, Last Issued Out, Last Issue Date, Total Issued,
   Balance and Last Updated, and it must render the SERVER's figures rather
   than doing stock arithmetic in the browser.

   Run from /frontend: node --test tests-js/test-stock-at-hand-table.js */
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const FRONTEND = path.resolve(__dirname, "..");
const PAGE = fs.readFileSync(path.join(FRONTEND, "dashboard", "inventory.html"), "utf8");

/** Pull one top-level `function name(...) { ... }` body out of the page. */
function extractFunction(source, name) {
  const start = source.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `function ${name} is missing from inventory.html`);
  let depth = 0;
  let index = source.indexOf("{", start);
  for (; index < source.length; index += 1) {
    if (source[index] === "{") depth += 1;
    else if (source[index] === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(start, index + 1);
    }
  }
  throw new Error(`unbalanced braces in ${name}`);
}

function loadHelpers() {
  const names = [
    "historyOf", "histQty", "histWhen", "histWho", "histTitle", "stockHistoryCells",
  ];
  const source = names.map((name) => extractFunction(PAGE, name)).join("\n");
  const sandbox = {
    Math, Number, String, Array, Object, Boolean, JSON,
    qtyLabel: (value) => (value == null ? "" : String(value)),
    date: (value) => (value ? String(value) : ""),
    JONE: { esc: (value) => String(value == null ? "" : value) },
  };
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox);
  return sandbox;
}

const ROW = {
  id: 7,
  item_sku: "WATER-50CL",
  item_name: "Bottled water 50cl",
  quantity_on_hand: "14.0000",
  reorder_level: "5.0000",
  last_movement_at: "2026-12-10T09:30:00+01:00",
  history: {
    opening_stock: "2.0000",
    opening_recorded_at: "2026-01-02T08:00:00+01:00",
    general_total: "22.0000",
    received_total: "20.0000",
    last_replenished_quantity: "4.0000",
    last_replenishment_at: "2026-12-08T11:15:00+01:00",
    last_replenishment_by: "keeper@staff.dev",
    last_issued_quantity: "3.0000",
    last_issue_at: "2026-12-10T09:30:00+01:00",
    last_issue_by: "keeper@staff.dev",
    last_issue_department: "HOUSEKEEPING",
    last_issue_department_label: "Housekeepers",
    total_issued: "8.0000",
    balance: "14.0000",
    ledger_balance: "14.0000",
    ledger_matches_projection: true,
    last_updated: "2026-12-10T09:30:00+01:00",
  },
};

test("the table head declares every required Stock at Hand column", () => {
  for (const heading of [
    "Stock Item", "Opening Stock", "General Total", "Last Replenished",
    "Last Replenishment Date", "Last Issued Out", "Last Issue Date",
    "Total Issued", "Balance", "Last Updated",
  ]) {
    assert.ok(PAGE.includes(`>${heading}`), `the table head is missing "${heading}"`);
  }
  // The columns removed in this change must not survive in the head.
  assert.ok(!/>Reorder level</.test(PAGE), "the Reorder level column was replaced by the history columns");
});

test("a row renders the server's cumulative figures", () => {
  const helpers = loadHelpers();
  const cells = String(helpers.stockHistoryCells(ROW));
  // Opening 2, General Total 22, last replenished 4, last issued 3, issued 8.
  assert.ok(cells.includes(">2.0000<"), "opening stock");
  assert.ok(cells.includes(">22.0000<"), "general total");
  assert.ok(cells.includes(">4.0000<"), "last replenished");
  assert.ok(cells.includes(">3.0000<"), "last issued out");
  assert.ok(cells.includes(">8.0000<"), "total issued");
  assert.ok(cells.includes(">14.0000<"), "balance");
  assert.ok(cells.includes('title="Recorded by keeper@staff.dev"'), "replenishment audit tooltip");
  assert.ok(
    cells.includes('title="Issued by keeper@staff.dev \\u00b7 Housekeepers"'),
    "issue audit tooltip"
  );
});

test("General Total is the server value, never a sum done in the browser", () => {
  const helpers = loadHelpers();
  // Report a general total that the naive opening+latest would get wrong; the
  // page must print exactly what the server said.
  const row = JSON.parse(JSON.stringify(ROW));
  row.history.general_total = "97.0000";
  assert.ok(String(helpers.stockHistoryCells(row)).includes(">97.0000<"));
});

test("a balance with no ledger history shows a dash, never a fabricated zero", () => {
  const helpers = loadHelpers();
  const bare = { id: 9, item_sku: "NEW-1", item_name: "New item", quantity_on_hand: "0.0000" };
  const cells = String(helpers.stockHistoryCells(bare));
  // Eight unknown quantities render as an em dash (the page writes the escape
  // sequence); only the real balance is a number.
  assert.equal((cells.match(/\\u2014/g) || []).length, 8, "unknown history renders em dashes");
  assert.ok(cells.includes("<strong>0.0000</strong>"), "the real balance is still shown");
});

test("a ledger/projection mismatch is surfaced instead of hidden", () => {
  const helpers = loadHelpers();
  const row = JSON.parse(JSON.stringify(ROW));
  row.history.ledger_matches_projection = false;
  row.history.ledger_balance = "15.0000";
  const cells = String(helpers.stockHistoryCells(row));
  assert.ok(cells.includes("Check ledger"), "the discrepancy is visible to the staff member");
});

test("the History action loads the immutable movement ledger for one item", () => {
  assert.ok(/async function openStockHistory/.test(PAGE), "openStockHistory is defined");
  assert.ok(/API\.list\("inventoryMovements"/.test(PAGE), "it reads the movements endpoint");
  assert.ok(/data-inv-history=/.test(PAGE), "each row offers a History button");
  assert.ok(/immutable ledger entry/.test(PAGE), "the dialog states the records are immutable");
});

test("no stock arithmetic is performed in the page", () => {
  const functions = [
    extractFunction(PAGE, "stockHistoryCells"),
    extractFunction(PAGE, "histQty"),
  ].join("\n");
  const code = functions.replace(/\/\*[\s\S]*?\*\//g, "").replace(/\/\/.*$/gm, "");
  for (const forbidden of ["opening_stock + ", "quantity_on_hand - ", "reduce(", "sum("]) {
    assert.ok(!code.includes(forbidden), `the page must not compute stock itself (${forbidden})`);
  }
});
