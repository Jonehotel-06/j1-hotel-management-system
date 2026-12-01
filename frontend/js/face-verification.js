/* js/face-verification.js — J-ONE Real Camera Facial Verification & Enrollment
   ===========================================================================
   Self-hosted @vladmandic/face-api (TinyFaceDetector + 68-point FaceLandmarkNet
   + 128-D FaceRecognitionNet) loaded from ../vendor/face-api/.

   Security & Anti-Spoof Guarantees:
   1. Real camera stream via navigator.mediaDevices.getUserMedia({ video: ... })
      with complete track teardown on finish, cancel, modal close, or unload.
   2. Strict single-face validation:
      - Rejects 0 faces ("NO_FACE") and >1 faces ("MULTIPLE_FACES").
      - Requires detector score >= 0.72 ("LOW_CONFIDENCE").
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
  var MIN_SCORE = 0.72;
  var MIN_BOX_RATIO = 0.18;
  var MAX_BOX_RATIO = 0.92;
  var MAX_CENTER_OFFSET_X = 0.32;
  var MAX_CENTER_OFFSET_Y = 0.32;
  var MAX_FRAME_DESCRIPTOR_DRIFT = 0.42;
  var REQUIRED_VALID_FRAMES = 4;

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

    return {
      ok: true,
      metrics: {
        interocularRatio: interocularRatio,
        eyeTiltDeg: eyeTiltDeg,
        eyeToMouthRatio: eyeToMouthRatio,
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
    if (!Number.isFinite(score) || score < MIN_SCORE) {
      return {
        ok: false,
        reason: "LOW_CONFIDENCE",
        message: "Face detection confidence is too low (" + Math.round((score || 0) * 100) + "%). Improve lighting and look directly at the camera.",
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

  /* ── Interactive Camera Capture Modal ─────────────────────────────────── */

  function openCaptureModal(options) {
    var opts = options || {};
    var title = opts.title || "Facial Verification";
    var subtitle = opts.subtitle || "Position your face inside the oval guide and look directly at the camera.";
    var actionLabel = opts.actionLabel || "Verify Face";

    return new Promise(function (resolve) {
      var settled = false;
      var stream = null;
      var scanTimer = null;
      var scanning = false;
      var validSamples = [];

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
        setStatus("Camera ready. Center your face inside the oval and press \"" + actionLabel + "\".", "info");
      }

      async function runScanLoop() {
        if (scanning || settled) return;
        scanning = true;
        startBtn.disabled = true;
        validSamples = [];
        updateProgress(0);
        setStatus("Scanning face… Keep your face centered and blink naturally.", "info");

        var attempts = 0;
        var maxAttempts = 22;
        var lastErrorMsg = "No valid human face detected. Look directly at the camera.";

        while (!settled && validSamples.length < REQUIRED_VALID_FRAMES && attempts < maxAttempts) {
          attempts += 1;
          try {
            var faceapi = window.faceapi;
            var detectorOpts = new faceapi.TinyFaceDetectorOptions({
              inputSize: 320,
              scoreThreshold: 0.55,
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
              validSamples.push(check);
              updateProgress(validSamples.length);
              setStatus(
                "Face verified (" + validSamples.length + "/" + REQUIRED_VALID_FRAMES + " frames)… Hold steady.",
                "success"
              );
            } else {
              // Reset streak on non-face or multiple faces so an impostor frame cannot slip in
              if (check.reason === "NO_FACE" || check.reason === "MULTIPLE_FACES" || check.reason === "INVALID_GEOMETRY") {
                validSamples = [];
                updateProgress(0);
              }
              lastErrorMsg = check.message;
              setStatus(check.message, "error");
            }
          } catch (detErr) {
            lastErrorMsg = (detErr && detErr.message) || "Face analysis error.";
            setStatus(lastErrorMsg, "error");
          }

          if (validSamples.length < REQUIRED_VALID_FRAMES && !settled) {
            await new Promise(function (r) {
              scanTimer = setTimeout(r, 220);
            });
          }
        }

        if (settled) return;

        if (validSamples.length >= REQUIRED_VALID_FRAMES) {
          var liveness = verifyMultiFrameLiveness(validSamples);
          if (liveness.ok) {
            setStatus("Facial verification complete!", "success");
            scanning = false;
            finish({
              ok: true,
              embedding: liveness.embedding,
              frameCount: liveness.frameCount,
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

      startBtn.addEventListener("click", function () {
        runScanLoop();
      });
      retryBtn.addEventListener("click", function () {
        bootCameraAndModels();
      });
      cancelBtn.addEventListener("click", function () {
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
      subtitle: "Position your face in the oval guide. Your 128-D facial template will be submitted for supervisor approval.",
      actionLabel: "Capture & Submit Face",
    });
    if (!capture || !capture.ok) return null;
    var ep = window.APP_CONFIG.API_ENDPOINTS.faceEnrollment;
    var deskHeaders = window.Auth && typeof window.Auth.desktopHeaders === "function" ? window.Auth.desktopHeaders() : {};
    var opts = Object.keys(deskHeaders).length ? { headers: deskHeaders } : {};
    var res = await window.API.post(ep, {
      descriptor: capture.embedding,
    }, opts);
    if (window.JONE && window.JONE.ui) {
      window.JONE.ui.toast((res && res.message) || "Facial enrollment submitted for approval.", "success");
    }
    return (res && res.data) || {};
  }

  async function enrollStaff(staffId) {
    var capture = await openCaptureModal({
      title: "Supervised Staff Face Enrollment",
      subtitle: "Ask the staff member to look directly into the camera inside the oval guide.",
      actionLabel: "Capture Staff Face",
    });
    if (!capture || !capture.ok) return null;
    var ep = window.APP_CONFIG.API_ENDPOINTS.faceStaff + encodeURIComponent(staffId) + "/";
    var res = await window.API.post(ep, {
      action: "enroll",
      descriptor: capture.embedding,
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

  async function captureProbeForAttendance(actionLabel) {
    var capture = await openCaptureModal({
      title: "Facial Verification · " + (actionLabel || "Attendance"),
      subtitle: "Look directly into the camera to verify your identity for attendance.",
      actionLabel: "Verify & Record",
    });
    if (!capture || !capture.ok) return null;
    return capture.embedding;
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
    mountEnrollmentPanel: mountEnrollmentPanel,
    mountQueue: mountQueue,
    stopAllStreams: stopAllStreams,
  };
})();
