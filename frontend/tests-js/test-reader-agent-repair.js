/* tests-js/test-reader-agent-repair.js
   Regression tests for the granular reader status and verified Start button.
   Run: node --test frontend/tests-js/test-reader-agent-repair.js
*/
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { makeContext, loadScript, makeElement, disposeAll } = require("./harness");

const flush = () => new Promise((resolve) => setImmediate(resolve));

function boot(scenario) {
  const context = makeContext({ hostname: "jonehotels.com", pathname: "/dashboard/workforce.html" });
  let intervalFn = null;
  const timeouts = [];
  context.setInterval = (fn) => { intervalFn = fn; return 99; };
  context.clearInterval = () => { intervalFn = null; };
  context.setTimeout = (fn) => { timeouts.push(fn); return timeouts.length; };
  context.clearTimeout = () => {};
  context.JONE = { ui: { toast() {} } };
  if (typeof context.addEventListener !== "function") context.addEventListener = () => {};
  const calls = [];
  context.API = {
    getWorkstationReference: () => "WS-FD-1",
    get: async (route) => {
      calls.push({ method: "GET", route });
      return scenario.get ? scenario.get(route, calls) : { data: [] };
    },
    post: async (route, body) => {
      calls.push({ method: "POST", route, body });
      return scenario.post ? scenario.post(route, body, calls) : { data: {} };
    },
  };
  loadScript(context, "js/reader-agent.js");
  const host = makeElement("div");
  host.replaceChildren = function replaceChildren() { this.children.length = 0; };
  const successes = [];
  const panel = context.JONE.readerAgent.mount(host, {
    actions: ["CLOCK_IN"],
    onSuccess: (result) => successes.push(result),
  });
  return {
    context, host, panel, calls, successes, timeouts,
    tick: async () => { if (intervalFn) { await intervalFn(); await flush(); } },
    runTimeouts: async (max = 20) => {
      let n = 0;
      while (timeouts.length && n < max) {
        const fn = timeouts.shift();
        fn();
        await flush();
        n += 1;
      }
      return n;
    },
    text: () => host.children.map((child) => child.textContent).join(" "),
    badgeText: () => (host.children[0] && host.children[0].children[0] && host.children[0].children[0].textContent) || "",
    chipsText: () => (host.children[2] && host.children[2].children || []).map((child) => child.textContent).join(" "),
    state: () => host.getAttribute("data-state"),
    handoffs: () => context.document._created.filter((node) => /^jone-reader:/.test(node.href || node.src || "")),
    actionButton: (action) => host.children
      .flatMap((child) => child.children || [])
      .find((child) => child.getAttribute && child.getAttribute("data-reader-action") === action),
    startButton: () => host.children.find((child) => child.tagName === "BUTTON" && /Start reader agent/.test(child.textContent || "")),
  };
}

test.after(disposeAll);

const AGENT_RUNNING_NOT_READY = {
  data: [{
    reference: "RAG-1", online: true, agent_running: true, reader_ready: false,
    reader_open: false, reader_initialized: true, usb_present: true, sdk_available: true,
    driver_mode: "LEGACY_SDK", device_status: "ready", detail: "Reader enumerated but not open.",
  }],
};

test("a running agent with reader_ready=false is never shown as READY", async () => {
  const app = boot({ get: () => AGENT_RUNNING_NOT_READY });
  await flush();
  assert.equal(app.state(), "reader_not_ready");
  assert.match(app.badgeText(), /Reader not ready/);
  assert.match(app.chipsText(), /Ready: no/);
  assert.doesNotMatch(app.badgeText(), /^Reader ready$/);
});

test("USB present with missing SDK is SDK_UNAVAILABLE, not a driver-mode guess", async () => {
  const app = boot({
    get: () => ({ data: [{
      reference: "RAG-1", online: true, agent_running: true, reader_ready: false,
      usb_present: true, sdk_available: false, driver_mode: "UNKNOWN",
      device_status: "sdk_unavailable", detail: "dpfpdd.dll/dpfj.dll not found",
    }] }),
  });
  await flush();
  assert.equal(app.state(), "sdk_unavailable");
  assert.match(app.badgeText(), /Reader software missing/);
  assert.match(app.chipsText(), /SDK: missing/);
  assert.match(app.text(), /not found/);
});

