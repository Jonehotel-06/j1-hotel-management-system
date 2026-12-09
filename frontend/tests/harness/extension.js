/* Harness for issue 5: the stay-extension dialog in js/dashboard.js.
 *
 * dashboard.js exposes its components on window.JONE.dashboard only after its
 * boot path resolves, so the browser chrome it touches at load is stubbed here.
 * Nothing about the extension dialog itself is stubbed.
 */
window.__calls = [];
/* The dialog enables Confirm only when the quote says the nights are
   available (`available: true`); a quote that omits it leaves Confirm disabled,
   which is why the stub must match the real payload. */
window.__quote = {
  available: true,
  total_nights_after_extension: 2,
  amount_due_before_extension: '25000.00',
  conflicts: [],
  extension_amount: '25000.00',
  additional_nights: 1,
  new_check_out: '2026-12-06',
  nightly_rate: '25000.00',
  nightly_breakdown: [],
  booking_reference: 'J1-2026-0001',
  currency: 'NGN'
};
window.__history = { can_extend: true, original_check_out: '2026-12-05', count: 0 };

/* The names must match js/api.js, or the dialog silently never quotes and the
   test would "pass" without exercising the confirm path. js/api.js exposes
   quoteStayExtension (extend-quote) and extendStay (extend-stay). */
window.API = {
  quoteStayExtension: function (lookup, body) {
    window.__calls.push({ op: 'quote', body: body });
    return Promise.resolve({ data: window.__quote });
  },
  extendStay: function (lookup, body, opts) {
    window.__calls.push({ op: 'confirm', body: body, headers: (opts || {}).headers });
    return Promise.resolve({ data: { booking: {}, extension: {} }, message: 'Stay extended.' });
  },
  get: function () { return Promise.resolve({ data: window.__history }); },
  post: function () { return Promise.resolve({ data: {} }); }
};

window.JONE = {
  esc: function (v) { return String(v == null ? '' : v); },
  formatNaira: function (v) { return 'NGN ' + Number(v || 0).toLocaleString('en-NG'); },
  formatDate: function (v) { return String(v || ''); },
  formatDateTime: function (v) { return String(v || ''); },
  guardSubmit: function () { return true; },
  releaseGuard: function () {},
  icons: { inject: function () {} },
  ui: {
    toast: function (m, k) { (window.__toasts = window.__toasts || []).push({ m: m, k: k }); },
    confirm: function () { return Promise.resolve(true); }
  }
};

/* dashboard.js reads these during boot; the extension dialog does not. */
window.JONE.auth = window.JONE.auth || { getUser: function () { return null; }, logout: function () {} };
window.JONE.navigation = window.JONE.navigation || { mount: function () {} };
window.JONE.theme = window.JONE.theme || { init: function () {} };
window.JONE.hotelData = window.JONE.hotelData || {};

/* A sidebar/header mount point so dashboard.js's boot does not throw. */
document.addEventListener('DOMContentLoaded', function () {
  if (!document.querySelector('[data-sidebar]')) {
    var sb = document.createElement('aside');
    sb.setAttribute('data-sidebar', '');
    document.body.appendChild(sb);
  }
});

/* dashboard.js renders icons through JONE.icons; the real one comes from
   js/icons.js, which this harness does not load. SVG-free no-ops are enough —
   the extension dialog's behaviour is not icon-dependent. */
window.JONE.icons = window.JONE.icons || {};
window.JONE.icons.get = function () { return ''; };
window.JONE.icons.svg = function () { return ''; };
window.JONE.icons.inject = function () {};
window.JONE.icons.replace = function () {};
