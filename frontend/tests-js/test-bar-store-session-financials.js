"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { FRONTEND } = require("./harness");

const read = (rel) => fs.readFileSync(path.join(FRONTEND, rel), "utf8");

test("Bar Store session summary renders backend financial figures and accountability details", () => {
  const js = read("js/bar-store.js");
  const html = read("dashboard/bar-store.html");

  for (const [label, field] of [
    ["Cash Received", "cash_received"],
    ["POS/Card Received", "pos_card_received"],
    ["Bank Transfer Received", "bank_transfer_received"],
    ["Total Amount Sold", "total_amount_sold"],
  ]) {
    assert.ok(js.includes(`financialCard('${label}', financial.${field}`), `Missing ${label} financial card`);
  }
  for (const field of [
    "total_received", "sales_value_before_returns", "sales_returns", "sales_reversals",
    "sales_return_reversals", "cash_collections_reversed", "pos_card_collections_reversed",
    "bank_transfer_collections_reversed", "other_collections_reversed", "cash_refunded", "pos_card_refunded",
    "bank_transfer_refunded", "other_refunded", "cash_refund_reversals_received",
    "pos_card_refund_reversals_received", "bank_transfer_refund_reversals_received",
    "other_refund_reversals_received", "net_received", "outstanding_balance",
    "pending_refunds", "other_received",
  ]) {
    assert.ok(js.includes(`financial.${field}`), `Missing financial accountability field: ${field}`);
  }

  assert.match(js, /JONE\.formatNaira\(value\)/, "All money figures should use the existing Naira formatter");
  assert.match(js, /financial\.window_start[\s\S]*financial\.window_end/, "Session boundaries must be visible");
  assert.match(js, /session\.opened_at[\s\S]*session\.opened_by[\s\S]*session\.closed_at[\s\S]*session\.closed_by/,
    "Session staff and open/close timestamps must be visible");
  assert.match(js, /window\.setInterval\(refreshVisibleSession,\s*15000\)/, "Session figures should refresh automatically");
  assert.match(html, /\.bs-financial-grid\{[^}]*grid-template-columns:repeat\(4,minmax\(0,1fr\)\)/);
  assert.match(html, /@media\(max-width:800px\)\{\.bs-financial-grid/);
  assert.match(html, /@media\(max-width:480px\)\{\.bs-financial-summary/);
});
