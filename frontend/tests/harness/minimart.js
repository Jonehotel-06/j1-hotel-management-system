/* Harness for issue 2: the folio settlement note in js/minimart.js. */
window.JONE = {
  esc: function (v) { return String(v == null ? '' : v); },
  formatNaira: function (v) { return 'NGN ' + Number(v || 0).toLocaleString('en-NG'); },
  ui: { toast: function () {} }
};
window.API = {
  get: function () { return Promise.resolve({ data: { results: [], summary: {} } }); },
  post: function () { return Promise.resolve({ data: {} }); }
};
/* Only what minimart.js needs from its collaborator module. */
window.ReceptionServices = {
  base: '/api/admin/',
  key: function () { return Promise.resolve([]); },
  guests: function () { return Promise.resolve([]); },
  loading: function () { return function () {}; },
  error: function () { return ''; },
  unwrap: function (r) { return (r && r.data) || {}; }
};

/* minimart.js wires the real Mini Mart form on load, so the harness has to
   provide every node it dereferences. These are empty mount points: the
   assertion in this test is about the folio note wording, not the layout. */
var MOUNT = [
  ['div', 'data-mart-message'], ['input', 'mart-search'], ['select', 'mart-category'],
  ['select', 'mart-payment'], ['div', 'data-mart-products'], ['div', 'data-mart-cart'],
  ['div', 'data-mart-total'], ['select', 'mart-customer'], ['select', 'mart-guest'],
  ['select', 'mart-booking'], ['form', 'data-mart-checkout'], ['button', 'data-mart-submit'],
  ['div', 'data-mart-checkout-hint'], ['button', 'data-mart-clear'],
  ['div', 'data-mart-recovery'], ['button', 'data-mart-recover'],
  ['select', 'mart-session'], ['input', 'mart-amount'], ['input', 'mart-reference'],
  ['div', 'data-mart-amount-field'], ['div', 'data-mart-guest-fields'],
  ['div', 'data-mart-reference-field'], ['div', 'data-mart-session-field'],
  ['div', 'data-mart-session-summary'], ['div', 'data-mart-room-charge-hint'],
  ['div', 'data-mart-summary'], ['form', 'data-mart-history-filter'],
  ['div', 'data-mart-history'], ['div', 'data-mart-page'],
  ['button', 'data-mart-prev'], ['button', 'data-mart-next'], ['button', 'data-mart-refresh']
];

function __mount() {
  MOUNT.forEach(function (entry) {
    var tag = entry[0];
    var key = entry[1];
    var isData = key.indexOf('data-') === 0;
    if (isData ? document.querySelector('[' + key + ']') : document.getElementById(key)) return;
    var el = document.createElement(tag);
    if (isData) el.setAttribute(key, '');
    else el.id = key;
    if (isData && key === 'data-mart-checkout') {
      var submit = document.createElement('button');
      submit.type = 'submit';
      submit.setAttribute('data-mart-submit', '');
      submit.textContent = 'Confirm sale';
      el.appendChild(submit);
    }
    if (tag === 'select') {
      var cash = document.createElement('option');
      cash.value = 'CASH';
      cash.textContent = 'Cash';
      el.appendChild(cash);
    }
    document.body.appendChild(el);
  });
}
__mount();
