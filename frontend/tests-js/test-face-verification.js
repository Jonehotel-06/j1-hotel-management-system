"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const FRONTEND = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(FRONTEND, "..");

function loadFaceVerificationModule() {
  const source = fs.readFileSync(path.join(FRONTEND, "js", "face-verification.js"), "utf8");
  const sandbox = {
    window: {
      location: { pathname: "/dashboard/workforce.html" },
      addEventListener: () => {},
      JONE: {},
    },
    document: {
      querySelectorAll: () => [],
      querySelector: () => null,
    },
    navigator: {},
    setTimeout,
    clearTimeout,
    Math,
    Number,
    Array,
    Object,
    String,
    Promise,
    Error,
  };
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox);
  return sandbox.window.JONE.faceVerification;
}

function makeRealistic68Landmarks(offsetX = 0, offsetY = 0) {
  // Box at x=180, y=100, width=280, height=280 inside a 640x480 frame
  const pts = new Array(68);
  for (let i = 0; i < 68; i++) {
    pts[i] = { x: 320 + offsetX, y: 240 + offsetY };
  }
  // Jawline 0..16: left jaw (x=195) to chin (x=320, y=365) to right jaw (x=445)
  for (let i = 0; i <= 16; i++) {
    const t = i / 16;
    pts[i] = {
      x: 195 + t * 250 + offsetX,
      y: (i === 8 ? 365 : 280) + offsetY,
    };
  }
  // Left eye 36..41 around (265, 195)
  for (let i = 36; i < 42; i++) {
    pts[i] = { x: 265 + (i - 38) * 3 + offsetX, y: 195 + offsetY };
  }
  // Right eye 42..47 around (375, 195)
  for (let i = 42; i < 48; i++) {
    pts[i] = { x: 375 + (i - 44) * 3 + offsetX, y: 195 + offsetY };
  }
  // Nose bridge 27..30 and nose tip 31..35 around (320, 245..260)
  for (let i = 27; i < 31; i++) {
    pts[i] = { x: 320 + offsetX, y: 220 + (i - 27) * 5 + offsetY };
  }
  for (let i = 31; i < 36; i++) {
    pts[i] = { x: 320 + (i - 33) * 4 + offsetX, y: 255 + offsetY };
  }
  // Mouth 48..67 around (320, 305)
  for (let i = 48; i < 68; i++) {
    pts[i] = { x: 320 + (i - 58) * 3 + offsetX, y: 305 + offsetY };
  }
  return { positions: pts };
}

function makeDescriptor(seed = 0.1) {
  const vec = new Array(128);
  for (let i = 0; i < 128; i++) {
    vec[i] = Math.sin(i * 0.37 + seed) * 0.18;
  }
  return vec;
}

test("vendored self-hosted face-api script and model weights exist", () => {
  const vendorDir = path.join(FRONTEND, "vendor", "face-api");
  assert.ok(fs.existsSync(path.join(vendorDir, "face-api.js")), "face-api.js is missing");
  const requiredModels = [
    "tiny_face_detector_model-weights_manifest.json",
    "tiny_face_detector_model.bin",
    "face_landmark_68_model-weights_manifest.json",
    "face_landmark_68_model.bin",
    "face_recognition_model-weights_manifest.json",
    "face_recognition_model.bin",
  ];
  for (const file of requiredModels) {
    assert.ok(
      fs.existsSync(path.join(vendorDir, "model", file)),
      `missing vendored model file: ${file}`
    );
  }
});

test("Permissions-Policy allows camera=(self) and geolocation=(self) across deploy configs", () => {
  const files = [
    path.join(FRONTEND, "_headers"),
    path.join(FRONTEND, "vercel.json"),
    path.join(REPO_ROOT, "configuration", "frontend", "_headers"),
    path.join(REPO_ROOT, "configuration", "frontend", "vercel.json"),
  ];
  for (const file of files) {
    const content = fs.readFileSync(file, "utf8");
    assert.ok(/camera=\(self\)/.test(content), `${file} blocks camera access`);
    assert.ok(/geolocation=\(self\)/.test(content), `${file} blocks geolocation access`);
    assert.ok(!/camera=\(\)/.test(content), `${file} still has camera=()`);
  }
});

