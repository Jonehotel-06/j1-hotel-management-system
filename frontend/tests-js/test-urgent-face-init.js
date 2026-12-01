"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
function setup(tf, load) {
  const net = {loadFromUri: load};
  const faceapi = {tf, nets: {tinyFaceDetector: net, faceLandmark68Net: net, faceRecognitionNet: net}};
  const window = {faceapi, JONE: {}, location: {pathname:"/dashboard/"}, addEventListener() {}};
  const document = {querySelectorAll: () => [], querySelector: () => null};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../js/face-verification.js"), "utf8"), {window, document, navigator: {}, setTimeout, clearTimeout});
  return window.JONE.faceVerification;
}
test("bundled TF is ready before loading; concurrent callers reuse models", async () => {
  const events = [];
  const api = setup({async setBackend(b) {events.push(b); return b === 'cpu';}, async ready() {events.push('ready');}}, async () => {events.push('model');});
  await Promise.all([api.ensureModelsLoaded(), api.ensureModelsLoaded()]);
  await api.ensureModelsLoaded();
  assert.deepEqual(events, ['webgl','cpu','ready','model','model','model']);
});
test("failed initialization can be retried", async () => {
  let allow = false, models = 0;
  const api = setup({async setBackend() {return allow;}, async ready() {}}, async () => {models++;});
  await assert.rejects(api.ensureModelsLoaded(), /could not initialize/);
  assert.equal(models, 0);
  allow = true;
  await api.ensureModelsLoaded();
  assert.equal(models, 3);
});
test("model failure waits for other loads before retrying", async () => {
  let calls=0, release;
  const slow=new Promise(resolve => {release=resolve;});
  const api=setup({async setBackend() {return true;},async ready() {}}, () => {
    calls++;
    if(calls===1)return Promise.reject(new Error('weights unavailable'));
    if(calls===2)return slow;
    return Promise.resolve();
  });
  let settled=false;
  const first=api.ensureModelsLoaded().catch(e=>{settled=true; throw e;});
  await new Promise(resolve => setTimeout(resolve,0));
  assert.equal(settled,false);
  release();
  await assert.rejects(first,/weights unavailable/);
  await api.ensureModelsLoaded();
  assert.equal(calls,6);
});