test("signed capture progress is rendered instead of a tick-based 'Reading fingerprint'", async () => {
  let polls = 0;
  const app = boot({
    get: (route) => {
      if (route.includes("/sessions/")) {
        polls += 1;
        return { data: { status: "PENDING", result: { progress: {
          state: "finger_detected", detail: "Finger detected. Hold it still.", step: 1, total_steps: 1,
        } } } };
      }
      return { data: [{ reference: "RAG-1", online: true, reader_ready: true, device_status: "ready", driver_mode: "LEGACY_SDK" }] };
    },
    post: () => ({ data: {
      session_token: "T1", agent_reference: "RAG-1", agent_online: true,
      launch_uri: "jone-reader:capture?session=T1&api=https://api.test&action=CLOCK_IN",
    } }),
  });
  await flush();
  await app.actionButton("CLOCK_IN").click();
  await flush();
  await app.tick();
  assert.equal(app.state(), "finger_detected");
  assert.match(app.text(), /Finger detected/);
  assert.equal(app.successes.length, 0);
});

test("a PENDING 'matched' progress is not a completed verification", async () => {
  const app = boot({
    get: (route) => {
      if (route.includes("/sessions/")) {
        return { data: { status: "PENDING", result: { progress: { state: "matched", detail: "Waiting for server." } } } };
      }
      return { data: [{ reference: "RAG-1", online: true, reader_ready: true, device_status: "ready", driver_mode: "LEGACY_SDK" }] };
    },
    post: () => ({ data: {
      session_token: "T2", agent_reference: "RAG-1", agent_online: true,
      launch_uri: "jone-reader:capture?session=T2&api=https://api.test&action=CLOCK_IN",
    } }),
  });
  await flush();
  await app.actionButton("CLOCK_IN").click();
  await flush();
  await app.tick();
  assert.equal(app.state(), "matched");
  assert.equal(app.successes.length, 0, "only DONE may call onSuccess");
});

test("Start reader agent verifies the reader, not just the process", async () => {
  const app = boot({
    get: () => ({ data: [{
      reference: "RAG-1", online: true, agent_running: true, reader_ready: true,
      reader_open: true, reader_initialized: true, usb_present: true, sdk_available: true,
      driver_mode: "LEGACY_SDK", device_status: "ready", device_serial: "SER-9",
    }] }),
  });
  app.context.window.APP_CONFIG = { API_BASE_URL: "https://api.jonehotels.com" };
  await flush();
  // Force the stopped state so the Start button is visible.
  app.context.API.get = async () => ({ data: [{ reference: "RAG-1", online: false, device_status: "ready" }] });
  await app.panel.refresh();
  await flush();
  const start = app.startButton();
  assert.ok(start, "Start button must be offered when the agent is stopped");
  await start.click();
  await flush();
  assert.ok(app.handoffs().some((node) => /^jone-reader:start\?api=/.test(node.href)));
  // Now the agent reports a proven ready reader.
  app.context.API.get = async () => ({ data: [{
    reference: "RAG-1", online: true, agent_running: true, reader_ready: true,
    reader_open: true, reader_initialized: true, usb_present: true, sdk_available: true,
    driver_mode: "LEGACY_SDK", device_status: "ready", device_serial: "SER-9",
  }] });
  await app.runTimeouts(3);
  assert.equal(app.state(), "ready");
  assert.match(app.text(), /SER-9/);
});

