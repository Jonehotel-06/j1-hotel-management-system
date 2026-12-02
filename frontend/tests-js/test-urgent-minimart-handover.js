'use strict';
const test = require('node:test'), assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path');
const root = path.resolve(__dirname, '..');
const mart = fs.readFileSync(path.join(root, 'js/minimart.js'), 'utf8');
const checkout = fs.readFileSync(path.join(root, 'dashboard/check-out.html'), 'utf8');
test('room-charge sales link to the booking folio with honest non-attribution', () => {
  assert.match(mart, /check-out\.html\?ref=/);
  assert.match(mart, /payments are not attributed to individual Mini Mart orders/);
  assert.match(mart, /Record cash and transfer separately/);
});
test('switching away from cash clears the checkout drawer reference', () => {
  assert.match(checkout, /methodSelect\.addEventListener\("change", syncSettlementDrawer\)/);
  assert.match(checkout, /drawerEl\.value = cashSelected && drawerSession \? drawerSession\.reference : ""/);
});
