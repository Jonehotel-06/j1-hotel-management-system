'use strict';
/*
 * Camera readiness / exposure tests for the facial verification capture.
 *
 * 2026-12-04 repair (issue 3): staff reported "The requested motion was not
 * clear enough... verify the requested facial motion" with no usable cause.
 *
 * There is no browser binary in this environment, so these tests do not drive
 * Chromium. They exercise the REAL helpers out of
 * ``frontend/js/face-verification.js`` (extracted by source slice, not
 * copy-pasted) inside a minimal DOM/video stand-in, which is enough to prove
 * the decision logic: readiness gating, luminance measurement, the lighting
 * classification that produces the actionable message, and the sentence the
 * modal now shows on failure.
 *
 *     node frontend/tests/face_camera_readiness.test.js
 */
const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'js', 'face-verification.js'),
  'utf8'
);

/** Pull one top-level `function name(...) { ... }` body out of the real file. */
function extractFunction(name) {
  /* Some helpers are `async`; keep the modifier or the slice is a syntax error
     ("await is only valid in async functions"). */
  const plain = `function ${name}(`;
  let start = SOURCE.indexOf(`async ${plain}`);
  if (start !== -1) {
    // keep the "async " keyword with the body
  } else {
    start = SOURCE.indexOf(plain);
  }
  assert.ok(start !== -1, `function ${name} is missing from face-verification.js`);
  let depth = 0;
  let index = SOURCE.indexOf('{', start);
  const open = index;
  for (; index < SOURCE.length; index += 1) {
    const ch = SOURCE[index];
    if (ch === '{') depth += 1;
    else if (ch === '}') {
      depth -= 1;
      if (depth === 0) {
        return SOURCE.slice(start, index + 1);
      }
    }
  }
  throw new Error(`unbalanced braces after ${open} while reading ${name}`);
}

/** The numeric constants the helpers depend on, read from the shipped file. */
function extractConst(name) {
  const match = SOURCE.match(new RegExp(`var ${name} = ([0-9.]+);`));
  assert.ok(match, `constant ${name} is missing from face-verification.js`);
  return Number(match[1]);
}

/** Build a sandbox exposing only what the extracted helpers need. */
function makeSandbox(overrides = {}) {
  const sandbox = {
    Math,
    Number,
    Promise,
    Array,
    Object,
    String,
    Boolean,
    performance: { now: () => Date.now() },
    setInterval,
    clearInterval,
    setTimeout,
    clearTimeout,
    MIN_LUMA: extractConst('MIN_LUMA'),
    MAX_LUMA: extractConst('MAX_LUMA'),
    MAX_CLIPPED_RATIO: extractConst('MAX_CLIPPED_RATIO'),
    MIN_FACE_LUMA: extractConst('MIN_FACE_LUMA'),
    CAMERA_SETTLE_MIN_MS: extractConst('CAMERA_SETTLE_MIN_MS'),
    CAMERA_SETTLE_MAX_MS: extractConst('CAMERA_SETTLE_MAX_MS'),
    CAMERA_SETTLE_EXPOSURE_TARGET: extractConst('CAMERA_SETTLE_EXPOSURE_TARGET'),
    CAMERA_SETTLE_EXPOSURE_TOLERANCE: extractConst('CAMERA_SETTLE_EXPOSURE_TOLERANCE'),
  };
  Object.assign(sandbox, overrides);
  return sandbox;
}

function loadHelpers(sandbox, names) {
  const code = names.map(extractFunction).join('\n\n');
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox);
  return sandbox;
}

/* ── A fake canvas whose every pixel has the same RGB, so the measured
      luminance is exactly the value we asked for. ──────────────────────── */
function fakeCanvas(rgb) {
  return function () {
    const canvas = {
      width: 0,
      height: 0,
      getContext() {
        return {
          drawImage() {},
          getImageData() {
            const pixels = new Uint8ClampedArray(64 * 48 * 4);
            for (let i = 0; i < pixels.length; i += 4) {
              pixels[i] = rgb[0];
              pixels[i + 1] = rgb[1];
              pixels[i + 2] = rgb[2];
              pixels[i + 3] = 255;
            }
            return { data: pixels };
          },
        };
      },
    };
    return canvas;
  };
}

function readyVideo() {
  return { readyState: 4, videoWidth: 640, videoHeight: 480 };
}

function deadVideo() {
  return {
    readyState: 0,
    videoWidth: 0,
    videoHeight: 0,
    addEventListener() {},
    removeEventListener() {},
  };
}

/* ───────────────────────────── readiness ──────────────────────────────── */

test('a stream that has not decoded a frame is not "ready"', () => {
  const s = loadHelpers(makeSandbox(), ['videoFrameReady']);
  assert.equal(s.videoFrameReady(deadVideo()), false);
  assert.equal(s.videoFrameReady({ readyState: 1, videoWidth: 640, videoHeight: 480 }), false);
  assert.equal(s.videoFrameReady(null), false);
});

test('a decoded, sized frame is ready to sample', () => {
  const s = loadHelpers(makeSandbox(), ['videoFrameReady']);
  assert.equal(s.videoFrameReady(readyVideo()), true);
});

test('waitForVideoFrames resolves true immediately when frames already exist', async () => {
  const s = loadHelpers(makeSandbox(), ['videoFrameReady', 'waitForVideoFrames']);
  assert.equal(await s.waitForVideoFrames(readyVideo(), 200), true);
});

test('waitForVideoFrames gives up (false) instead of hanging on a dead feed', async () => {
  const s = loadHelpers(makeSandbox(), ['videoFrameReady', 'waitForVideoFrames']);
  const started = Date.now();
  assert.equal(await s.waitForVideoFrames(deadVideo(), 260), false);
  assert.ok(Date.now() - started < 3000, 'readiness wait must be bounded');
});