test("validateDetectionFrame rejects non-face objects, 0 faces, >1 faces, low confidence, and bad geometry", () => {
  const fv = loadFaceVerificationModule();
  const frameSize = { width: 640, height: 480 };
  const validBox = { x: 180, y: 100, width: 280, height: 280 };

  // 1. 0 faces (e.g. blank wall, ceiling, furniture)
  const noFace = fv.validateDetectionFrame([], frameSize);
  assert.equal(noFace.ok, false);
  assert.equal(noFace.reason, "NO_FACE");

  // 2. Multiple faces in frame
  const singleValid = {
    detection: { score: 0.92, box: validBox },
    landmarks: makeRealistic68Landmarks(),
    descriptor: makeDescriptor(0.1),
  };
  const multi = fv.validateDetectionFrame([singleValid, singleValid], frameSize);
  assert.equal(multi.ok, false);
  assert.equal(multi.reason, "MULTIPLE_FACES");

  // 3. A frame is judged structurally. A real face at 68% detector confidence
  // is a DETECTION-QUALITY number, not an identity verdict, and must not be
  // converted into "Face detection confidence is too low (68%)" before the
  // multi-frame gate has had any chance to judge it (the reported defect).
  const marginalFrame = fv.validateDetectionFrame(
    [
      {
        detection: { score: 0.68, box: validBox },
        landmarks: makeRealistic68Landmarks(),
        descriptor: makeDescriptor(0.1),
      },
    ],
    frameSize
  );
  assert.equal(marginalFrame.ok, true, "a real 68% face must reach the multi-frame gate");
  assert.equal(marginalFrame.score, 0.68);
  // Below the detector's own admission floor is no usable evidence at all —
  // reported as a missing detection, never as low "confidence" of a face.
  const belowFloor = fv.validateDetectionFrame([
    {
      detection: { score: 0.31, box: validBox },
      landmarks: makeRealistic68Landmarks(),
      descriptor: makeDescriptor(0.1),
    },
  ], frameSize);
  assert.equal(belowFloor.ok, false);
  assert.equal(belowFloor.reason, "LOW_DETECTION");
  const aboveEstablishedFloor = fv.validateDetectionFrame([{
    detection: { score: 0.75, box: validBox },
    landmarks: makeRealistic68Landmarks(), descriptor: makeDescriptor(0.1),
  }], frameSize);
  assert.equal(aboveEstablishedFloor.ok, true);

  // 4. Non-face landmark geometry (collapsed/misaligned points like a random object)
  const collapsedPts = new Array(68).fill({ x: 300, y: 240 });
  const badGeom = fv.validateDetectionFrame(
    [
      {
        detection: { score: 0.95, box: validBox },
        landmarks: { positions: collapsedPts },
        descriptor: makeDescriptor(0.1),
      },
    ],
    frameSize
  );
  assert.equal(badGeom.ok, false);
  assert.equal(badGeom.reason, "INVALID_GEOMETRY");

  // 5. Face too small / too far away
  const tooSmall = fv.validateDetectionFrame(
    [
      {
        detection: { score: 0.91, box: { x: 290, y: 210, width: 50, height: 50 } },
        landmarks: makeRealistic68Landmarks(),
        descriptor: makeDescriptor(0.1),
      },
    ],
    frameSize
  );
  assert.equal(tooSmall.ok, false);
  assert.equal(tooSmall.reason, "FACE_TOO_SMALL");

  // 6. Valid single human face passes
  const good = fv.validateDetectionFrame([singleValid], frameSize);
  assert.equal(good.ok, true);
  assert.equal(good.descriptor.length, 128);
});