test("Start reader agent ends in the exact SDK problem when the reader is not ready", async () => {
  const app = boot({
    get: () => ({ data: [{ reference: "RAG-1", online: false, device_status: "sdk_unavailable" }] }),
  });
  await flush();
  const start = app.startButton();
  assert.ok(start);
  await start.click();
  await flush();
  app.context.API.get = async () => ({ data: [{
    reference: "RAG-1", online: true, agent_running: true, reader_ready: false,
    usb_present: true, sdk_available: false, driver_mode: "UNKNOWN",
    device_status: "sdk_unavailable", detail: "dpfpdd.dll/dpfj.dll not found",
  }] });
  await app.runTimeouts(20);
  assert.equal(app.state(), "sdk_unavailable");
  assert.match(app.badgeText(), /Agent running — reader not ready/);
  assert.match(app.text(), /not found/);
});

test("mobile browsers show honest desktop-USB guidance, disable USB actions, and never launch jone-reader:", async () => {
  const context = makeContext({ hostname: "jonehotels.com", pathname: "/dashboard/workforce.html" });
  context.navigator = {
    onLine: true,
    userAgent: "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36",
    platform: "Linux armv81",
  };
  context.JONE = { ui: { toast() {} } };
  if (typeof context.addEventListener !== "function") context.addEventListener = () => {};
  const calls = [];
  context.API = {
    getWorkstationReference: () => "WS-FD-1",
    get: async (route) => { calls.push({ method: "GET", route }); return { data: [] }; },
    post: async (route, body) => { calls.push({ method: "POST", route, body }); return { data: {} }; },
  };
  loadScript(context, "js/reader-agent.js");
  const host = makeElement("div");
  host.replaceChildren = function replaceChildren() { this.children.length = 0; };
  const panel = context.JONE.readerAgent.mount(host, { actions: ["CLOCK_IN", "CLOCK_OUT"] });
  await flush();

  assert.equal(host.getAttribute("data-client-platform"), "mobile");
  assert.equal(host.getAttribute("data-state"), "mobile_unsupported");
  const badgeText = (host.children[0] && host.children[0].children[0] && host.children[0].children[0].textContent) || "";
  const text = [badgeText].concat(host.children.map((c) => c.textContent)).join(" ");
  assert.match(text, /Desktop USB workstation required/);
  assert.doesNotMatch(text, /Reader agent not running/i);

  const actionBtns = host.children
    .flatMap((c) => c.children || [])
    .filter((c) => c.getAttribute && c.getAttribute("data-reader-action"));
  assert.equal(actionBtns.length, 2);
  for (const btn of actionBtns) {
    assert.equal(btn.disabled, true, "USB reader action buttons must be disabled on mobile");
  }

  const res = await panel.startAction("CLOCK_IN");
  assert.equal(res, null);
  assert.equal(calls.filter((c) => c.method === "POST").length, 0, "mobile must not create reader sessions");
  const handoffs = context.document._created.filter((n) => /^jone-reader:/.test(n.href || n.src || ""));
  assert.equal(handoffs.length, 0, "mobile must never launch Windows jone-reader: URI");
});

test("cold-start polling never displays 'Waiting for fingerprint' while agent is still stopped", async () => {
  const app = boot({
    get: (route) => {
      if (route.includes("/sessions/")) {
        return { data: { status: "PENDING" } };
      }
      return {
        data: [{
          reference: "RAG-1",
          online: false,
          agent_running: false,
          reader_ready: false,
          sdk_available: false,
          device_status: "sdk_unavailable",
        }],
      };
    },
    post: () => ({
      data: {
        session_token: "T-STOPPED",
        agent_reference: "RAG-1",
        agent_online: false,
        launch_uri: "jone-reader:capture?session=T-STOPPED&api=https://api.test&action=CLOCK_IN",
      },
    }),
  });
  await flush();
  await app.actionButton("CLOCK_IN").click();
  await flush();
  await app.tick();
  assert.equal(app.state(), "initializing");
  assert.match(app.badgeText(), /Starting reader agent/);
  assert.doesNotMatch(app.badgeText(), /Waiting for fingerprint/i);
});

test("online agent with reader_ready=false disables scan buttons until hardware is ready", async () => {
  const app = boot({ get: () => AGENT_RUNNING_NOT_READY });
  await flush();
  const btn = app.actionButton("CLOCK_IN");
  assert.equal(btn.disabled, true, "scan button must be disabled when online agent reports reader_ready=false");
});