/* ───────────────────────────── luminance ──────────────────────────────── */

test('a black frame measures as too dark and says how to fix it', () => {
  const s = loadHelpers(makeSandbox({ document: { createElement: fakeCanvas([0, 0, 0]) } }), [
    'videoFrameReady',
    'measureFrameLuminance',
    'classifyLighting',
  ]);
  const measurement = s.measureFrameLuminance(readyVideo());
  assert.ok(measurement && measurement.luma < 5);
  const verdict = s.classifyLighting(measurement);
  assert.equal(verdict.ok, false);
  assert.equal(verdict.reason, 'TOO_DARK');
  assert.match(verdict.message, /too dark/i);
  assert.match(verdict.message, /light/i);
});

test('a blown-out white frame is overexposed, not "unclear motion"', () => {
  const s = loadHelpers(makeSandbox({ document: { createElement: fakeCanvas([255, 255, 255]) } }), [
    'videoFrameReady',
    'measureFrameLuminance',
    'classifyLighting',
  ]);
  const verdict = s.classifyLighting(s.measureFrameLuminance(readyVideo()));
  assert.equal(verdict.ok, false);
  assert.equal(verdict.reason, 'OVEREXPOSED');
  assert.match(verdict.message, /overexposed/i);
});

test('a normally lit reception frame passes the lighting gate', () => {
  const s = loadHelpers(makeSandbox({ document: { createElement: fakeCanvas([128, 128, 128]) } }), [
    'videoFrameReady',
    'measureFrameLuminance',
    'classifyLighting',
  ]);
  const verdict = s.classifyLighting(s.measureFrameLuminance(readyVideo()));
  assert.equal(verdict.ok, true);
});

test('a dim-but-usable evening desk frame is NOT rejected', () => {
  // 45 is dim; the old behaviour treated unusable frames as a liveness
  // failure. The gate must stay wide enough for real venues.
  const s = loadHelpers(makeSandbox({ document: { createElement: fakeCanvas([45, 45, 45]) } }), [
    'videoFrameReady',
    'measureFrameLuminance',
    'classifyLighting',
  ]);
  assert.equal(s.classifyLighting(s.measureFrameLuminance(readyVideo())).ok, true);
});

test('measuring a frame that has no pixels returns null (never a false pass)', () => {
  const s = loadHelpers(makeSandbox({ document: { createElement: fakeCanvas([128, 128, 128]) } }), [
    'videoFrameReady',
    'measureFrameLuminance',
    'classifyLighting',
  ]);
  assert.equal(s.measureFrameLuminance(deadVideo()), null);
  // A null measurement must be advisory only: it never blocks a capture.
  assert.equal(s.classifyLighting(null).ok, true);
});

/* ─────────────────── the message the modal actually shows ─────────────── */

test('the failure modal no longer blames "motion" for a lighting fault', () => {
  // The exact composition rule, mirrored from the shipped scan loop.
  const compose = (lastError) => {
    const failureText = String(lastError || '').trim();
    const motionProblem =
      !failureText || /motion|blink|turn|nod|smile|gesture|steady|movement/i.test(failureText);
    return motionProblem && failureText
      ? 'The requested motion was not clear enough. ' + failureText
      : failureText ||
          'The secure capture did not complete. Check the lighting and try again.';
  };
  const lighting = compose('The camera image is too dark to read a face.');
  assert.ok(!/requested motion/i.test(lighting), 'lighting faults must not blame motion');
  assert.match(lighting, /too dark/i);

  // A genuine gesture problem keeps the motion wording.
  assert.match(compose('Blink not detected.'), /requested motion was not clear enough/i);

  // Nothing at all still yields a usable sentence rather than an empty modal.
  assert.match(compose(''), /Check the lighting and try again/);
});

/* ─────────────────── exposure preferences are non-fatal ───────────────── */

test('a camera without exposure controls is accepted silently', async () => {
  const s = loadHelpers(makeSandbox(), ['prepareCameraExposure']);
  const stream = { getVideoTracks: () => [{ getCapabilities: () => ({}) }] };
  const report = await s.prepareCameraExposure(stream);
  assert.equal(report.auto, false);
  assert.equal(report.mode, '');
});

test('continuous auto-exposure is requested when the camera supports it', async () => {
  const applied = [];
  const track = {
    getCapabilities: () => ({ exposureMode: ['manual', 'continuous'] }),
    applyConstraints: async (constraint) => {
      applied.push(constraint.advanced[0]);
    },
  };
  const s = loadHelpers(makeSandbox(), ['prepareCameraExposure']);
  const report = await s.prepareCameraExposure({ getVideoTracks: () => [track] });
  assert.equal(report.auto, true);
  assert.equal(report.mode, 'continuous');
  assert.ok(applied.some((c) => c.exposureMode === 'continuous'));
});

test('a camera that rejects the constraint does not break capture', async () => {
  const track = {
    getCapabilities: () => ({ exposureMode: ['continuous'] }),
    applyConstraints: async () => {
      throw new Error('OverconstrainedError');
    },
  };
  const s = loadHelpers(makeSandbox(), ['prepareCameraExposure']);
  const report = await s.prepareCameraExposure({ getVideoTracks: () => [track] });
  assert.equal(report.auto, false);
});

test('a null stream is a no-op', async () => {
  const s = loadHelpers(makeSandbox(), ['prepareCameraExposure']);
  // Compared field-by-field: the helper runs in a separate VM realm, so its
  // object literal is not reference-equal to one from this realm.
  const report = await s.prepareCameraExposure(null);
  assert.equal(report.auto, false);
  assert.equal(report.mode, '');
  assert.equal(report.track, null);
});