test("verifyMultiFrameLiveness rejects static frames and unstable detections, and accepts natural live frames", () => {
  const fv = loadFaceVerificationModule();
  const frameSize = { width: 640, height: 480 };
  const validBox = { x: 180, y: 100, width: 280, height: 280 };

  const sample0 = fv.validateDetectionFrame(
    [
      {
        detection: { score: 0.93, box: validBox },
        landmarks: makeRealistic68Landmarks(0, 0),
        descriptor: makeDescriptor(0.1),
      },
    ],
    frameSize
  );
  assert.equal(sample0.ok, true);

  // Static identical frames must be rejected
  const staticCheck = fv.verifyMultiFrameLiveness([sample0, sample0, sample0, sample0]);
  assert.equal(staticCheck.ok, false);
  assert.equal(staticCheck.reason, "STATIC_FRAME");

  // Wildly drifting descriptors across frames must be rejected
  const wildSamples = [0.1, 2.5, 4.8, 1.2].map((seed, idx) =>
    fv.validateDetectionFrame(
      [
        {
          detection: { score: 0.93, box: validBox },
          landmarks: makeRealistic68Landmarks(idx * 1.2, idx * 0.8),
          descriptor: makeDescriptor(seed),
        },
      ],
      frameSize
    )
  );
  const unstableCheck = fv.verifyMultiFrameLiveness(wildSamples);
  assert.equal(unstableCheck.ok, false);
  assert.equal(unstableCheck.reason, "UNSTABLE_DETECTION");

  // Natural live micro-movement with consistent identity passes
  const liveSamples = [0, 1, 2, 3].map((step) =>
    fv.validateDetectionFrame(
      [
        {
          detection: { score: 0.94, box: validBox },
          landmarks: makeRealistic68Landmarks(step * 0.9, step * 0.6),
          descriptor: makeDescriptor(0.1 + step * 0.008),
        },
      ],
      frameSize
    )
  );
  const liveCheck = fv.verifyMultiFrameLiveness(liveSamples);
  assert.equal(liveCheck.ok, true);
  assert.equal(liveCheck.embedding.length, 128);
});

test("classifyCameraError returns actionable guidance for permission denied, missing camera, and busy camera", () => {
  const fv = loadFaceVerificationModule();
  assert.equal(fv.classifyCameraError({ name: "NotAllowedError" }).code, "PERMISSION_DENIED");
  assert.equal(fv.classifyCameraError({ name: "NotFoundError" }).code, "NO_CAMERA");
  assert.equal(fv.classifyCameraError({ name: "NotReadableError" }).code, "CAMERA_BUSY");
  assert.equal(fv.classifyCameraError({ name: "InsecureContextError" }).code, "INSECURE_CONTEXT");
});

test("workforce.html, staff-profile.html, and terminals.html load js/face-verification.js", () => {
  for (const page of ["workforce.html", "staff-profile.html", "terminals.html"]) {
    const html = fs.readFileSync(path.join(FRONTEND, "dashboard", page), "utf8");
    assert.ok(
      /js\/face-verification\.js/.test(html),
      `${page} does not load js/face-verification.js`
    );
  }
});

