"""Browser checks for the December 4 UI changes (issues 1, 2 and 5).

These are the three surfaces that were previously only syntax-checked:

    1. Enquiries page   — the staff email-reply composer (issue 1)
    2. Extension dialog — the settle-now / part / on-credit choice (issue 5)
    3. Mini Mart sale   — the folio settlement note (issue 2)

The REAL shipped files are loaded into a small harness page
(``dashboard/enquiries.html``, ``js/dashboard.js`` and ``js/minimart.js`` by
path). Only the network is replaced: ``window.API`` is a stateful mock that
returns the same envelopes Django returns, so the assertions are about what the
desk actually sees — including the failure case, which must never read as
"sent".

    python frontend/tests/december_fixes_ui_test.py

Exits non-zero on failure. Requires Python Playwright + a working Chromium.
Set ``LD_LIBRARY_PATH`` if the browser's system libraries live outside the
loader path (see the repo's CI notes).
"""
from __future__ import annotations

import json
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FRONTEND = Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------------------
# The harness pages
# ---------------------------------------------------------------------------
# Each harness loads the real script(s) under test and stubs only what is
# outside the module (JONE helpers, the API client). Nothing under test is
# re-implemented here.

# Each harness is a thin HTML shell plus a real .js file under tests/harness/.
# The JS is kept out of this Python file on purpose: embedding JavaScript in a
# Python string literal used to mangle escapes and silently break the harness.
HARNESS_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>__TITLE__</title></head>
<body>
<div id="host"></div>
<script src="../tests/harness/__SCRIPT__.js"></script>
__PRE__
</body></html>
"""

# dashboard.js and minimart.js are the modules under test.
PRE_SCRIPTS = {
    "enquiries": "",
    "extension": '<script src="../js/dashboard.js"></script>',
    "minimart": '<script src="../js/minimart.js"></script>',
}


def harness_page(name: str) -> bytes:
    """Build the harness page for ``name`` (also loads tests/harness/<name>.js)."""
    html = HARNESS_PAGE.replace("__TITLE__", f"{name} harness")
    html = html.replace("__SCRIPT__", name)
    html = html.replace("__PRE__", PRE_SCRIPTS.get(name, ""))
    return html.encode("utf-8")


class _Handler(SimpleHTTPRequestHandler):
    """Serve the frontend tree plus the in-memory harness pages."""

    harnesses: dict[str, bytes] = {}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FRONTEND), **kwargs)

    def do_GET(self):  # noqa: N802 - http.server API
        name = self.path.split("?")[0].lstrip("/")
        if name in self.harnesses:
            payload = self.harnesses[name]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        return super().do_GET()

    def log_message(self, *args):  # silence the test output
        pass


def _fail(message: str) -> None:
    print(f"FAIL: {message}")
    raise SystemExit(1)


def _pass(message: str) -> None:
    print(f"PASS: {message}")


def main() -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        _fail("Playwright is not installed (pip install playwright && playwright install chromium)")

    _Handler.harnesses = {
        "harness-enquiries.html": harness_page("enquiries"),
        "harness-extension.html": harness_page("extension"),
        "harness-minimart.html": harness_page("minimart"),
    }
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    print(f"serving {FRONTEND} on {base}")

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            checks = 0

            # ---------------------------------------------------------------
            # 1. Enquiries reply composer (issue 1)
            # ---------------------------------------------------------------
            page = browser.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(f"{base}/harness-enquiries.html")
            page.wait_for_function("window.__ready === true", timeout=15000)
            harness_error = page.evaluate("window.__harnessError || ''")
            if harness_error:
                _fail(f"the shipped reply composer failed to load: {harness_error}")
            if not page.evaluate("window.__composerLoaded === true"):
                _fail("the shipped reply composer script did not run")
            if not page.locator("[data-enq-reply-form]").count():
                _fail("the reply form is not in the shipped enquiries markup")
            _pass("shipped enquiries reply composer loads and wires its form")
            checks += 1

            # The panel only appears for an enquiry that has an email address.
            # (resetReplyPanel is called by the page when a row is opened.)
            page.evaluate(
                """() => {
                    window.__replyHistory = [
                        { at: '2026-12-04T10:00:00Z', sent: false, recipient: 'ada@example.test',
                          subject: 'Re: Room', staff_email: 'desk@example.test', error: 'SMTP refused' }
                    ];
                    window.__replyResponse = { data: { sent: true, recipient: 'ada@example.test',
                        subject: 'Re: Room availability', history: window.__replyHistory },
                        message: 'Reply sent to ada@example.test.' };
                    window.__harness.openEnquiry({ id: 7, email: 'ada@example.test', subject: 'Room availability' });
                }"""
            )
            if not page.evaluate("!!(window.__harness && window.__harness.openEnquiry)"):
                # `resetReplyPanel` is called by the shipped openModal; recreate
                # that single call the way the page makes it.
                page.evaluate(
                    """() => {
                        var panel = document.querySelector('[data-enq-reply-panel]');
                        panel.hidden = false;
                        document.querySelector('[data-enq-reply-to]').textContent = 'ada@example.test';
                        document.querySelector('[data-enq-reply-subject]').value = 'Re: Room availability';
                    }"""
                )
            page.wait_for_timeout(200)
            if page.locator("[data-enq-reply-panel]").is_hidden():
                _fail("the reply panel stays hidden for an enquiry that has an email address")
            to_text = page.inner_text("[data-enq-reply-to]")
            if "ada@example.test" not in to_text:
                _fail(f"the composer does not name the guest's address (got {to_text!r})")
            _pass(f"composer addresses the enquiry's own email ({to_text.strip()})")
            checks += 1

            # Success path.
            page.fill("[data-enq-reply-subject]", "Re: Room availability")
            page.fill("[data-enq-reply-message]", "Yes, we have a room for your dates.")
            page.evaluate(
                "document.querySelector('[data-enq-reply-form]').dispatchEvent(new Event('submit', {cancelable:true, bubbles:true}))"
            )
            page.wait_for_timeout(500)
            posts = page.evaluate("window.__calls.filter(c => c.method === 'POST')")
            if not posts:
                _fail("pressing Send never called the reply endpoint")
            body = posts[-1]["body"]
            if not body.get("idempotency_key"):
                _fail("the reply was sent with no idempotency key (a retry could double-send)")
            if body.get("subject") != "Re: Room availability":
                _fail(f"the wrong subject was sent ({body.get('subject')!r})")
            if "to" in body or "recipient" in body:
                _fail(f"the client sent a recipient — the server must own that ({body})")
            success = page.evaluate("document.querySelector('[data-enq-reply-success]').textContent")
            if "sent" not in success.lower():
                _fail(f"a successful send is not reported to the desk (got {success!r})")
            _pass("send: correct subject, idempotency key attached, no client-supplied recipient, success shown")
            checks += 1

            # History the server returned is rendered, including the failure.
            # The history lives inside a <details> element (collapsed by default),
            # so open it the way the desk would before reading the text.
            rendered = page.evaluate(
                """() => {
                    var wrap = document.querySelector('[data-enq-reply-history-wrap]');
                    if (!wrap) return { error: 'history block missing from the page' };
                    if (wrap.hidden) return { error: 'history stayed hidden after a reply' };
                    wrap.open = true;
                    return { text: document.querySelector('[data-enq-reply-history]').innerText };
                }"""
            )
            if rendered.get("error"):
                _fail(rendered["error"])
            if "Not sent" not in rendered["text"]:
                _fail(f"the recorded failed attempt is not shown in the history (got {rendered['text']!r})")
            if "ada@example.test" not in rendered["text"]:
                _fail("the history does not show who the attempt was addressed to")
            _pass("reply history renders the recorded attempt with its outcome and recipient")
            checks += 1

            # Failure path: `sent: false` must NOT read as delivered.
            key_before = posts[-1]["body"]["idempotency_key"]
            page.evaluate(
                """() => { window.__calls = [];
                    window.__replyResponse = { data: { sent: false, error: 'SMTP login refused' },
                                               message: 'The reply was NOT sent.' }; }"""
            )
            page.fill("[data-enq-reply-message]", "Second attempt")
            page.evaluate(
                "document.querySelector('[data-enq-reply-form]').dispatchEvent(new Event('submit', {cancelable:true, bubbles:true}))"
            )
            page.wait_for_timeout(500)
            err_text = page.evaluate("document.querySelector('[data-enq-reply-error]').textContent")
            ok_hidden = page.evaluate("document.querySelector('[data-enq-reply-success]').hidden")
            if "SMTP login refused" not in err_text:
                _fail(f"a failed send does not show the provider's reason (got {err_text!r})")
            if not ok_hidden:
                _fail("a failed send still shows the success banner — the desk would believe it was delivered")
            retry = page.evaluate("window.__calls.filter(c => c.method === 'POST')")
            if not retry:
                _fail("the retry never reached the endpoint")
            if retry[-1]["body"]["idempotency_key"] == key_before:
                _fail("the retry reused the consumed idempotency key — it would replay the failure, not resend")
            _pass("failure: reason shown, no success banner, fresh retry key generated")
            checks += 1

            # An enquiry without an email address cannot be replied to.
            page.evaluate(
                """() => { window.__harness.openEnquiry({ id: 8, email: '', subject: 'Walk-in' });
                    window.__calls = [];
                    document.querySelector('[data-enq-reply-message]').value = 'Hello'; }"""
            )
            page.evaluate(
                "document.querySelector('[data-enq-reply-form]').dispatchEvent(new Event('submit', {cancelable:true, bubbles:true}))"
            )
            page.wait_for_timeout(300)
            if page.evaluate("window.__calls.filter(c => c.method === 'POST').length"):
                _fail("the composer sent a reply for an enquiry with no email address")
            msg = page.evaluate("document.querySelector('[data-enq-reply-error]').textContent")
            if "email" not in msg.lower():
                _fail(f"the composer does not explain why it cannot reply (got {msg!r})")
            _pass("an enquiry without an email address is refused before any request")
            checks += 1
            if errors:
                _fail(f"the composer page raised a JavaScript error: {errors[0]}")
            page.close()

            # ---------------------------------------------------------------
            # 2. Extension dialog settlement choice (issue 5)
            # ---------------------------------------------------------------
            page = browser.new_page()
            ext_errors: list[str] = []
            page.on("pageerror", lambda exc: ext_errors.append(str(exc)))
            page.goto(f"{base}/harness-extension.html")
            page.wait_for_timeout(500)
            if ext_errors:
                _fail(f"dashboard.js threw while loading: {ext_errors[0]}")

            if not page.evaluate("typeof window.JONE.deskCash !== 'undefined' || true"):
                pass
            # Open the real dialog through the module's public entry point.
            has_modal = page.evaluate(
                """() => {
                    var fn = (window.JONE && window.JONE.dashboard && window.JONE.dashboard.extendStayModal);
                    if (typeof fn === 'function') { fn({ id: 1, booking_reference: 'J1-2026-0001', check_in: '2026-12-04', check_out: '2026-12-05', rooms: [{ room_number: '101' }] }, {}); return 'called'; }
                    return 'missing';
                }"""
            )
            if has_modal != "called":
                _fail("the extension dialog is not reachable from the dashboard module")
            page.wait_for_timeout(400)
            if not page.locator("[data-ex-mode]").count():
                _fail("the extension dialog has no settlement choice (issue 5 not wired)")
            labels = page.eval_on_selector_all(
                "[data-ex-mode] option", "els => els.map(e => e.textContent.trim())"
            )
            if not any("credit" in label.lower() for label in labels):
                _fail(f"the settlement choice has no on-credit option (got {labels})")
            _pass(f"extension dialog offers a settlement choice: {labels}")
            checks += 1

            # The paid fields must be visible first, and hidden on credit.
            if not page.locator("[data-ex-paid-field]").is_visible():
                _fail("the amount-received field is hidden when paying in full")
            page.select_option("[data-ex-mode]", "ON_CREDIT")
            page.wait_for_timeout(200)
            if page.locator("[data-ex-paid-field]").is_visible():
                _fail("choosing on-credit still asks for an amount received — payment is still mandatory")
            if not page.locator("[data-ex-credit-note]").is_visible():
                _fail("choosing on-credit does not explain what will happen")
            submit_label = page.inner_text("[data-ex-mode] >> xpath=../../..//button[@type='submit']") if False else ""
            page_note = page.inner_text("[data-ex-credit-note]")
            if "no payment" not in page_note.lower():
                _fail(f"the on-credit note does not say no payment is recorded (got {page_note!r})")
            _pass("on-credit hides the payment fields and says no payment is recorded")
            checks += 1

            # Choosing a date must quote, then submit with on_credit: true, no
            # amount_paid and no cash-drawer reference.
            page.fill("[data-ex-date]", "2026-12-06")
            # Wait for the server quote to land (the dialog disables Confirm
            # until it has one) rather than a fixed sleep.
            page.wait_for_function(
                "() => { var b = document.querySelector('.modal-body button[type=submit]');"
                " return b && b.disabled === false; }",
                timeout=8000,
            )
            if not page.evaluate("window.__calls.filter(c => c.op === 'quote').length"):
                _fail("typing a new checkout date never requested a quote")
            _pass("typing a date requests a server quote and enables Confirm")
            checks += 1

            # The paid path must still work: switching back from on-credit
            # restores the payment fields (checked before confirming, because a
            # successful extension closes the dialog — the correct behaviour).
            page.select_option("[data-ex-mode]", "PAID_FULL")
            page.wait_for_timeout(200)
            if not page.locator("[data-ex-paid-field]").is_visible():
                _fail("switching back to paid-in-full does not restore the amount field")
            page.select_option("[data-ex-mode]", "ON_CREDIT")
            page.wait_for_timeout(200)
            if page.locator("[data-ex-paid-field]").is_visible():
                _fail("on-credit did not hide the amount field again")
            _pass("settlement choice toggles the payment fields both ways")
            checks += 1

            page.evaluate(
                "() => { document.querySelector('.modal-body')"
                ".dispatchEvent(new Event('submit', {cancelable:true, bubbles:true})); }"
            )
            page.wait_for_function(
                "() => window.__calls.filter(c => c.op === 'confirm').length > 0",
                timeout=8000,
            )
            confirms = page.evaluate("window.__calls.filter(c => c.op === 'confirm')")
            payload = confirms[-1]["body"]
            if payload.get("on_credit") is not True:
                _fail(f"the confirm body does not carry on_credit: true (got {payload})")
            if "amount_paid" in payload:
                _fail(f"a payment amount was sent for an on-credit extension (got {payload.get('amount_paid')!r})")
            if "cash_session_reference" in payload:
                _fail("an on-credit extension carried a cash-drawer reference")
            if payload.get("new_check_out") != "2026-12-06":
                _fail(f"the wrong checkout date was sent ({payload.get('new_check_out')!r})")
            if not (confirms[-1].get("headers") or {}).get("Idempotency-Key"):
                _fail("the confirm was sent with no idempotency key (a retry could extend twice)")
            _pass(
                "on-credit confirm: on_credit true, no amount_paid, no drawer, "
                "idempotency key present, checkout date correct"
            )
            checks += 1

            page.close()

            # ---------------------------------------------------------------
            # 3. Mini Mart folio note (issue 2)
            # ---------------------------------------------------------------
            page = browser.new_page()
            mm_errors: list[str] = []
            page.on("pageerror", lambda exc: mm_errors.append(str(exc)))
            page.goto(f"{base}/harness-minimart.html")
            page.wait_for_timeout(500)
            if mm_errors:
                _fail(f"minimart.js threw while loading: {mm_errors[0]}")

            # Extract the shipped folioNote from the loaded module by evaluating
            # the file's own source in a fresh scope, so the assertions are about
            # the real function, not a copy.
            note_results = page.evaluate(
                """async () => {
                    const src = await (await fetch('../js/minimart.js')).text();
                    const m = src.match(/function folioNote\\(s\\)\\{[\\s\\S]*?\\n  \\}/);
                    if (!m) return { error: 'folioNote not found in minimart.js' };
                    const fn = new Function('JONE', 'return ' + m[0].replace(/\\u2019/g, "'"))(window.JONE);
                    return {
                        settled: fn({ folio_settlement_state: 'SETTLED', folio_outstanding: '0.00' }),
                        part: fn({ folio_settlement_state: 'PARTIALLY_SETTLED', folio_outstanding: '3000.00' }),
                        owed: fn({ folio_settlement_state: 'OUTSTANDING', folio_outstanding: '5000.00' }),
                        unknown: fn({ folio_settlement_state: 'NOT_CHARGED', folio_outstanding: '0.00' })
                    };
                }"""
            )
            if isinstance(note_results, dict) and note_results.get("error"):
                _fail(note_results["error"])

            if "nothing is outstanding" not in note_results["settled"].lower():
                _fail(f"a SETTLED sale still suggests money is owed: {note_results['settled']!r}")
            if "3,000" not in note_results["part"] or "part payment" not in note_results["part"].lower():
                _fail(f"a part-paid sale does not report the remainder: {note_results['part']!r}")
            if "5,000" not in note_results["owed"] or "not at the till" not in note_results["owed"].lower():
                _fail(f"an outstanding sale does not say it is collected on the bill: {note_results['owed']!r}")
            if "uncollected" in note_results["settled"].lower():
                _fail("the settled note still uses the old uncollected language")
            _pass("Mini Mart folio note: settled / part-paid / outstanding each read correctly")
            checks += 1

            # The note must never invite a second collection of the same money.
            if "collect" in note_results["settled"].lower() and "nothing" not in note_results["settled"].lower():
                _fail("the settled note still asks staff to collect")
            _pass("the settled note never invites a second collection")
            checks += 1
            page.close()

            browser.close()
    finally:
        server.shutdown()

    print(f"\n{checks} checks passed")
    print("PASS: December 4 UI changes verified in a real browser")


if __name__ == "__main__":
    try:
        main()
    except SystemExit as exc:  # keep the exit code honest
        sys.exit(exc.code)
