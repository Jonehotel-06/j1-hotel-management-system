/* Harness for issue 1: loads the SHIPPED enquiries reply composer.
 *
 * The markup block and the inline script block are sliced out of
 * dashboard/enquiries.html at run time, so this test cannot drift from the
 * page the desk actually uses. Only the network (window.API) and the JONE
 * helpers are stubbed; nothing about the composer is re-implemented.
 */
window.__calls = [];
window.__replyResponse = null;
window.__replyHistory = [];
window.current = null;                 // page-scope enquiry the composer reads
window.formatErrorMessage = function (err, fallback) {
  return (err && (err.message || String(err))) || fallback;
};
window.load = function () {};

var __uuid = 0;
window.crypto = window.crypto || {};
if (!window.crypto.randomUUID) {
  window.crypto.randomUUID = function () { __uuid += 1; return 'uuid-' + __uuid; };
}

window.API = {
  post: function (url, body) {
    window.__calls.push({ method: 'POST', url: url, body: body });
    return Promise.resolve(window.__replyResponse);
  },
  get: function (url) {
    window.__calls.push({ method: 'GET', url: url });
    return Promise.resolve({ data: window.__replyHistory });
  },
  update: function () { return Promise.resolve({ data: {} }); },
  patch: function () { return Promise.resolve({ data: {} }); }
};

window.JONE = {
  esc: function (v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  },
  formatNaira: function (v) { return 'NGN ' + Number(v || 0).toLocaleString('en-NG'); },
  formatDate: function (v) { return String(v || ''); },
  formatDateTime: function (v) { return String(v || ''); },
  guardSubmit: function () { return true; },
  releaseGuard: function () {},
  ui: {
    toast: function (m, k) { (window.__toasts = window.__toasts || []).push({ m: m, k: k }); },
    confirm: function () { return Promise.resolve(true); }
  },
  icons: { inject: function () {} }
};

var NL = String.fromCharCode(10);
window.__ready = false;

fetch('../dashboard/enquiries.html').then(function (r) { return r.text(); }).then(function (html) {
  /* ---- markup: from the reply panel card to the end of its history block ---- */
  var panelStart = html.indexOf('data-enq-reply-panel');
  if (panelStart === -1) {
    window.__harnessError = 'reply panel markup not found';
    window.__ready = true;
    return;
  }
  var cardStart = html.lastIndexOf('<div class="card card-pad"', panelStart);
  var slice = html.slice(cardStart);
  var historyClose = slice.indexOf('</details>');
  document.getElementById('host').innerHTML =
    slice.slice(0, historyClose + '</details>'.length) + '</div>';

  /* ---- the inline script block that wires the composer ----
     Sliced by LINE: the page has one inline <script> holding the whole
     dashboard, so a character slice would start mid-function. */
  var lines = html.split(NL);
  var startLine = -1;
  var endLine = -1;
  for (var i = 0; i < lines.length; i += 1) {
    if (startLine === -1 && lines[i].indexOf('Email reply (issue 1)') !== -1) {
      startLine = i;
    }
    if (startLine !== -1 && lines[i].indexOf('var save=document.querySelector("[data-enq-save]")') !== -1) {
      endLine = i;
      break;
    }
  }
  if (startLine === -1 || endLine === -1) {
    window.__harnessError = 'reply composer script block not found';
    window.__ready = true;
    return;
  }
  var code = lines.slice(startLine, endLine).join(NL);

  /* Run the shipped block in the page's lexical scope (it declares `current`
     and `REPLY_RETRY_KEY` as top-level vars, exactly as the real page does) and
     append a hook so the test can open an enquiry the way a row click does. */
  var hook = [
    'window.__harness = {',
    '  openEnquiry: function (e) { current = e; resetReplyPanel(e); },',
    '  current: function () { return current; }',
    '};'
  ].join(NL);
  try {
    new Function(code + NL + hook)();
    window.__composerLoaded = true;
  } catch (e) {
    window.__harnessError = 'composer script threw: ' + e;
  }
  window.__ready = true;
}).catch(function (e) {
  window.__harnessError = String(e);
  window.__ready = true;
});