test("frame evidence: 68% detections from one continuous capture pass, isolated low scores do not", () => {
  const fv = loadFaceVerificationModule();
  const frameSize = { width: 640, height: 480 };
  const validBox = { x: 180, y: 100, width: 280, height: 280 };
  const frame = (score, step) =>
    fv.validateDetectionFrame(
      [
        {
          detection: { score: score, box: validBox },
          landmarks: makeRealistic68Landmarks(step * 0.7, step * 0.5),
          descriptor: makeDescriptor(0.1 + step * 0.006),
        },
      ],
      frameSize
    );

  // The reported case: every frame of a normal, still face scores 68%.
  // Six consecutive such frames are enough evidence; four are not.
  const reportedCase = fv.createFrameEvidence();
  let state = null;
  for (let step = 0; step < 4; step += 1) {
    state = reportedCase.push(frame(0.68, step), 1000 + step * 220);
  }
  assert.equal(state.complete, false, "4 marginal frames must not be enough");
  for (let step = 4; step < 6; step += 1) {
    state = reportedCase.push(frame(0.68, step), 1000 + step * 220);
  }
  assert.equal(state.complete, true, "6 consecutive 68% frames are real evidence");
  assert.equal(state.streakLen, 6);
  assert.ok(state.average >= 0.64);

  // The old release gate admits 4 frames at >= 72% - that is unchanged.
  const confident = fv.createFrameEvidence();
  for (let step = 0; step < 4; step += 1) {
    state = confident.push(frame(0.73, step), 2000 + step * 220);
  }
  assert.equal(state.complete, true);
  assert.equal(state.confident, true);

  // Four marginal frames plus one weak frame never complete a streak.
  const mixed = fv.createFrameEvidence();
  for (let step = 0; step < 4; step += 1) {
    state = mixed.push(frame(0.61, step), 3000 + step * 220);
  }
  assert.equal(state.complete, false);
  assert.equal(mixed.push(frame(0.5, 4), 3900).streakLen, 0, "a weak frame breaks the streak");

  // Frames separated by a long pause are never spliced together: a burst of
  // good frames after a gap cannot borrow the earlier ones.
  const spliced = fv.createFrameEvidence();
  for (let step = 0; step < 3; step += 1) {
    state = spliced.push(frame(0.9, step), 4000 + step * 220);
  }
  state = spliced.push(frame(0.9, 3), 9000);
  assert.equal(state.streakLen, 1, "a long gap resets the streak");
  assert.equal(state.complete, false);

  // Values above the confident level must not be mixed in selectively: any
  // frame below the confident level makes the confident run restart.
  const run = fv.createFrameEvidence();
  state = run.push(frame(0.75, 0), 5000);
  state = run.push(frame(0.75, 1), 5220);
  state = run.push(frame(0.68, 2), 5440);
  state = run.push(frame(0.75, 3), 5660);
  assert.equal(state.confident, false);
  assert.equal(state.complete, false);
});

test("exposure is a hint for a detected face, never a rejection of it", () => {
  const fv = loadFaceVerificationModule();
  // A dark frame still classifies as too dark...
  assert.equal(fv.classifyLighting({ luma: 10, clipped: 0 }).ok, false);
  assert.equal(fv.classifyLighting({ luma: 10, clipped: 0 }).reason, "TOO_DARK");
  // ...but for a face that already passed detection it only returns advice.
  const hint = fv.frameLightingHint({ luma: 10, clipped: 0 });
  assert.ok(/too dark/i.test(hint), "the desk still gets actionable lighting advice");
  assert.equal(fv.frameLightingHint({ luma: 120, clipped: 0.02 }), "");
  assert.equal(fv.frameLightingHint(null), "");
});

test("a validated frame is measured on its face box, not the whole room", () => {
  const source = fs.readFileSync(path.join(FRONTEND, "js", "face-verification.js"), "utf8");
  // Both capture loops must hand the validated frame's FACE BOX to the
  // luminance sampler; measuring the whole frame measured the bright window
  // behind the guest and produced a false "lighting" verdict.
  const calls = (source.match(/frameLightingHint\(measureFrameLuminance\([^)]*\)\)/g) || []);
  assert.equal(calls.length, 2, `both capture loops must measure the face box: ${calls.join(" | ")}`);
  for (const call of calls) {
    assert.ok(/\.box\)/.test(call), `exposure must be measured with check.box: ${call}`);
  }
});

test("no code path turns a detector score into a global identity threshold", () => {
  const fv = loadFaceVerificationModule();
  assert.equal(fv.MIN_DETECTOR_SCORE < 0.72, true, "the frame floor is the detector's own floor");
  assert.equal(fv.CONFIDENT_DETECTION_SCORE, 0.72, "the confident-frame level is unchanged");
  assert.ok(fv.CONFIDENT_FRAMES_REQUIRED >= 4);
  assert.ok(fv.FALLBACK_FRAMES_REQUIRED > fv.CONFIDENT_FRAMES_REQUIRED);
  assert.ok(fv.FALLBACK_AVERAGE_SCORE >= fv.MIN_DETECTOR_SCORE);
});
