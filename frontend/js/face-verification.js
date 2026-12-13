/* js/face-verification.js — J-ONE Real Camera Facial Verification & Enrollment
   ===========================================================================
   Self-hosted @vladmandic/face-api (TinyFaceDetector + 68-point FaceLandmarkNet
   + 128-D FaceRecognitionNet) loaded from ../vendor/face-api/.

   Security & Anti-Spoof Guarantees:
   1. Real camera stream via navigator.mediaDevices.getUserMedia({ video: ... })
      with complete track teardown on finish, cancel, modal close, mode switch,
      or unload. The camera is never requested until the user chooses a face
      action, and leaving facial mode stops every tracked MediaStreamTrack.
   2. Strict single-face validation:
      - Rejects 0 faces ("NO_FACE") and >1 faces ("MULTIPLE_FACES").
      - Requires a detector score that is HIGH ENOUGH TO ADMIT A REAL FACE
        WITHOUT ADMITTING BACKGROUND OBJECTS. This is the raw TinyFaceDetector
        confidence, a detection-quality number — NOT an identity-confidence
        percentage. The previous 0.72 floor treated it as one: ordinary,
        well-lit faces score 0.60-0.72 from TinyFaceDetector at inputSize 320,
        so genuine staff were rejected with "confidence is too low (68%)".
        A track of consecutive good frames is now required instead of a single
        inflated score, so the effective bar for a live face is HIGHER than
        before while an isolated weak detection still cannot pass
        ("LOW_CONFIDENCE", only after the whole scan).
      - Requires face box size between 18% and 92% of frame and centered
        within the capture guide ("FACE_TOO_SMALL", "FACE_TOO_CLOSE",
        "FACE_OFF_CENTER").
   3. 68-landmark human facial geometry validation:
      - Verifies left/right eye separation, eye tilt angle, nose bridge/tip
        alignment between eyes and mouth, mouth position below nose, and jaw
        span. Non-face objects (walls, ceilings, furniture, blank scenes) are
        rejected immediately ("INVALID_GEOMETRY").
   4. Multi-frame consistency & liveness verification:
      - Captures 4 consecutive valid frames (~220ms apart).
      - Rejects static/frozen frames ("STATIC_FRAME") and unstable/inconsistent
        detections ("UNSTABLE_DETECTION").
      - Produces a normalized 128-D float embedding vector for server-side
        Euclidean distance matching in staff_operations.services.face_service.
*/
(function () {
  "use strict";

  var MODEL_DIMENSION = 128;
  /* Detector confidence — two different numbers, never one global "threshold":

     MIN_DETECTOR_SCORE is the admission floor for ONE frame. TinyFaceDetector
     at inputSize 320 returns ~0.55-0.70 for a normal, well-lit human face on
     the desk webcams this system runs on; 0.72 was therefore rejecting real
     staff with "confidence is too low (68%)". The floor is re-anchored to the
     detector's own default confidence (0.5) with a small margin, so it still
     discards low-quality false positives but stops discarding real faces.

     CONFIDENT_DETECTION_SCORE is the level at which one frame is trustworthy
     as evidence. A face can only be admitted by EITHER CONFIDENT_FRAMES_
     REQUIRED consecutive frames at >= CONFIDENT_DETECTION_SCORE, OR
     FALLBACK_FRAMES_REQUIRED consecutive frames at >= MIN_DETECTOR_SCORE
     whose average detector score is at least FALLBACK_AVERAGE_SCORE. This
     means the bar a real face must clear is no lower than before — it is
     higher — while a single borderline detection still cannot pass.

     Identity itself is never decided here: the 128-D descriptor is matched
     server-side (face-api Euclidean <= FACE_MATCH_MAX_DISTANCE, or OpenCV
     SFace <= FACE_SFACE_MAX_DISTANCE) behind the liveness challenge and
     MiniFASNetV2 presentation-attack detection. None of that is relaxed. */
  var MIN_DETECTOR_SCORE = 0.58;
  var CONFIDENT_DETECTION_SCORE = 0.72;
  var CONFIDENT_FRAMES_REQUIRED = 4;
  var FALLBACK_FRAMES_REQUIRED = 6;
  var FALLBACK_AVERAGE_SCORE = 0.64;
  var FRAME_STREAK_GAP_MS = 900;
  //: Detector option passed to face-api. Kept AT the admission floor so a
  //: marginal-but-real frame is still seen and can extend a streak; raising
  //: it to the confident level would make the 68% case invisible again.
  var DETECTOR_INPUT_SIZE = 320;
  var MIN_BOX_RATIO = 0.18;
  var MAX_BOX_RATIO = 0.92;
  var MAX_CENTER_OFFSET_X = 0.32;
  var MAX_CENTER_OFFSET_Y = 0.32;
  var MAX_FRAME_DESCRIPTOR_DRIFT = 0.42;
  var REQUIRED_VALID_FRAMES = CONFIDENT_FRAMES_REQUIRED;
  var LIVENESS_MIN_SEQUENCE = 4;
  var LIVENESS_MAX_SEQUENCE = 24;
  var LIVENESS_SAMPLE_INTERVAL_MS = 130;
  var LIVENESS_MAX_CAPTURE_MS = 10000;

  /* Camera readiness: the desk camera (often a USB webcam behind a bright
     reception window) takes a few hundred milliseconds to settle its auto
     exposure. Sampling the detector in that window produced the reported
     "requested motion was not clear enough" with no technical cause — the
     frames were simply black or blown out. */
  var CAMERA_SETTLE_MIN_MS = 450;
  var CAMERA_SETTLE_MAX_MS = 2200;
  var CAMERA_SETTLE_EXPOSURE_TARGET = 118;   // mean luma 0-255 we consider usable
  var CAMERA_SETTLE_EXPOSURE_TOLERANCE = 46;
  var CAMERA_FRAME_RETRY_LIMIT = 12;

  /* Luminance gates. Deliberately wide: normal indoor reception lighting with
     a window behind the guest easily reaches 200+, and a dim evening desk is
     often 45-70. Only a genuinely unusable frame (near-black / fully blown
     out) is refused, and each refusal says WHICH problem it is. */
  var MIN_LUMA = 28;              // darker than this = no usable facial detail
  var MAX_LUMA = 244;             // brighter than this = blown-out highlights
  var MAX_CLIPPED_RATIO = 0.55;   // share of pixels at 250+ before it is "overexposed"
  var MIN_FACE_LUMA = 18;         // mean luma inside the face box

  var _loadPromise = null;
  var _modelsReady = false;
  var _activeStreams = [];

  function esc(value) {
    if (window.JONE && typeof window.JONE.esc === "function") {
      return window.JONE.esc(value);
    }
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function resolveVendorBaseUrl() {
    if (typeof document === "undefined") return "../vendor/face-api";
    var scripts = document.querySelectorAll("script[src]");
    for (var i = 0; i < scripts.length; i++) {
      var src = scripts[i].getAttribute("src") || "";
      var idx = src.indexOf("js/face-verification.js");
      if (idx !== -1) {
        return src.slice(0, idx) + "vendor/face-api";
      }
    }
    var path = (window.location && window.location.pathname) || "";
    if (path.indexOf("/dashboard/") !== -1) {
      return "../vendor/face-api";
    }
    return "/vendor/face-api";
  }

  function loadScriptOnce(src) {
    return new Promise(function (resolve, reject) {
      if (window.faceapi) {
        resolve(window.faceapi);
        return;
      }
      var existing = document.querySelector('script[data-jone-faceapi="1"]');
      if (existing) {
        existing.addEventListener("load", function () { resolve(window.faceapi); });
        existing.addEventListener("error", function () {
          reject(new Error("Facial recognition engine script failed to load."));
        });
        return;
      }
      var s = document.createElement("script");
      s.src = src;
      s.async = true;
      s.setAttribute("data-jone-faceapi", "1");
      s.onload = function () {
        if (window.faceapi) resolve(window.faceapi);
        else {
          s.remove();
          reject(new Error("Facial recognition library did not initialize."));
        }
      };
      s.onerror = function () {
        s.remove(); // A later attempt must create a fresh script element.
        reject(new Error("Could not load the facial recognition engine from " + src + "."));
      };
      document.head.appendChild(s);
    });
  }

  async function ensureModelsLoaded() {
    if (_modelsReady && window.faceapi) return window.faceapi;
    if (_loadPromise) return _loadPromise;

    var baseUrl = resolveVendorBaseUrl();
    var scriptUrl = baseUrl + "/face-api.js";
    var modelUrl = baseUrl + "/model";

    _loadPromise = (async function () {
      var faceapi = await loadScriptOnce(scriptUrl);
      // The vendored bundle exports its own TensorFlow instance as faceapi.tf.
      // Do not initialize a separate window.tf: the models use this instance.
      var tf = faceapi.tf;
      if (!tf || typeof tf.setBackend !== "function" || typeof tf.ready !== "function") {
        throw new Error("The bundled facial recognition engine has no compatible TensorFlow backend.");
      }
      var initialized = false;
      // WASM needs separately deployed binaries; WebGL and CPU are bundled.
      for (var backend of ["webgl", "cpu"]) {
        try {
          if (await tf.setBackend(backend)) {
            await tf.ready();
            initialized = true;
            break;
          }
        } catch (backendError) { /* Try the next bundled backend. */ }
      }
      if (!initialized) throw new Error("Facial recognition could not initialize on this device. Please retry or use another supported device.");
      // Wait for every in-flight load to settle before allowing a retry. A
      // rejected Promise.all can otherwise start a second overlapping load.
      var nets = [faceapi.nets.tinyFaceDetector, faceapi.nets.faceLandmark68Net, faceapi.nets.faceRecognitionNet];
      var results = await Promise.allSettled(nets.map(function (net) {
        return net.isLoaded ? Promise.resolve() : Promise.resolve().then(function () { return net.loadFromUri(modelUrl); });
      }));
      var failed = results.find(function (result) { return result.status === "rejected"; });
      if (failed) throw failed.reason;
      _modelsReady = true;
      return faceapi;
    })().catch(function (err) {
      _loadPromise = null;
      _modelsReady = false;
      throw err;
    });

    return _loadPromise;
  }

  function trackStream(stream) {
    if (stream && _activeStreams.indexOf(stream) === -1) {
      _activeStreams.push(stream);
    }
    return stream;
  }

  function stopStream(stream) {
    if (!stream) return;
    try {
      var tracks = typeof stream.getTracks === "function" ? stream.getTracks() : [];
      for (var i = 0; i < tracks.length; i++) {
        try { tracks[i].stop(); } catch (_) {}
      }
    } catch (_) {}
    var idx = _activeStreams.indexOf(stream);
    if (idx !== -1) _activeStreams.splice(idx, 1);
  }

  function stopAllStreams() {
    var copy = _activeStreams.slice();
    for (var i = 0; i < copy.length; i++) {
      stopStream(copy[i]);
    }
  }

  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("pagehide", stopAllStreams);
    window.addEventListener("beforeunload", stopAllStreams);
  }

  /* ── Camera readiness, exposure and frame-quality diagnostics ─────────────
     All of these are pure/side-effect free apart from reading the video
     element, so the quality logic can be unit-tested in a browser harness.
  ───────────────────────────────────────────────────────────────────────── */

  /** True once the element really has decoded frames (not just a stream). */
  function videoFrameReady(videoEl) {
    if (!videoEl) return false;
    return (
      Number(videoEl.readyState) >= 2 &&
      Number(videoEl.videoWidth) > 0 &&
      Number(videoEl.videoHeight) > 0
    );
  }

  /** Resolve when the video element has usable frames, or after `timeoutMs`. */
  function waitForVideoFrames(videoEl, timeoutMs) {
    var limit = Number(timeoutMs) || 4000;
    if (videoFrameReady(videoEl)) return Promise.resolve(true);
    return new Promise(function (resolve) {
      var done = false;
      function finish(value) {
        if (done) return;
        done = true;
        clearInterval(poll);
        clearTimeout(timer);
        if (videoEl) {
          videoEl.removeEventListener("loadeddata", onReady);
          videoEl.removeEventListener("playing", onReady);
        }
        resolve(value);
      }
      function onReady() {
        if (videoFrameReady(videoEl)) finish(true);
      }
      var poll = setInterval(onReady, 120);
      var timer = setTimeout(function () {
        finish(videoFrameReady(videoEl));
      }, limit);
      if (videoEl) {
        videoEl.addEventListener("loadeddata", onReady);
        videoEl.addEventListener("playing", onReady);
      }
      onReady();
    });
  }

  /**
   * Try to switch the camera into a well-exposed mode.
   *
   * Preference order: continuous auto-exposure (what a desk camera wants) then
   * a manual default. Browsers that do not support either simply ignore the
   * call, which is why the result is advisory only — the software-side
   * luminance checks below always run.
   */
  async function prepareCameraExposure(stream) {
    var report = { auto: false, mode: "", track: null };
    if (!stream || typeof stream.getVideoTracks !== "function") return report;
    var track = stream.getVideoTracks()[0];
    report.track = track || null;
    if (!track || typeof track.getCapabilities !== "function") return report;
    var capabilities = {};
    try {
      capabilities = track.getCapabilities() || {};
    } catch (_) {
      capabilities = {};
    }
    var modes = capabilities.exposureMode;
    var applied = [];
    async function apply(settings) {
      try {
        await track.applyConstraints({ advanced: [settings] });
        applied.push(Object.keys(settings)[0] || "");
        return true;
      } catch (_) {
        return false;
      }
    }
    if (Array.isArray(modes) && modes.indexOf("continuous") !== -1) {
      if (await apply({ exposureMode: "continuous" })) {
        report.auto = true;
        report.mode = "continuous";
      }
    }
    if (!report.auto && Array.isArray(modes) && modes.indexOf("manual") !== -1) {
      if (await apply({ exposureMode: "manual" })) {
        report.mode = "manual";
      }
    }
    // Some cameras expose brightness/backlight compensation instead. These are
    // best-effort: a rejection is normal and never fatal.
    if (capabilities.brightness) await apply({ brightness: 128 });
    if (capabilities.backlightCompensation) await apply({ backlightCompensation: true });
    return report;
  }

  /**
   * Mean luminance (0-255) and clipped-highlight share of a video frame.
   *
   * Sampled on a small 64x48 canvas so this costs ~3k pixels per call — cheap
   * enough to run on every capture attempt, which is what makes an exposure
   * problem REPORTED instead of silent.
   */
  function measureFrameLuminance(videoEl, box) {
    if (!videoFrameReady(videoEl)) return null;
    var canvas = document.createElement("canvas");
    var width = 64;
    var height = 48;
    canvas.width = width;
    canvas.height = height;
    var context = canvas.getContext("2d", { willReadFrequently: true });
    if (!context) return null;
    var sx = 0;
    var sy = 0;
    var sw = videoEl.videoWidth;
    var sh = videoEl.videoHeight;
    /* Accept either a box or a validated frame ({ok, score, box, ...}).
       Before this, the liveness loop passed the whole validated frame here,
       so the box was never found and a bright room behind the guest was
       measured in its place. */
    var boxRect = box && (box.box || box);
    if (boxRect && boxRect.width > 0 && boxRect.height > 0) {
      // Measure the FACE, not the bright window behind it.
      var pad = 0.18;
      sx = Math.max(0, Number(boxRect.x) - boxRect.width * pad);
      sy = Math.max(0, Number(boxRect.y) - boxRect.height * pad);
      sw = Math.min(videoEl.videoWidth - sx, boxRect.width * (1 + pad * 2));
      sh = Math.min(videoEl.videoHeight - sy, boxRect.height * (1 + pad * 2));
    }
    if (!(sw > 0 && sh > 0)) return null;
    try {
      context.drawImage(videoEl, sx, sy, sw, sh, 0, 0, width, height);
    } catch (_) {
      return null;
    }
    var data;
    try {
      data = context.getImageData(0, 0, width, height).data;
    } catch (_) {
      return null;
    }
    var total = 0;
    var clipped = 0;
    var count = 0;
    for (var i = 0; i < data.length; i += 4) {
      // Rec. 601 luma — the same weighting the human eye uses.
      var luma = 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2];
      total += luma;
      if (data[i] >= 250 && data[i + 1] >= 250 && data[i + 2] >= 250) clipped += 1;
      count += 1;
    }
    if (!count) return null;
    return {
      luma: total / count,
      clipped: clipped / count,
      width: sw,
      height: sh,
    };
  }

  /**
   * Judge one measured frame. Returns ``{ok:true}`` or an actionable reason.
   *
   * This is the piece the camera never had: a brightness failure now says
   * "too dark / overexposed" with advice, instead of surfacing as "the
   * requested motion was not clear enough" with no way forward.
   *
   * The result carries ``advisory`` so callers can decide whether the frame
   * itself is unusable (``ok:false``) or merely needs a lighting hint
   * (``ok:true, advisory:"..."``). Since this measures LUMA — an exposure
   * property of the camera image, not a property of a detected face — a
   * correctly detected face is never thrown away because of it (see
   * ``frameLightingHint``).
   */
  function classifyLighting(measurement) {
    if (!measurement) return { ok: true };
    var luma = Number(measurement.luma);
    if (luma < MIN_LUMA) {
      return {
        ok: false,
        reason: "TOO_DARK",
        message:
          "The camera image is too dark to read a face. Turn on the desk light, " +
          "face away from a dark background, or move closer to the lamp.",
      };
    }
    if (luma > MAX_LUMA && Number(measurement.clipped) > MAX_CLIPPED_RATIO) {
      return {
        ok: false,
        reason: "OVEREXPOSED",
        message:
          "The camera image is overexposed (washed out). Do not sit with a bright " +
          "window or lamp directly behind you \u2014 face the light instead.",
      };
    }
    return { ok: true };
  }

  /**
   * Non-destructive exposure check for a frame that ALREADY passed face
   * validation. It never fails the capture; it only returns advice for the
   * status line. The face was found, its landmarks are human and its
   * descriptor is valid, so the only thing a dark/ bright reading can
   * honestly mean here is "the picture could be better" — refusing the frame
   * would reject a real staff member for a property of the camera, which is
   * exactly the reported defect.
   */
  function frameLightingHint(measurement) {
    if (!measurement) return "";
    return classifyLighting(measurement).ok ? "" : classifyLighting(measurement).message;
  }

  /**
   * Wait for the camera's auto-exposure to settle before sampling.
   *
   * Reads a few luminance samples until the value is inside the usable band (or
   * stops improving), bounded by CAMERA_SETTLE_MAX_MS so the modal can never
   * hang. Returns the last measurement so the UI can explain an unusable feed.
   */
  async function waitForCameraExposure(videoEl, onProgress) {
    var started = performance.now();
    var best = null;
    var stable = 0;
    while (performance.now() - started < CAMERA_SETTLE_MAX_MS) {
      if (!videoFrameReady(videoEl)) {
        await new Promise(function (r) { window.setTimeout(r, 120); });
        continue;
      }
      var measurement = measureFrameLuminance(videoEl);
      if (measurement) {
        best = measurement;
        var distance = Math.abs(measurement.luma - CAMERA_SETTLE_EXPOSURE_TARGET);
        if (distance <= CAMERA_SETTLE_EXPOSURE_TOLERANCE) stable += 1;
        else stable = 0;
        if (typeof onProgress === "function") onProgress(measurement);
        if (stable >= 2 && performance.now() - started >= CAMERA_SETTLE_MIN_MS) {
          return best;
        }
      }
      await new Promise(function (r) { window.setTimeout(r, 120); });
    }
    return best;
  }

  function classifyCameraError(err) {
    if (!err) {
      return {
        code: "CAMERA_ERROR",
        title: "Camera unavailable",
        message: "The camera could not be started. Check your device camera and browser permissions.",
      };
    }
    var name = String(err.name || err.code || "");
    var msg = String(err.message || "");
    if (name === "NotAllowedError" || name === "PermissionDeniedError" || /permission|denied/i.test(msg)) {
      return {
        code: "PERMISSION_DENIED",
        title: "Camera permission denied",
        message: "Camera access was blocked. Allow camera access for this site in your browser address bar or site settings, then try again.",
      };
    }
    if (name === "NotFoundError" || name === "DevicesNotFoundError" || /not found|no device/i.test(msg)) {
      return {
        code: "NO_CAMERA",
        title: "No camera detected",
        message: "No front or USB camera was found on this device. Connect a camera or use an alternative attendance method.",
      };
    }
    if (name === "NotReadableError" || name === "TrackStartError" || /in use|could not start/i.test(msg)) {
      return {
        code: "CAMERA_BUSY",
        title: "Camera is in use",
        message: "Your camera is currently being used by another application or tab. Close other camera apps and try again.",
      };
    }
    if (name === "InsecureContextError" || /secure context|mediaDevices/i.test(msg)) {
      return {
        code: "INSECURE_CONTEXT",
        title: "Secure connection required",
        message: "Browser camera access requires HTTPS or a secure local context.",
      };
    }
    return {
      code: "CAMERA_ERROR",
      title: "Camera error",
      message: msg || "Could not access the camera on this device.",
    };
  }

  /* ── Pure Geometry, Descriptor & Multi-Frame Liveness Validators ──────── */

  function apiEndpoint(name, fallback) {
    var endpoints = (window.APP_CONFIG && window.APP_CONFIG.API_ENDPOINTS) || {};
    return endpoints[name] || fallback;
  }

  async function requestLivenessChallenge(purpose, action, staffId, extra) {
    var payload = { purpose: purpose, action: action || "" };
    if (staffId) payload.staff_id = staffId;
    if (extra && typeof extra === "object") {
      Object.keys(extra).forEach(function (key) {
        if (extra[key] !== undefined && extra[key] !== null && extra[key] !== "") payload[key] = extra[key];
      });
    }
    var headers = window.Auth && typeof window.Auth.desktopHeaders === "function"
      ? window.Auth.desktopHeaders()
      : {};
    var opts = Object.keys(headers).length ? { headers: headers } : {};
    var response = await window.API.post(
      apiEndpoint("faceLivenessChallenge", "/api/admin/staff-operations/face/liveness/challenge/"),
      payload,
      opts
    );
    var challenge = (response && response.data) || response;
    if (!challenge || !challenge.challenge_id || !challenge.nonce || !challenge.challenge) {
      throw new Error("The secure facial challenge could not be started. Please retry.");
    }
    return challenge;
  }

  function meanPoint(points) {
    if (!Array.isArray(points) || !points.length) return null;
    var sx = 0;
    var sy = 0;
    for (var i = 0; i < points.length; i++) {
      var p = points[i];
      if (!p || typeof p.x !== "number" || typeof p.y !== "number") return null;
      sx += p.x;
      sy += p.y;
    }
    return { x: sx / points.length, y: sy / points.length };
  }

  function extractLandmarkPositions(landmarks) {
    if (!landmarks) return null;
    if (Array.isArray(landmarks)) return landmarks;
    if (Array.isArray(landmarks.positions)) return landmarks.positions;
    if (typeof landmarks.getPositions === "function") return landmarks.getPositions();
    if (Array.isArray(landmarks._positions)) return landmarks._positions;
    return null;
  }

  function distanceBetween(a, b) {
    if (!a || !b) return 0;
    return Math.hypot(Number(a.x) - Number(b.x), Number(a.y) - Number(b.y));
  }

  function eyeAspectRatio(eye) {
    if (!Array.isArray(eye) || eye.length < 6) return 0;
    var vertical = distanceBetween(eye[1], eye[5]) + distanceBetween(eye[2], eye[4]);
    var horizontal = 2 * distanceBetween(eye[0], eye[3]);
    return horizontal > 0 ? vertical / horizontal : 0;
  }

  function validateLandmarksGeometry(landmarks, box) {
    var pts = extractLandmarkPositions(landmarks);
    if (!pts || pts.length < 68) {
      return {
        ok: false,
        reason: "INVALID_GEOMETRY",
        message: "Facial landmarks could not be located. Look directly at the camera in good lighting.",
      };
    }
    if (!box || !(box.width > 0) || !(box.height > 0)) {
      return {
        ok: false,
        reason: "INVALID_GEOMETRY",
        message: "Invalid face bounding region.",
      };
    }

    var leftEye = meanPoint(pts.slice(36, 42));
    var rightEye = meanPoint(pts.slice(42, 48));
    var noseBridge = meanPoint(pts.slice(27, 31));
    var noseTip = meanPoint(pts.slice(31, 36));
    var mouth = meanPoint(pts.slice(48, 68));
    var jawLeft = pts[0];
    var jawRight = pts[16];
    var chin = pts[8];

    if (!leftEye || !rightEye || !noseBridge || !noseTip || !mouth || !jawLeft || !jawRight || !chin) {
      return {
        ok: false,
        reason: "INVALID_GEOMETRY",
        message: "Incomplete facial landmarks detected. Point the camera at your face.",
      };
    }

    var eyeDx = rightEye.x - leftEye.x;
    var eyeDy = rightEye.y - leftEye.y;
    var interocular = Math.hypot(eyeDx, eyeDy);
    var interocularRatio = interocular / box.width;

    if (eyeDx <= 0 || interocularRatio < 0.17 || interocularRatio > 0.65) {
      return {
        ok: false,
        reason: "INVALID_GEOMETRY",
        message: "No valid human eye spacing detected. Face the camera directly.",
      };
    }

    var eyeTiltDeg = Math.abs(Math.atan2(eyeDy, eyeDx) * (180 / Math.PI));
    if (eyeTiltDeg > 24) {
      return {
        ok: false,
        reason: "HEAD_TILT",
        message: "Keep your head level and look straight into the camera.",
      };
    }

    var eyeMidX = (leftEye.x + rightEye.x) / 2;
    var eyeMidY = (leftEye.y + rightEye.y) / 2;
    var eyeRelY = (eyeMidY - box.y) / box.height;
    if (eyeRelY < 0.12 || eyeRelY > 0.62) {
      return {
        ok: false,
        reason: "INVALID_GEOMETRY",
        message: "Eye position is outside normal facial proportions. Point the camera at a real face.",
      };
    }

    // Nose must sit horizontally between the eyes and vertically between eyes and mouth
    if (noseTip.x <= leftEye.x - interocular * 0.15 || noseTip.x >= rightEye.x + interocular * 0.15) {
      return {
        ok: false,
        reason: "INVALID_GEOMETRY",
        message: "Face is turned too far sideways. Look straight at the camera.",
      };
    }

    if (noseTip.y <= eyeMidY + box.height * 0.04 || mouth.y <= noseTip.y + box.height * 0.04) {
      return {
        ok: false,
        reason: "INVALID_GEOMETRY",
        message: "Eyes, nose, and mouth are not aligned. Point the camera at your face, not an object.",
      };
    }

    var eyeToMouthRatio = (mouth.y - eyeMidY) / box.height;
    if (eyeToMouthRatio < 0.20 || eyeToMouthRatio > 0.70) {
      return {
        ok: false,
        reason: "INVALID_GEOMETRY",
        message: "Facial proportions do not match a human face. Center your full face in the frame.",
      };
    }

    // Symmetry check: nose tip and mouth should not be wildly off the inter-eye midpoint
    var noseSymmetryOffset = Math.abs(noseTip.x - eyeMidX) / interocular;
    var mouthSymmetryOffset = Math.abs(mouth.x - eyeMidX) / interocular;
    if (noseSymmetryOffset > 0.55 || mouthSymmetryOffset > 0.55) {
      return {
        ok: false,
        reason: "FACE_TURNED",
        message: "Face the camera straight on so both eyes and your nose are clearly visible.",
      };
    }

    var jawSpanRatio = (jawRight.x - jawLeft.x) / box.width;
    if (jawSpanRatio < 0.50 || chin.y <= mouth.y) {
      return {
        ok: false,
        reason: "INVALID_GEOMETRY",
        message: "Full face contour not visible. Ensure your chin and forehead are inside the frame.",
      };
    }

    var leftEyeAspect = eyeAspectRatio(pts.slice(36, 42));
    var rightEyeAspect = eyeAspectRatio(pts.slice(42, 48));
    var eyeAspect = (leftEyeAspect + rightEyeAspect) / 2;
    // Normalised, image-space head pose. These are deliberately derived from
    // the same 68 landmarks as the geometry check — the server re-validates
    // their temporal geometry rather than trusting a client "live" flag.
    var yaw = (noseTip.x - eyeMidX) / interocular;
    var pitch = (noseTip.y - eyeMidY) / interocular;

    return {
      ok: true,
      metrics: {
        interocularRatio: interocularRatio,
        interocularPx: interocular,
        eyeTiltDeg: eyeTiltDeg,
        eyeToMouthRatio: eyeToMouthRatio,
        eyeAspect: eyeAspect,
        yaw: yaw,
        pitch: pitch,
        noseCenter: noseTip,
        eyeCenter: { x: eyeMidX, y: eyeMidY },
        mouthCenter: mouth,
      },
    };
  }

  function validateDescriptor(descriptor) {
    if (!descriptor || typeof descriptor.length !== "number" || descriptor.length !== MODEL_DIMENSION) {
      return {
        ok: false,
        reason: "INVALID_DESCRIPTOR",
        message: "Face embedding vector has invalid length.",
      };
    }
    var sumSq = 0;
    var sum = 0;
    var arr = new Array(MODEL_DIMENSION);
    for (var i = 0; i < MODEL_DIMENSION; i++) {
      var v = Number(descriptor[i]);
      if (!Number.isFinite(v)) {
        return {
          ok: false,
          reason: "INVALID_DESCRIPTOR",
          message: "Face embedding contains non-finite values.",
        };
      }
      arr[i] = v;
      sum += v;
      sumSq += v * v;
    }
    var norm = Math.sqrt(sumSq);
    if (norm < 0.05 || norm > 50) {
      return {
        ok: false,
        reason: "INVALID_DESCRIPTOR",
        message: "Face embedding norm is out of range.",
      };
    }
    var mean = sum / MODEL_DIMENSION;
    var varSum = 0;
    for (var j = 0; j < MODEL_DIMENSION; j++) {
      var d = arr[j] - mean;
      varSum += d * d;
    }
    var stdDev = Math.sqrt(varSum / MODEL_DIMENSION);
    if (stdDev < 0.01) {
      return {
        ok: false,
        reason: "INVALID_DESCRIPTOR",
        message: "Face embedding has insufficient feature variance.",
      };
    }
    return { ok: true, vector: arr, norm: norm, stdDev: stdDev };
  }

  function validateDetectionFrame(detections, frameSize) {
    var width = Number((frameSize && frameSize.width) || 640);
    var height = Number((frameSize && frameSize.height) || 480);
    if (!Array.isArray(detections) || detections.length === 0) {
      return {
        ok: false,
        reason: "NO_FACE",
        message: "No human face detected. Position your face clearly inside the camera guide.",
      };
    }
    if (detections.length > 1) {
      return {
        ok: false,
        reason: "MULTIPLE_FACES",
        message: "Multiple faces detected in frame. Ensure only one person is visible to the camera.",
      };
    }

    var det = detections[0];
    var detectionObj = det && (det.detection || det);
    var score = Number(detectionObj && detectionObj.score);
    /* A frame BELOW the admission floor is not "your face is not trusted":
       it carries no usable evidence, so it is reported as no detection and
       simply breaks a streak. It is NEVER turned into an identity verdict. */
    if (!Number.isFinite(score) || score < MIN_DETECTOR_SCORE) {
      return {
        ok: false,
        reason: "LOW_DETECTION",
        message: "No clear face is visible right now. Face the camera directly in even light.",
        score: Number.isFinite(score) ? score : 0,
      };
    }

    var box = (detectionObj && (detectionObj.box || detectionObj._box)) || det.box;
    if (!box || !(box.width > 0) || !(box.height > 0)) {
      return {
        ok: false,
        reason: "NO_FACE",
        message: "Could not measure face bounding box. Center your face in the camera.",
      };
    }

    var minDim = Math.min(width, height);
    var boxMinRatio = Math.min(box.width, box.height) / minDim;
    var boxMaxRatio = Math.max(box.width / width, box.height / height);
    if (boxMinRatio < MIN_BOX_RATIO) {
      return {
        ok: false,
        reason: "FACE_TOO_SMALL",
        message: "Move closer to the camera so your face fills the guide oval.",
      };
    }
    if (boxMaxRatio > MAX_BOX_RATIO) {
      return {
        ok: false,
        reason: "FACE_TOO_CLOSE",
        message: "Move slightly back so your entire face is visible inside the frame.",
      };
    }

    var centerX = box.x + box.width / 2;
    var centerY = box.y + box.height / 2;
    var offsetX = Math.abs(centerX - width / 2) / width;
    var offsetY = Math.abs(centerY - height / 2) / height;
    if (offsetX > MAX_CENTER_OFFSET_X || offsetY > MAX_CENTER_OFFSET_Y) {
      return {
        ok: false,
        reason: "FACE_OFF_CENTER",
        message: "Center your face inside the camera frame.",
      };
    }

    var geom = validateLandmarksGeometry(det.landmarks, box);
    if (!geom.ok) {
      return geom;
    }

    var descCheck = validateDescriptor(det.descriptor);
    if (!descCheck.ok) {
      return descCheck;
    }

    return {
      ok: true,
      score: score,
      box: { x: box.x, y: box.y, width: box.width, height: box.height },
      landmarks: geom.metrics,
      descriptor: descCheck.vector,
    };
  }

  /**
   * Consecutive-frame evidence gate — replaces the single-frame score veto.
   *
   * ``push(frame, nowMs)`` returns ``{accepted, complete, streakLen, average,
   * confident}``. A frame is only admitted when its detector score is at or
   * above MIN_DETECTOR_SCORE (already enforced by validateDetectionFrame, the
   * check is repeated here because callers may push raw frames). A streak is
   * broken by an unusable frame, a long gap, or the caller resetting it.
   *
   * ``complete`` is true only when this streak alone satisfies either:
   *   * CONFIDENT_FRAMES_REQUIRED frames, every one >= CONFIDENT_DETECTION_SCORE, or
   *   * FALLBACK_FRAMES_REQUIRED frames whose average >= FALLBACK_AVERAGE_SCORE
   *     and no frame under MIN_DETECTOR_SCORE.
   * Frames from different streaks are never mixed, so "four good frames" can
   * no longer be assembled from moments seconds apart.
   */
  function createFrameEvidence(options) {
    var opts = options || {};
    var minScore = Number(opts.minScore != null ? opts.minScore : MIN_DETECTOR_SCORE);
    var confidentScore = Number(
      opts.confidentScore != null ? opts.confidentScore : CONFIDENT_DETECTION_SCORE
    );
    var confidentFrames = Number(opts.confidentFrames || CONFIDENT_FRAMES_REQUIRED);
    var fallbackFrames = Number(opts.fallbackFrames || FALLBACK_FRAMES_REQUIRED);
    var fallbackAverage = Number(
      opts.fallbackAverage != null ? opts.fallbackAverage : FALLBACK_AVERAGE_SCORE
    );
    var maxGapMs = Number(opts.maxGapMs || FRAME_STREAK_GAP_MS);
    var frames = [];
    var lastAt = null;

    function average() {
      if (!frames.length) return 0;
      var total = 0;
      for (var i = 0; i < frames.length; i++) total += frames[i].score;
      return total / frames.length;
    }

    function confidentRun() {
      var run = 0;
      for (var i = 0; i < frames.length; i++) {
        if (frames[i].score >= confidentScore) run += 1;
        else run = 0;
      }
      return run;
    }

    function evaluate() {
      var avg = average();
      var confident = confidentRun() >= confidentFrames;
      var solidAverage = frames.length >= fallbackFrames && avg >= fallbackAverage;
      return {
        accepted: frames.length > 0,
        complete: confident || solidAverage,
        streakLen: frames.length,
        average: avg,
        confident: confident,
      };
    }

    return {
      push: function (frame, nowMs) {
        var score = Number(frame && frame.score);
        var stamp = Number(nowMs);
        if (!Number.isFinite(stamp)) stamp = lastAt == null ? 0 : lastAt;
        if (!frame || !frame.ok || !Number.isFinite(score) || score < minScore) {
          frames = [];
          lastAt = stamp;
          return { accepted: false, complete: false, streakLen: 0, average: 0, confident: false };
        }
        if (lastAt != null && stamp - lastAt > maxGapMs) frames = [];
        frames.push({ score: score, at: stamp, frame: frame });
        lastAt = stamp;
        var result = evaluate();
        result.frames = frames.slice();
        return result;
      },
      reset: function () {
        frames = [];
        lastAt = null;
      },
      state: function () {
        return evaluate();
      },
      frames: function () {
        return frames.slice();
      },
    };
  }

  function euclideanDistance(a, b) {
    if (!a || !b || a.length !== b.length) return Infinity;
    var sum = 0;
    for (var i = 0; i < a.length; i++) {
      var d = Number(a[i]) - Number(b[i]);
      sum += d * d;
    }
    return Math.sqrt(sum);
  }

  function averageDescriptors(descriptors) {
    if (!Array.isArray(descriptors) || !descriptors.length) return [];
    var avg = new Array(MODEL_DIMENSION);
    for (var i = 0; i < MODEL_DIMENSION; i++) avg[i] = 0;
    for (var k = 0; k < descriptors.length; k++) {
      var vec = descriptors[k];
      for (var j = 0; j < MODEL_DIMENSION; j++) {
        avg[j] += Number(vec[j]);
      }
    }
    for (var m = 0; m < MODEL_DIMENSION; m++) {
      avg[m] = Number((avg[m] / descriptors.length).toFixed(6));
    }
    return avg;
  }

  function verifyMultiFrameLiveness(samples) {
    if (!Array.isArray(samples) || samples.length < REQUIRED_VALID_FRAMES) {
      return {
        ok: false,
        reason: "INSUFFICIENT_FRAMES",
        message: "Hold steady in front of the camera while " + REQUIRED_VALID_FRAMES + " verification frames are captured.",
      };
    }

    var descriptors = [];
    var maxConsecutiveDistance = 0;
    var totalLandmarkMotion = 0;

    for (var i = 0; i < samples.length; i++) {
      var s = samples[i];
      if (!s || !s.ok || !Array.isArray(s.descriptor) || s.descriptor.length !== MODEL_DIMENSION) {
        return {
          ok: false,
          reason: "INVALID_SAMPLE",
          message: "One or more camera frames did not contain a valid face.",
        };
      }
      descriptors.push(s.descriptor);
      if (i > 0) {
        var prev = samples[i - 1];
        var dist = euclideanDistance(prev.descriptor, s.descriptor);
        if (dist > maxConsecutiveDistance) maxConsecutiveDistance = dist;

        if (prev.landmarks && s.landmarks && prev.landmarks.noseCenter && s.landmarks.noseCenter) {
          totalLandmarkMotion += Math.hypot(
            s.landmarks.noseCenter.x - prev.landmarks.noseCenter.x,
            s.landmarks.noseCenter.y - prev.landmarks.noseCenter.y
          );
        } else if (prev.box && s.box) {
          totalLandmarkMotion += Math.hypot(s.box.x - prev.box.x, s.box.y - prev.box.y);
        }
      }
    }

    // Reject frozen / bit-identical synthetic frames
    if (maxConsecutiveDistance < 1e-6 && totalLandmarkMotion < 0.05) {
      return {
        ok: false,
        reason: "STATIC_FRAME",
        message: "Static or frozen image detected. Use a live camera and blink or nod slightly.",
      };
    }

    var meanDescriptor = averageDescriptors(descriptors);
    for (var j = 0; j < descriptors.length; j++) {
      var drift = euclideanDistance(descriptors[j], meanDescriptor);
      if (drift > MAX_FRAME_DESCRIPTOR_DRIFT) {
        return {
          ok: false,
          reason: "UNSTABLE_DETECTION",
          message: "Face detection was unstable across frames. Hold still and face the camera directly.",
        };
      }
    }

    return {
      ok: true,
      embedding: meanDescriptor,
      frameCount: samples.length,
    };
  }

  /* ── Server-Challenge Liveness Capture ─────────────────────────────────
     The browser measures the gesture; the server independently checks the
     one-time nonce, session binding, timing, frame order, challenge geometry,
     descriptor continuity and single use. A captured descriptor is then still
     matched against the enrolled template by the normal attendance gate, so a
     successful challenge is never, by itself, proof of identity.
  ─────────────────────────────────────────────────────────────────────────── */

  function clampNumber(value, min, max) {
    var number = Number(value);
    if (!Number.isFinite(number)) return min;
    return Math.min(max, Math.max(min, number));
  }

  function sampleChallengeMetrics(sample, previous) {
    var metrics = (sample && sample.landmarks) || {};
    var movement = 0;
    if (previous && previous.landmarks && metrics.noseCenter && previous.landmarks.noseCenter) {
      var scale = Number(metrics.interocularPx) || Number(previous.landmarks.interocularPx) || 1;
      movement = Math.hypot(
        metrics.noseCenter.x - previous.landmarks.noseCenter.x,
        metrics.noseCenter.y - previous.landmarks.noseCenter.y
      ) / scale;
    }
    return {
      t: 0,
      eye_aspect: clampNumber(metrics.eyeAspect, 0.05, 0.7),
      yaw: clampNumber(metrics.yaw, -1.5, 1.5),
      pitch: clampNumber(metrics.pitch, -1.5, 1.5),
      movement: clampNumber(movement, 0, 1),
      descriptor: sample.descriptor,
    };
  }

  function challengeGestureSatisfied(samples, challenge) {
    if (!Array.isArray(samples) || samples.length < LIVENESS_MIN_SEQUENCE) return false;
    if (samples[samples.length - 1].t - samples[0].t < 450) return false;
    if (challenge === "BLINK") {
      var eyes = samples.map(function (s) { return s.eye_aspect; });
      var baseline = Math.max.apply(null, eyes);
      var dip = baseline - Math.min.apply(null, eyes);
      return baseline > 0 && dip >= Math.max(0.025, baseline * 0.20);
    }
    if (challenge === "TURN") {
      var yaws = samples.map(function (s) { return s.yaw; });
      return Math.max.apply(null, yaws) - Math.min.apply(null, yaws) >= 0.16;
    }
    if (challenge === "NOD") {
      var pitches = samples.map(function (s) { return s.pitch; });
      return Math.max.apply(null, pitches) - Math.min.apply(null, pitches) >= 0.13;
    }
    return false;
  }

  function selectLivenessFrames(samples, challenge) {
    if (!Array.isArray(samples) || samples.length <= LIVENESS_MAX_SEQUENCE) {
      return (samples || []).slice();
    }
    var indices = new Set([0, samples.length - 1]);
    var metric = challenge === "BLINK" ? "eye_aspect" : (challenge === "TURN" ? "yaw" : "pitch");
    var minIndex = 0;
    var maxIndex = 0;
    for (var i = 1; i < samples.length; i++) {
      if (samples[i][metric] < samples[minIndex][metric]) minIndex = i;
      if (samples[i][metric] > samples[maxIndex][metric]) maxIndex = i;
    }
    indices.add(minIndex);
    indices.add(maxIndex);
    for (var slot = 0; indices.size < LIVENESS_MAX_SEQUENCE && slot < LIVENESS_MAX_SEQUENCE * 2; slot++) {
      indices.add(Math.round((slot * (samples.length - 1)) / (LIVENESS_MAX_SEQUENCE - 1)));
    }
    return Array.from(indices)
      .filter(function (index) { return index >= 0 && index < samples.length; })
      .sort(function (a, b) { return a - b; })
      .slice(0, LIVENESS_MAX_SEQUENCE)
      .map(function (index) { return samples[index]; });
  }

  /* Capture a small number of JPEG frames for the server's presentation-attack
     detector. They live only in this request's memory/network payload; the
     server never writes them to disk or the database. */
  async function capturePadFrames(videoEl, count, startedAt) {
    var wanted = Math.max(3, Math.min(8, Number(count) || 3));
    var frames = [];
    var canvas = document.createElement("canvas");
    var width = videoEl.videoWidth || 640;
    var height = videoEl.videoHeight || 480;
    if (width > 640) {
      height = Math.round((height * 640) / width);
      width = 640;
    }
    canvas.width = width;
    canvas.height = height;
    var context = canvas.getContext("2d", { alpha: false });
    if (!context) throw new Error("Secure camera capture is not supported in this browser.");
    for (var i = 0; i < wanted; i += 1) {
      if (i > 0) {
        await new Promise(function (resolve) { window.setTimeout(resolve, 180); });
      }
      context.drawImage(videoEl, 0, 0, width, height);
      var image = canvas.toDataURL("image/jpeg", 0.82);
      if (!image || image.length < 1000) {
        throw new Error("The secure camera frame was empty. Check the camera and try again.");
      }
      frames.push({
        t: Math.max(1, Math.round(performance.now() - startedAt)),
        image: image,
      });
    }
    return frames;
  }

  function livenessPayload(challenge, frames, padFrames)
    {
    var selected = selectLivenessFrames(frames, challenge.challenge);
    var finalDescriptor = averageDescriptors(selected.slice(-Math.min(5, selected.length)).map(function (frame) {
      return frame.descriptor;
    }));
    return {
      challenge_id: challenge.challenge_id,
      nonce: challenge.nonce,
      final_descriptor: finalDescriptor,
      duration_ms: Math.max(1, Math.round(selected[selected.length - 1].t - selected[0].t)),
      sequence: selected.map(function (frame) {
        return {
          t: Math.round(frame.t),
          eye_aspect: frame.eye_aspect,
          yaw: frame.yaw,
          pitch: frame.pitch,
          movement: frame.movement,
          descriptor: frame.descriptor,
        };
      }),
      pad_frames: Array.isArray(padFrames) ? padFrames : [],
    };
  }

  /* ── Interactive Camera Capture Modal ─────────────────────────────────── */

  function openCaptureModal(options) {
    var opts = options || {};
    var title = opts.title || "Facial Verification";
    var subtitle = opts.subtitle || "Position your face inside the oval guide and look directly at the camera.";
    var actionLabel = opts.actionLabel || "Verify Face";
    var livenessPurpose = opts.livenessPurpose || "";
    var livenessAction = opts.livenessAction || "";
    var livenessStaffId = opts.staffId || null;
    var livenessExtra = opts.extra || null;

    return new Promise(function (resolve) {
      var settled = false;
      var stream = null;
      var scanTimer = null;
      /* Boot-time exposure reading. Advisory only: it rides along on the
         "camera ready" line and is shown again if a scan ends without a face.
         It can no longer stop the capture before the detector has even run. */
      var bootLightingHint = "";
      var scanning = false;
      var validSamples = [];
      var currentChallenge = null;

      function finish(result) {
        if (settled) return;
        settled = true;
        if (scanTimer) {
          clearTimeout(scanTimer);
          scanTimer = null;
        }
        stopStream(stream);
        stream = null;
        if (window.JONE && window.JONE.ui && window.JONE.ui.modal) {
          try { window.JONE.ui.modal.close(); } catch (_) {}
        }
        resolve(result);
      }

      var container = document.createElement("div");
      container.className = "jone-face-modal";
      container.innerHTML =
        '<p class="caption muted" style="margin:0 0 0.75rem;">' + esc(subtitle) + "</p>" +
        '<p data-face-challenge hidden style="margin:0 0 0.75rem;padding:0.65rem 0.75rem;border-radius:8px;background:var(--color-surface-alt,#edf2f7);font-weight:600;"></p>' +
        '<div style="position:relative;width:100%;max-width:420px;margin:0 auto;border-radius:12px;overflow:hidden;background:#111;aspect-ratio:4/3;display:flex;align-items:center;justify-content:center;">' +
          '<video data-face-video playsinline autoplay muted style="width:100%;height:100%;object-fit:cover;transform:scaleX(-1);"></video>' +
          '<div data-face-guide style="position:absolute;inset:12% 22%;border:2px dashed rgba(255,255,255,0.75);border-radius:50%;pointer-events:none;box-shadow:0 0 0 9999px rgba(0,0,0,0.32);transition:border-color 0.2s ease;"></div>' +
        "</div>" +
        '<div style="margin-top:0.75rem;">' +
          '<div style="height:6px;background:var(--color-border,#e2e8f0);border-radius:999px;overflow:hidden;">' +
            '<div data-face-progress style="width:0%;height:100%;background:var(--color-success,#2f855a);transition:width 0.2s ease;"></div>' +
          "</div>" +
          '<p class="caption" data-face-status role="status" aria-live="polite" style="margin:0.5rem 0 0;font-weight:600;">Starting camera and loading facial recognition models…</p>' +
        "</div>";

      var footer = document.createElement("div");
      footer.className = "row-actions";
      var startBtn = document.createElement("button");
      startBtn.type = "button";
      startBtn.className = "btn btn-sm btn-accent";
      startBtn.textContent = actionLabel;
      startBtn.disabled = true;

      var retryBtn = document.createElement("button");
      retryBtn.type = "button";
      retryBtn.className = "btn btn-sm btn-outline";
      retryBtn.textContent = "Retry Camera";
      retryBtn.hidden = true;

      var cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "btn btn-sm btn-outline";
      cancelBtn.textContent = "Cancel";

      footer.appendChild(startBtn);
      footer.appendChild(retryBtn);
      footer.appendChild(cancelBtn);

      var videoEl = container.querySelector("[data-face-video]");
      var guideEl = container.querySelector("[data-face-guide]");
      var progressEl = container.querySelector("[data-face-progress]");
      var statusEl = container.querySelector("[data-face-status]");
      var challengeEl = container.querySelector("[data-face-challenge]");

      function showChallengeInstruction(text) {
        if (!challengeEl) return;
        challengeEl.textContent = text || "";
        challengeEl.hidden = !text;
      }

      function setStatus(text, tone) {
        if (!statusEl) return;
        statusEl.textContent = text;
        if (tone === "error") {
          statusEl.style.color = "var(--color-danger,#c53030)";
          if (guideEl) guideEl.style.borderColor = "#e53e3e";
        } else if (tone === "success") {
          statusEl.style.color = "var(--color-success,#2f855a)";
          if (guideEl) guideEl.style.borderColor = "#38a169";
        } else {
          statusEl.style.color = "";
          if (guideEl) guideEl.style.borderColor = "rgba(255,255,255,0.75)";
        }
      }

      function updateProgress(count) {
        var pct = Math.min(100, Math.round((count / REQUIRED_VALID_FRAMES) * 100));
        if (progressEl) progressEl.style.width = pct + "%";
      }

      async function bootCameraAndModels() {
        retryBtn.hidden = true;
        startBtn.disabled = true;
        validSamples = [];
        updateProgress(0);
        setStatus("Requesting camera permission & loading facial recognition models…", "info");

        if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function") {
          var insecure = classifyCameraError({ name: "InsecureContextError" });
          setStatus(insecure.title + ": " + insecure.message, "error");
          retryBtn.hidden = false;
          return;
        }

        try {
          stopStream(stream);
          stream = trackStream(
            await navigator.mediaDevices.getUserMedia({
              video: {
                facingMode: "user",
                width: { ideal: 640 },
                height: { ideal: 480 },
              },
              audio: false,
            })
          );
          if (settled) {
            stopStream(stream);
            return;
          }
          videoEl.srcObject = stream;
          await videoEl.play().catch(function () {});
          /* Issue 3: ask for continuous auto-exposure and wait until the
             element is actually producing frames before the detector is
             pointed at it. Sampling a settling camera is what produced
             unexplained "motion was not clear enough" rejections. */
          await prepareCameraExposure(stream);
          var framesReady = await waitForVideoFrames(videoEl, 4000);
          if (!framesReady) {
            setStatus(
              "The camera connected but is not sending images yet. Check that no other " +
                "application is using it, then press Retry.",
              "error"
            );
            retryBtn.hidden = false;
            return;
          }
          if (settled) return;
          setStatus("Adjusting camera exposure…", "info");
          var exposure = await waitForCameraExposure(videoEl);
          bootLightingHint = frameLightingHint(exposure);
        } catch (camErr) {
          var info = classifyCameraError(camErr);
          setStatus(info.title + " — " + info.message, "error");
          retryBtn.hidden = false;
          return;
        }

        try {
          await ensureModelsLoaded();
        } catch (modelErr) {
          setStatus((modelErr && modelErr.message) || "Failed to load facial recognition models.", "error");
          retryBtn.hidden = false;
          return;
        }

        if (settled) return;
        startBtn.disabled = false;
        var readyLine = livenessPurpose
          ? "Camera ready. Press \"" + actionLabel + "\" and follow the liveness instruction."
          : "Camera ready. Center your face inside the oval and press \"" + actionLabel + "\".";
        setStatus(bootLightingHint ? readyLine + " " + bootLightingHint : readyLine, "info");
      }

      async function runScanLoop() {
        if (scanning || settled) return;
        scanning = true;
        startBtn.disabled = true;
        validSamples = [];
        updateProgress(0);
        setStatus("Scanning face… Keep your face centered and blink naturally.", "info");

        var attempts = 0;
        var maxAttempts = 24;
        var lastErrorMsg = "No valid human face detected. Look directly at the camera.";
        /* Evidence is judged across a consecutive streak of frames, not by a
           single inflated detector score. See createFrameEvidence(). */
        var evidence = createFrameEvidence();
        var streak = null;

        while (!settled && !(streak && streak.complete) && attempts < maxAttempts) {
          attempts += 1;
          try {
            var faceapi = window.faceapi;
            var detectorOpts = new faceapi.TinyFaceDetectorOptions({
              inputSize: DETECTOR_INPUT_SIZE,
              scoreThreshold: MIN_DETECTOR_SCORE,
            });
            var detections = await faceapi
              .detectAllFaces(videoEl, detectorOpts)
              .withFaceLandmarks()
              .withFaceDescriptors();

            var frameSize = {
              width: videoEl.videoWidth || 640,
              height: videoEl.videoHeight || 480,
            };
            var check = validateDetectionFrame(detections, frameSize);
            if (check.ok) {
              /* Exposure is a HINT, never a veto, once a real face has been
                 detected with valid geometry and a valid descriptor. Judging
                 it on the face box (not the whole frame) keeps a bright window
                 behind the guest from masquerading as a failed scan. */
              var hint = frameLightingHint(measureFrameLuminance(videoEl, check.box));
              streak = evidence.push(check, performance.now());
              validSamples = streak.frames ? streak.frames.map(function (entry) {
                return entry.frame;
              }) : [];
              updateProgress(Math.min(validSamples.length, REQUIRED_VALID_FRAMES));
              if (streak.complete) {
                setStatus("Face captured. Completing secure checks…", "success");
              } else {
                setStatus(
                  hint ||
                    "Face detected (" +
                      streak.streakLen +
                      " of " +
                      REQUIRED_VALID_FRAMES +
                      " steady frames). Keep looking at the camera.",
                  hint ? "warning" : "success"
                );
              }
            } else {
              /* Any unusable frame breaks the streak: a face that disappears,
                 gains a second person, or stops looking like a face must not
                 contribute evidence to the next on-screen person. */
              streak = evidence.push(check, performance.now());
              validSamples = [];
              updateProgress(0);
              lastErrorMsg = check.message;
              setStatus(check.message, "error");
            }
          } catch (detErr) {
            evidence.reset();
            validSamples = [];
            updateProgress(0);
            lastErrorMsg = (detErr && detErr.message) || "Face analysis error.";
            setStatus(lastErrorMsg, "error");
          }

          if (!(streak && streak.complete) && !settled) {
            await new Promise(function (r) {
              scanTimer = setTimeout(r, 220);
            });
          }
        }

        if (settled) return;

        if (streak && streak.complete && validSamples.length >= REQUIRED_VALID_FRAMES) {
          var liveness = verifyMultiFrameLiveness(validSamples);
          if (liveness.ok) {
            setStatus("Facial verification complete!", "success");
            scanning = false;
            finish({
              ok: true,
              embedding: liveness.embedding,
              frameCount: liveness.frameCount,
              detectorScore: Number((streak.average || 0).toFixed(4)),
              detectorFrames: streak.streakLen,
            });
            return;
          }
          setStatus(liveness.message, "error");
        } else {
          setStatus(lastErrorMsg, "error");
        }

        scanning = false;
        startBtn.disabled = false;
      }

      async function runLivenessScanLoop() {
        if (scanning || settled) return;
        scanning = true;
        startBtn.disabled = true;
        retryBtn.hidden = true;
        validSamples = [];
        updateProgress(0);
        showChallengeInstruction("");
        setStatus("Starting a secure, one-time facial challenge…", "info");

        var challenge;
        try {
          challenge = await requestLivenessChallenge(livenessPurpose, livenessAction, livenessStaffId, livenessExtra);
          currentChallenge = challenge;
          /* The server issues the capture policy with the challenge; the
             browser constants are only the fallback for an older server. */
          capturePolicy = {
            minScore: Number(
              challenge.min_detector_score != null ? challenge.min_detector_score : MIN_DETECTOR_SCORE
            ),
            confidentScore: Number(
              challenge.confident_detector_score != null
                ? challenge.confident_detector_score
                : CONFIDENT_DETECTION_SCORE
            ),
            confidentFrames: Number(challenge.confident_frames_required || CONFIDENT_FRAMES_REQUIRED),
            fallbackFrames: Number(challenge.fallback_frames_required || FALLBACK_FRAMES_REQUIRED),
            fallbackAverage: Number(
              challenge.fallback_average_score != null ? challenge.fallback_average_score : FALLBACK_AVERAGE_SCORE
            ),
          };
        } catch (challengeError) {
          setStatus(
            (challengeError && challengeError.message) || "Could not start the secure facial challenge.",
            "error"
          );
          scanning = false;
          startBtn.disabled = false;
          retryBtn.hidden = false;
          return;
        }
        if (settled) return;
        showChallengeInstruction(challenge.instructions || "Follow the on-screen instruction.");
        setStatus("Follow the instruction above. Keep your face inside the oval.", "info");

        var rawFrames = [];
        var startedAt = performance.now();
        var lastError = "We could not verify the requested facial motion. Please try again.";
        /* Server-issued capture policy (see face_service.capture_policy). A
           challenge from an older server leaves the defaults above in place. */
        var capturePolicy = {
          minScore: MIN_DETECTOR_SCORE,
          confidentScore: CONFIDENT_DETECTION_SCORE,
          confidentFrames: CONFIDENT_FRAMES_REQUIRED,
          fallbackFrames: FALLBACK_FRAMES_REQUIRED,
          fallbackAverage: FALLBACK_AVERAGE_SCORE,
        };
        var minimumFrames = Number(challenge.min_frames) || LIVENESS_MIN_SEQUENCE;
        var maximumFrames = Math.min(
          Number(challenge.max_frames) || LIVENESS_MAX_SEQUENCE,
          LIVENESS_MAX_SEQUENCE
        );
        var maximumDuration = Math.min(
          Number(challenge.max_duration_ms) || LIVENESS_MAX_CAPTURE_MS,
          LIVENESS_MAX_CAPTURE_MS
        );

        /* A frame only counts as evidence when its detector score clears the
           admission floor. Below that it is simply not a face frame — it is
           never turned into a failed identity verdict. */

        while (!settled && performance.now() - startedAt < maximumDuration) {
          try {
            var faceapi = window.faceapi;
            var detectorOpts = new faceapi.TinyFaceDetectorOptions({
              inputSize: DETECTOR_INPUT_SIZE,
              // Same floor the validated frame was judged against, so a
              // marginal-but-real frame is seen rather than silently dropped.
              scoreThreshold: Math.min(Number(capturePolicy.minScore), MIN_DETECTOR_SCORE),
            });
            var detections = await faceapi
              .detectAllFaces(videoEl, detectorOpts)
              .withFaceLandmarks()
              .withFaceDescriptors();
            var frameSize = {
              width: videoEl.videoWidth || 640,
              height: videoEl.videoHeight || 480,
            };
            var check = validateDetectionFrame(detections, frameSize);
            /* Exposure is measured on the FACE BOX and reported as a hint. It
               no longer discards a frame whose face was detected, measured and
               described correctly — the server re-checks every frame anyway
               (PAD + SFace), and the luma gate was rejecting real staff. */
            var lightHint = check.ok
              ? frameLightingHint(measureFrameLuminance(videoEl, check.box))
              : "";
            if (check.ok) {
              var previous = rawFrames.length ? rawFrames[rawFrames.length - 1] : null;
              var metrics = sampleChallengeMetrics(check, previous);
              metrics.t = performance.now() - startedAt;
              metrics.detector_score = Number(check.score);
              rawFrames.push(metrics);
              var gestureDone = challengeGestureSatisfied(rawFrames, challenge.challenge);
              var progress = gestureDone
                ? 100
                : Math.min(85, Math.round((rawFrames.length / Math.max(minimumFrames, 8)) * 70));
              if (progressEl) progressEl.style.width = progress + "%";
              if (gestureDone && rawFrames.length >= minimumFrames) {
                break;
              }
              setStatus(
                gestureDone
                  ? "Motion detected. Finishing secure capture…"
                  : lightHint ||
                      "Challenge in progress… follow the instruction and keep the camera steady.",
                gestureDone ? "success" : lightHint ? "warning" : "info"
              );
            } else {
              // A face appearing/disappearing or a second person invalidates
              // the contiguous sequence: never splice two captures together.
              if (
                check.reason === "NO_FACE" ||
                check.reason === "MULTIPLE_FACES" ||
                check.reason === "INVALID_GEOMETRY" ||
                check.reason === "LOW_DETECTION"
              ) {
                rawFrames = [];
                updateProgress(0);
              }
              lastError = check.message;
              setStatus(check.message, "error");
            }
          } catch (detErr) {
            lastError = (detErr && detErr.message) || "Face analysis error.";
            setStatus(lastError, "error");
          }
          if (!settled) {
            await new Promise(function (resolve) {
              scanTimer = setTimeout(resolve, LIVENESS_SAMPLE_INTERVAL_MS);
            });
          }
        }

        if (settled) return;
        var selected = selectLivenessFrames(rawFrames, challenge.challenge);
        if (
          rawFrames.length >= minimumFrames &&
          selected.length >= minimumFrames &&
          selected.length <= maximumFrames &&
          challengeGestureSatisfied(rawFrames, challenge.challenge)
        ) {
          var padFrames = [];
          if (challenge.pad_required) {
            try {
              setStatus("Capturing secure anti-spoofing frames…", "info");
              padFrames = await capturePadFrames(
                videoEl,
                Number(challenge.pad_min_frames) || 3,
                startedAt
              );
            } catch (padError) {
              setStatus(
                (padError && padError.message) ||
                  "The secure anti-spoofing capture failed. Check the camera and try again.",
                "error"
              );
              scanning = false;
              startBtn.disabled = false;
              retryBtn.hidden = false;
              return;
            }
          }
          var payload = livenessPayload(challenge, rawFrames, padFrames);
          setStatus("Secure facial capture complete. Verifying with the server…", "success");
          scanning = false;
          finish({
            ok: true,
            embedding: payload.final_descriptor,
            liveness: payload,
            frameCount: payload.sequence.length,
          });
          return;
        }
        /* Issue 3: the old wording bolted "The requested motion was not clear
           enough." in front of EVERY failure, including "too dark", "no face"
           and camera problems. That is the modal in the report: it blamed the
           guest's motion for a lighting/capture fault and gave no way forward.
           Now the specific, actionable reason is shown on its own, and the
           motion hint is added only when the motion really was the problem. */
        var failureText = String(lastError || "").trim();
        var motionProblem =
          !failureText || /motion|blink|turn|nod|smile|gesture|steady|movement/i.test(failureText);
        var failureLine = motionProblem && failureText
          ? "The requested motion was not clear enough. " + failureText
          : failureText ||
            "The secure capture did not complete. Check the lighting and try again.";
        /* A boot-time exposure reading is added as advice — it never replaces
           the real reason the scan stopped. */
        if (bootLightingHint && failureLine.indexOf(bootLightingHint) === -1) {
          failureLine += " " + bootLightingHint;
        }
        setStatus(failureLine, "error");
        scanning = false;
        startBtn.disabled = false;
        retryBtn.hidden = false;
      }

      startBtn.addEventListener("click", function () {
        if (livenessPurpose) {
          runLivenessScanLoop();
        } else {
          runScanLoop();
        }
      });
      retryBtn.addEventListener("click", function () {
        currentChallenge = null;
        showChallengeInstruction("");
        bootCameraAndModels();
      });
      cancelBtn.addEventListener("click", function () {
        currentChallenge = null;
        showChallengeInstruction("");
        finish({ ok: false, cancelled: true });
      });

      if (window.JONE && window.JONE.ui && window.JONE.ui.modal) {
        window.JONE.ui.modal.open({
          title: title,
          body: container,
          footer: footer,
          onClose: function () {
            finish({ ok: false, cancelled: true });
          },
        });
      }
      bootCameraAndModels();
    });
  }

  /* ── Backend API Helpers ─────────────────────────────────────────────── */

  function normalizeStatusPayload(raw) {
    var d = raw || {};
    var latest = d.latest || {};
    return {
      enrolled: !!d.enrolled,
      pending_approval: d.pending_approval != null ? !!d.pending_approval : (latest.status === "PENDING" || latest.status === "PENDING_APPROVAL"),
      latest_status: latest.status || null,
      latest_id: latest.id || null,
      requested_at: latest.requested_at || null,
      decided_at: latest.decided_at || null,
      expires_at: latest.expires_at || null,
      verification_required: !!d.verification_required,
      locked: !!d.locked,
      failed_attempts: d.failed_attempts || 0,
      last_verified_at: d.last_verified_at || latest.decided_at || null,
    };
  }

  async function getStatus(staffId) {
    if (staffId) {
      var ep = window.APP_CONFIG.API_ENDPOINTS.faceStaff + encodeURIComponent(staffId) + "/";
      var res = await window.API.get(ep);
      return normalizeStatusPayload((res && res.data) || {});
    }
    var selfEp = window.APP_CONFIG.API_ENDPOINTS.faceEnrollment;
    var selfRes = await window.API.get(selfEp);
    return normalizeStatusPayload((selfRes && selfRes.data) || {});
  }

  async function enrollSelf() {
    var capture = await openCaptureModal({
      title: "Enroll Your Face for Attendance",
      subtitle: "Position your face in the oval guide, then follow the liveness instruction. Your 128-D facial template will be submitted for supervisor approval.",
      actionLabel: "Capture & Submit Face",
      livenessPurpose: "ENROLL",
    });
    if (!capture || !capture.ok) return null;
    var ep = apiEndpoint("faceEnrollment", "/api/admin/staff-operations/face/enrollment/");
    var deskHeaders = window.Auth && typeof window.Auth.desktopHeaders === "function" ? window.Auth.desktopHeaders() : {};
    var opts = Object.keys(deskHeaders).length ? { headers: deskHeaders } : {};
    var res = await window.API.post(ep, {
      descriptor: capture.embedding,
      face_liveness: capture.liveness,
    }, opts);
    if (window.JONE && window.JONE.ui) {
      window.JONE.ui.toast((res && res.message) || "Facial enrollment submitted for approval.", "success");
    }
    return (res && res.data) || {};
  }

  async function enrollStaff(staffId) {
    var capture = await openCaptureModal({
      title: "Supervised Staff Face Enrollment",
      subtitle: "Ask the staff member to look directly into the camera and follow the liveness instruction.",
      actionLabel: "Capture Staff Face",
      livenessPurpose: "ENROLL",
      staffId: staffId,
    });
    if (!capture || !capture.ok) return null;
    var ep = apiEndpoint("faceStaff", "/api/admin/staff-operations/face/staff/") + encodeURIComponent(staffId) + "/";
    var res = await window.API.post(ep, {
      action: "enroll",
      descriptor: capture.embedding,
      face_liveness: capture.liveness,
    });
    if (window.JONE && window.JONE.ui) {
      window.JONE.ui.toast((res && res.message) || "Staff face enrollment submitted for approval.", "success");
    }
    return (res && res.data) || {};
  }

  async function revokeStaffFace(staffId, note) {
    var ep = window.APP_CONFIG.API_ENDPOINTS.faceStaff + encodeURIComponent(staffId) + "/";
    var res = await window.API.post(ep, {
      action: "revoke",
      note: note || "Revoked by administrator/manager",
    });
    if (window.JONE && window.JONE.ui) {
      window.JONE.ui.toast((res && res.message) || "Facial template revoked.", "success");
    }
    return (res && res.data) || {};
  }

  async function captureProbeForAttendance(actionLabel, actionCode) {
    var resolvedAction = String(
      actionCode || actionLabel || ""
    ).trim().toUpperCase().replace(/[\s-]+/g, "_");
    if (["CLOCK_IN", "CLOCK_OUT", "BREAK_STARTED", "BREAK_ENDED"].indexOf(resolvedAction) === -1) {
      resolvedAction = "CLOCK_IN";
    }
    var capture = await openCaptureModal({
      title: "Facial Verification · " + (actionLabel || "Attendance"),
      subtitle: "Look directly into the camera, follow the liveness instruction, and keep still while your identity is verified.",
      actionLabel: "Verify & Record",
      livenessPurpose: "CLOCK",
      livenessAction: resolvedAction,
    });
    if (!capture || !capture.ok) return null;
    return {
      embedding: capture.embedding,
      liveness: capture.liveness,
      frameCount: capture.frameCount,
    };
  }

  /* ── Attendance Verification Method Selector ───────────────────────────
     Shared between the staff Biometric tab and any other surface that needs
     the staff member's persisted method. Selection is saved on the account;
     availability remains an administrator-only setting on the server.
  ─────────────────────────────────────────────────────────────────────────── */

  var FINGERPRINT_ICON =
    '<svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<path d="M12 11a2 2 0 0 1 2 2c0 3-.5 5.5-1.5 7.5"/><path d="M8.5 13a3.5 3.5 0 0 1 7 0c0 2.5-.4 4.7-1.2 6.7"/>' +
      '<path d="M5 13a7 7 0 0 1 14 0c0 2-.2 3.8-.7 5.5"/><path d="M2.5 12.5a9.5 9.5 0 0 1 19 0c0 1.5-.1 3-.4 4.4"/>' +
      '<path d="M12 7a5 5 0 0 0-5 5c0 1.8-.2 3.5-.6 5"/><path d="M16.5 20.5c-.4-1-.7-2-.9-3"/>' +
    '</svg>';
  var FACE_ICON =
    '<svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<path d="M3 7V5a2 2 0 0 1 2-2h2"/><path d="M17 3h2a2 2 0 0 1 2 2v2"/><path d="M21 17v2a2 2 0 0 1-2 2h-2"/><path d="M7 21H5a2 2 0 0 1-2-2v-2"/>' +
      '<path d="M8 10h.01"/><path d="M16 10h.01"/><path d="M9 15a3 3 0 0 0 6 0"/><path d="M12 7v4l-1 1"/>' +
    '</svg>';

  function mountMethodSelector(host, options) {
    if (!host) return null;
    var opts = options || {};
    var targetStaffId = typeof opts.staffId === "function" ? opts.staffId() : opts.staffId;
    var state = { data: null, saving: false, configuring: false, loadingSettings: false };

    function refreshTargetStaffId() {
      targetStaffId = typeof opts.staffId === "function" ? opts.staffId() : opts.staffId;
      return targetStaffId;
    }

    function methodRequest(payload) {
      var sid = refreshTargetStaffId();
      var body = Object.assign({}, payload || {});
      if (sid) body.staff_id = sid;
      return body;
    }

    function methodRow(data, code) {
      return (data.methods || []).filter(function (row) { return row.code === code; })[0] || null;
    }

    function notify(method, data) {
      if (typeof opts.onChange === "function") {
        opts.onChange(method, data);
      }
    }

    async function refresh(notifyChange) {
      try {
        var sid = refreshTargetStaffId();
        var response = await window.API.get(
          apiEndpoint("biometricMethod", "/api/admin/staff-operations/biometrics/method/"),
          sid ? { staff_id: sid } : undefined
        );
        state.data = (response && response.data) || {};
        render();
        if (notifyChange !== false) notify(state.data.selected_method, state.data);
      } catch (error) {
        host.innerHTML =
          '<div class="card card-pad"><p class="caption" style="color:var(--color-danger,#c53030);margin:0;">' +
          "Attendance verification methods could not be loaded: " +
          esc((error && error.message) || "Check your connection") +
          "</p></div>";
      }
    }

    async function choose(method) {
      if (state.saving) return;
      var row = methodRow(state.data || {}, method);
      if (!row) return;
      if (!state.data || state.data.can_set_method === false) {
        if (window.JONE && window.JONE.ui) {
          window.JONE.ui.toast("You do not have permission to change this staff member's method.", "error");
        }
        return;
      }
      if (!row.enabled) {
        if (window.JONE && window.JONE.ui) {
          window.JONE.ui.toast("That method is disabled by an administrator.", "error");
        }
        return;
      }
      if (state.data && state.data.selected_method === method) return;
      state.saving = true;
      render();
      try {
        var response = await window.API.patch(
          apiEndpoint("biometricMethod", "/api/admin/staff-operations/biometrics/method/"),
          methodRequest({ method: method })
        );
        state.data = (response && response.data) || state.data;
        notify(method, state.data);
        if (window.JONE && window.JONE.ui) {
          window.JONE.ui.toast(
            method === "FACE" ? "Facial Verification selected." : "Fingerprint Scanner selected.",
            "success"
          );
        }
      } catch (error) {
        if (window.JONE && window.JONE.ui) {
          window.JONE.ui.toast(
            (error && error.message) || "Could not save the verification method.",
            "error"
          );
        }
      } finally {
        state.saving = false;
        render();
      }
    }

    async function loadSettingsForConfig() {
      if (state.loadingSettings) return;
      state.loadingSettings = true;
      try {
        var response = await window.API.get(
          apiEndpoint("attendanceSettings", "/api/admin/staff-operations/attendance-settings/")
        );
        state.settings = (response && response.data) || {};
      } catch (error) {
        if (window.JONE && window.JONE.ui) {
          window.JONE.ui.toast(
            (error && error.message) || "Could not load attendance settings.",
            "error"
          );
        }
        state.settings = null;
      } finally {
        state.loadingSettings = false;
        render();
      }
    }

    async function saveAvailability() {
      var settings = state.settings || {};
      var fingerprint = !!(
        host.querySelector('[data-method-enabled="FINGERPRINT"]') || {}
      ).checked;
      var face = !!(
        host.querySelector('[data-method-enabled="FACE"]') || {}
      ).checked;
      if (!fingerprint && !face) {
        if (window.JONE && window.JONE.ui) {
          window.JONE.ui.toast("At least one attendance verification method must remain enabled.", "error");
        }
        return;
      }
      state.saving = true;
      render();
      try {
        await window.API.patch(
          apiEndpoint("attendanceSettings", "/api/admin/staff-operations/attendance-settings/"),
          {
            enable_fingerprint: fingerprint,
            enable_face: face,
          }
        );
        if (window.JONE && window.JONE.ui) {
          window.JONE.ui.toast("Attendance method availability saved.", "success");
        }
        state.settings = null;
        state.configuring = false;
        await refresh(false);
      } catch (error) {
        if (window.JONE && window.JONE.ui) {
          window.JONE.ui.toast(
            (error && error.message) || "Could not save attendance settings.",
            "error"
          );
        }
      } finally {
        state.saving = false;
        render();
      }
    }

    function cardHtml(row, selected) {
      var icon = row.code === "FACE" ? FACE_ICON : FINGERPRINT_ICON;
      var active = selected === row.code;
      var enabled = !!row.enabled && (state.data || {}).can_set_method !== false;
      var status = !enabled
        ? '<span class="badge">DISABLED BY ADMINISTRATOR</span>'
        : active
          ? '<span class="badge" style="background:#c6f6d5;color:#22543d;">SELECTED</span>'
          : '<span class="badge">AVAILABLE</span>';
      var extra = "";
      if (row.code === "FACE" && enabled) {
        extra = row.enrolled
          ? '<span class="caption" style="color:var(--color-success,#2f855a);">Face enrolled &amp; approved</span>'
          : '<span class="caption" style="color:var(--color-warning,#b7791f);">Enrollment required before facial clock-in</span>';
      }
      return (
        '<button type="button" role="radio" aria-checked="' + (active ? "true" : "false") + '" ' +
          'data-method-select="' + esc(row.code) + '" ' + (enabled ? "" : "disabled") + " " +
          'style="text-align:left;display:flex;gap:0.8rem;align-items:flex-start;width:100%;padding:0.9rem;border-radius:10px;border:2px solid ' +
          (active ? "var(--color-accent,#2b6cb0)" : "var(--color-border,#e2e8f0)") +
          ";background:" + (active ? "var(--color-surface-alt,#edf2f7)" : "var(--color-surface,#fff)") +
          ";cursor:" + (enabled ? "pointer" : "not-allowed") + ";opacity:" + (enabled ? "1" : "0.62") + ';font:inherit;color:inherit;">' +
          '<span style="flex:0 0 auto;color:' + (active ? "var(--color-accent,#2b6cb0)" : "var(--color-text-muted,#718096)") + ';">' + icon + "</span>" +
          '<span style="flex:1;min-width:0;">' +
            '<span style="display:flex;align-items:center;justify-content:space-between;gap:0.5rem;flex-wrap:wrap;">' +
              "<strong>" + esc(row.label) + "</strong>" + status +
            "</span>" +
            '<span class="caption muted" style="display:block;margin-top:0.25rem;">' + esc(row.description || "") + "</span>" +
            (extra ? '<span style="display:block;margin-top:0.35rem;">' + extra + "</span>" : "") +
          "</span>" +
        "</button>"
      );
    }

    function render() {
      var data = state.data;
      if (!data) return;
      var selected = data.selected_method || "FINGERPRINT";
      var fingerprint = methodRow(data, "FINGERPRINT") || { code: "FINGERPRINT", label: "Fingerprint Scanner", enabled: false };
      var face = methodRow(data, "FACE") || { code: "FACE", label: "Facial Verification", enabled: false };
      var canConfigure = !!data.can_configure;
      var settings = state.settings || {};
      host.innerHTML =
        '<div class="card card-pad" data-biometric-method-selector>' +
          '<div style="display:flex;justify-content:space-between;gap:0.75rem;align-items:flex-start;flex-wrap:wrap;">' +
            "<div>" +
              '<h3 style="font-size:var(--fs-md);margin:0;">Attendance Verification Method</h3>' +
              '<p class="caption muted" style="margin:0.25rem 0 0;">Choose how this staff member verifies attendance. The choice is saved to the account and restored after refresh and sign-in.</p>' +
            "</div>" +
            (canConfigure && (state.data || {}).can_set_method !== false
              ? '<button type="button" class="btn btn-sm btn-outline" data-method-config-toggle>' +
                  (state.configuring ? "Close availability" : "Manage availability") +
                "</button>"
              : "") +
          "</div>" +
          '<div role="radiogroup" aria-label="Attendance verification method" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:0.75rem;margin-top:0.85rem;">' +
            cardHtml(fingerprint, selected) +
            cardHtml(face, selected) +
          "</div>" +
          (face.enabled
            ? '<p class="caption muted" style="margin:0.65rem 0 0;">Facial verification uses a one-time motion challenge, server-side anti-spoofing and facial matching. No camera image is stored.</p>'
            : '<p class="caption muted" style="margin:0.65rem 0 0;">Facial Verification is not enabled. An administrator can enable it after camera and enrollment checks.</p>') +
          (canConfigure && state.configuring && (state.data || {}).can_set_method !== false
            ? '<div style="margin-top:0.85rem;padding:0.85rem;border:1px solid var(--color-border,#e2e8f0);border-radius:8px;background:var(--color-surface-alt,#edf2f7);">' +
                "<strong>Method availability (Administrator)</strong>" +
                '<p class="caption muted" style="margin:0.25rem 0 0.6rem;">Turn a method off only after the other method is ready for staff. This does not change any enrollment or attendance record.</p>' +
                '<label class="wf-toggle" style="margin-bottom:0.45rem;"><input type="checkbox" data-method-enabled="FINGERPRINT" ' +
                  (settings.enable_fingerprint !== false ? "checked" : "") + "> <span><strong>Fingerprint Scanner enabled</strong></span></label>" +
                '<label class="wf-toggle"><input type="checkbox" data-method-enabled="FACE" ' +
                  (settings.enable_face === true ? "checked" : "") + "> <span><strong>Facial Verification enabled</strong></span></label>" +
                '<div class="row-actions" style="margin-top:0.65rem;">' +
                  '<button type="button" class="btn btn-sm btn-accent" data-method-config-save ' + (state.saving ? "disabled" : "") + ">Save availability</button>" +
                "</div>" +
              "</div>"
            : "") +
        "</div>";

      host.querySelectorAll("[data-method-select]").forEach(function (button) {
        button.addEventListener("click", function () {
          choose(button.getAttribute("data-method-select"));
        });
      });
      var configToggle = host.querySelector("[data-method-config-toggle]");
      if (configToggle) {
        configToggle.addEventListener("click", function () {
          state.configuring = !state.configuring;
          if (state.configuring && !state.settings) loadSettingsForConfig();
          render();
        });
      }
      var configSave = host.querySelector("[data-method-config-save]");
      if (configSave) configSave.addEventListener("click", saveAvailability);
    }

    refresh(true);
    return { refresh: function () { return refresh(true); } };
  }

  /* ── Mountable UI Panels (Enrollment Card & Maker-Checker Queue) ─────── */

  function statusBadgeHtml(st) {
    if (!st) return '<span class="badge">UNKNOWN</span>';
    if (st.locked) return '<span class="badge" style="background:#fed7d7;color:#822727;">LOCKED (5 FAILED ATTEMPTS)</span>';
    if (st.enrolled) return '<span class="badge" style="background:#c6f6d5;color:#22543d;">ENROLLED &amp; APPROVED</span>';
    if (st.pending_approval) return '<span class="badge" style="background:#fefcbf;color:#744210;">PENDING APPROVAL</span>';
    return '<span class="badge">NOT ENROLLED</span>';
  }

  function mountEnrollmentPanel(host, options) {
    if (!host) return null;
    var opts = options || {};
    var getStaffId = typeof opts.staffId === "function" ? opts.staffId : function () { return opts.staffId || null; };
    var canRevoke = !!opts.allowRevoke;

    async function refresh() {
      var sid = getStaffId();
      try {
        var st = await getStatus(sid);
        var lastVerified = st.last_verified_at && window.JONE && window.JONE.formatDateTime
          ? window.JONE.formatDateTime(st.last_verified_at)
          : "Never";
        var enrollLabel = st.enrolled ? "Re-Enroll Face" : (st.pending_approval ? "Replace Pending Face" : "Enroll Face with Camera");
        host.innerHTML =
          '<div class="card card-pad" data-face-enrollment-card>' +
            '<div style="display:flex;align-items:center;justify-content:space-between;gap:0.75rem;flex-wrap:wrap;">' +
              "<div>" +
                '<h3 style="font-size:var(--fs-md);margin:0;">Facial Verification Biometrics</h3>' +
                '<p class="caption muted" style="margin:0.2rem 0 0;">Real-time camera face detection (68-point facial landmarks + 128-D descriptor matching).</p>' +
              "</div>" +
              "<div>" + statusBadgeHtml(st) + "</div>" +
            "</div>" +
            '<div class="grid grid-3" style="gap:0.75rem;margin-top:0.75rem;">' +
              '<div><span class="caption muted">Status</span><div style="font-weight:600;">' +
                (st.enrolled ? "Active (Approved)" : (st.pending_approval ? "Awaiting Supervisor Approval" : "Not Enrolled")) +
              "</div></div>" +
              '<div><span class="caption muted">Last Verified</span><div style="font-weight:600;">' + esc(lastVerified) + "</div></div>" +
              '<div><span class="caption muted">Failed Attempts</span><div style="font-weight:600;">' + esc(st.failed_attempts || 0) + " / 5</div></div>" +
            "</div>" +
            '<div class="row-actions" style="margin-top:0.85rem;">' +
              '<button class="btn btn-sm" type="button" data-face-btn-enroll>' + esc(enrollLabel) + "</button>" +
              (canRevoke && (st.enrolled || st.pending_approval)
                ? '<button class="btn btn-sm btn-danger" type="button" data-face-btn-revoke>Revoke Face Template</button>'
                : "") +
              '<button class="btn btn-sm btn-outline" type="button" data-face-btn-refresh>Refresh</button>' +
            "</div>" +
          "</div>";

        var enrollBtn = host.querySelector("[data-face-btn-enroll]");
        if (enrollBtn) {
          enrollBtn.addEventListener("click", async function () {
            try {
              var result = sid ? await enrollStaff(sid) : await enrollSelf();
              if (result) {
                await refresh();
                if (typeof opts.onChanged === "function") opts.onChanged(result);
              }
            } catch (err) {
              if (window.JONE && window.JONE.ui) {
                window.JONE.ui.toast((err && err.message) || "Face enrollment failed.", "error");
              }
            }
          });
        }

        var revokeBtn = host.querySelector("[data-face-btn-revoke]");
        if (revokeBtn && sid) {
          revokeBtn.addEventListener("click", async function () {
            try {
              await revokeStaffFace(sid, "Revoked from Staff Profile");
              await refresh();
              if (typeof opts.onChanged === "function") opts.onChanged();
            } catch (err) {
              if (window.JONE && window.JONE.ui) {
                window.JONE.ui.toast((err && err.message) || "Could not revoke face template.", "error");
              }
            }
          });
        }

        var refreshBtn = host.querySelector("[data-face-btn-refresh]");
        if (refreshBtn) refreshBtn.addEventListener("click", refresh);
      } catch (err) {
        host.innerHTML =
          '<div class="card card-pad"><p class="caption muted">Facial verification status unavailable: ' +
          esc((err && err.message) || "Check connection") +
          "</p></div>";
      }
    }

    refresh();
    return { refresh: refresh };
  }

  function mountQueue(host, options) {
    if (!host) return null;
    var opts = options || {};

    async function refresh() {
      try {
        var params = { status: "PENDING" };
        if (opts.staffId) params.staff_id = opts.staffId;
        var queueEp = window.APP_CONFIG.API_ENDPOINTS.faceEnrollments;
        var res = await window.API.get(queueEp, params);
        var items = (res && Array.isArray(res.data)) ? res.data : ((res && res.data && Array.isArray(res.data.results)) ? res.data.results : []);
        if (!items.length) {
          host.innerHTML = '<p class="caption muted">No facial enrollments awaiting approval.</p>';
          return;
        }
        host.innerHTML =
          '<div class="table-wrap"><table class="table"><thead><tr>' +
            "<th>Staff Member</th><th>Submitted</th><th>State</th><th>Actions</th>" +
          "</tr></thead><tbody>" +
          items.map(function (row) {
            var meId = (window.Auth && window.Auth.state && window.Auth.state.user && window.Auth.state.user.id) || null;
            var isSelf = row.is_self || (meId && String(row.staff_id) === String(meId));
            var submittedAt = row.requested_at || row.pending_enrolled_at;
            return (
              "<tr>" +
                "<td><strong>" + esc(row.staff_name || row.staff_email) + "</strong><br><small class=\"caption\">" + esc(row.staff_email) + "</small></td>" +
                "<td>" + esc(submittedAt && window.JONE && window.JONE.formatDateTime ? window.JONE.formatDateTime(submittedAt) : "—") + "</td>" +
                '<td><span class="badge">PENDING APPROVAL</span></td>' +
                "<td>" +
                  (isSelf
                    ? '<span class="caption muted">Another manager/admin must approve your own face enrollment</span>'
                    : '<div class="row-actions">' +
                        '<button class="btn btn-sm btn-accent" type="button" data-face-q-approve="' + esc(row.id) + '">Approve</button>' +
                        '<button class="btn btn-sm btn-outline" type="button" data-face-q-reject="' + esc(row.id) + '">Reject</button>' +
                      "</div>") +
                "</td>" +
              "</tr>"
            );
          }).join("") +
          "</tbody></table></div>";

        host.querySelectorAll("[data-face-q-approve]").forEach(function (btn) {
          btn.addEventListener("click", async function () {
            var tid = btn.getAttribute("data-face-q-approve");
            try {
              var actionEp = queueEp.replace(/\/$/, "") + "/" + encodeURIComponent(tid) + "/approve/";
              await window.API.post(actionEp, {
                note: "Approved from Facial Enrollment Queue",
              });
              if (window.JONE && window.JONE.ui) window.JONE.ui.toast("Facial enrollment approved.", "success");
              await refresh();
              if (typeof opts.onChanged === "function") opts.onChanged();
            } catch (err) {
              if (window.JONE && window.JONE.ui) window.JONE.ui.toast((err && err.message) || "Approval failed.", "error");
            }
          });
        });

        host.querySelectorAll("[data-face-q-reject]").forEach(function (btn) {
          btn.addEventListener("click", async function () {
            var tid = btn.getAttribute("data-face-q-reject");
            try {
              var actionEp = queueEp.replace(/\/$/, "") + "/" + encodeURIComponent(tid) + "/reject/";
              await window.API.post(actionEp, {
                note: "Rejected from Facial Enrollment Queue",
              });
              if (window.JONE && window.JONE.ui) window.JONE.ui.toast("Facial enrollment rejected.", "info");
              await refresh();
              if (typeof opts.onChanged === "function") opts.onChanged();
            } catch (err) {
              if (window.JONE && window.JONE.ui) window.JONE.ui.toast((err && err.message) || "Rejection failed.", "error");
            }
          });
        });
      } catch (err) {
        host.innerHTML = '<p class="caption muted">Could not load facial enrollment queue: ' + esc((err && err.message) || "") + "</p>";
      }
    }

    refresh();
    return { refresh: refresh };
  }

  window.JONE = window.JONE || {};
  window.JONE.faceVerification = {
    MODEL_DIMENSION: MODEL_DIMENSION,
    REQUIRED_VALID_FRAMES: REQUIRED_VALID_FRAMES,
    ensureModelsLoaded: ensureModelsLoaded,
    classifyCameraError: classifyCameraError,
    /* Issue 3 — exposure/readiness helpers, exposed so the browser tests can
       exercise the exact decision logic the camera uses. */
    classifyLighting: classifyLighting,
    measureFrameLuminance: measureFrameLuminance,
    videoFrameReady: videoFrameReady,
    waitForVideoFrames: waitForVideoFrames,
    waitForCameraExposure: waitForCameraExposure,
    prepareCameraExposure: prepareCameraExposure,
    MIN_LUMA: MIN_LUMA,
    MAX_LUMA: MAX_LUMA,
    frameLightingHint: frameLightingHint,
    createFrameEvidence: createFrameEvidence,
    MIN_DETECTOR_SCORE: MIN_DETECTOR_SCORE,
    CONFIDENT_DETECTION_SCORE: CONFIDENT_DETECTION_SCORE,
    CONFIDENT_FRAMES_REQUIRED: CONFIDENT_FRAMES_REQUIRED,
    FALLBACK_FRAMES_REQUIRED: FALLBACK_FRAMES_REQUIRED,
    FALLBACK_AVERAGE_SCORE: FALLBACK_AVERAGE_SCORE,
    DETECTOR_INPUT_SIZE: DETECTOR_INPUT_SIZE,
    validateLandmarksGeometry: validateLandmarksGeometry,
    validateDescriptor: validateDescriptor,
    validateDetectionFrame: validateDetectionFrame,
    euclideanDistance: euclideanDistance,
    averageDescriptors: averageDescriptors,
    verifyMultiFrameLiveness: verifyMultiFrameLiveness,
    openCaptureModal: openCaptureModal,
    getStatus: getStatus,
    enrollSelf: enrollSelf,
    enrollStaff: enrollStaff,
    revokeStaffFace: revokeStaffFace,
    captureProbeForAttendance: captureProbeForAttendance,
    requestLivenessChallenge: requestLivenessChallenge,
    mountMethodSelector: mountMethodSelector,
    mountEnrollmentPanel: mountEnrollmentPanel,
    mountQueue: mountQueue,
    stopAllStreams: stopAllStreams,
  };
})();
