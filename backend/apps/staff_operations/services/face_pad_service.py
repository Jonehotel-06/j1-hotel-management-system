"""Server-side facial presentation-attack detection and face embeddings.

The browser never gets to assert "this is live" or "this is the same person".
It supplies short-lived camera frames; this module performs three independent
checks in memory:

* YuNet finds exactly one usable face in every submitted frame.
* MiniFASNetV2 estimates whether that face is a live presentation or a
  print/replay attack (the passive presentation-attack detector).
* SFace computes a 128-D embedding from an aligned face. Enrollment stores that
  embedding and verification compares a fresh embedding with it using the
  OpenCV-recommended L2 threshold.

No frame, crop, landmark image or other raw biometric sample is persisted.
Only the numeric SFace template and aggregate PAD score are retained, under
the same access controls and retention policy as the existing face template.
"""
from __future__ import annotations

import base64
import binascii
import math
import threading
from io import BytesIO
from pathlib import Path

from django.conf import settings


class FacePadError(Exception):
    """A camera frame failed the server-side PAD/embedding pipeline."""

    def __init__(self, code: str, message: str, *, unavailable: bool = False):
        super().__init__(message)
        self.code = str(code or "PAD_FAILED")[:48]
        self.message = str(message)
        self.unavailable = bool(unavailable)


_MODELS = None
_MODELS_LOCK = threading.Lock()


def model_directory() -> Path:
    configured = str(getattr(settings, "FACE_BIOMETRIC_MODEL_DIR", "") or "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parent.parent / "biometric_models"


def _setting_float(name: str, default: float) -> float:
    try:
        return float(getattr(settings, name, default))
    except (TypeError, ValueError):
        return float(default)


def _setting_int(name: str, default: int) -> int:
    try:
        return int(getattr(settings, name, default))
    except (TypeError, ValueError):
        return int(default)


def pad_required() -> bool:
    """Whether the current face policy requires image-based PAD.

    The switch exists so a deployment can complete camera calibration before
    making PAD mandatory. It defaults to on and only has an effect when
    facial verification itself is enabled.
    """
    return bool(getattr(settings, "FACE_PAD_REQUIRED", True))


def _load_models():
    global _MODELS
    if _MODELS is not None:
        return _MODELS
    with _MODELS_LOCK:
        if _MODELS is not None:
            return _MODELS
        try:
            import cv2  # noqa: F401
            import numpy  # noqa: F401
        except Exception as exc:  # pragma: no cover - depends on deployment image
            raise FacePadError(
                "PAD_UNAVAILABLE",
                "Facial presentation-attack detection is not installed on the server. "
                "Install the backend requirements and retry.",
                unavailable=True,
            ) from exc
        root = model_directory()
        detector_path = root / "face_detection_yunet_2023mar.onnx"
        recognizer_path = root / "face_recognition_sface_2021dec.onnx"
        pad_path = root / "minifasnet_v2.onnx"
        missing = [p.name for p in (detector_path, recognizer_path, pad_path) if not p.is_file()]
        if missing:
            raise FacePadError(
                "PAD_UNAVAILABLE",
                "Facial verification model files are missing on the server. "
                "Restore the bundled biometric_models directory and retry.",
                unavailable=True,
            )
        try:
            import cv2

            detector = cv2.FaceDetectorYN.create(
                str(detector_path), "", (320, 320),
                _setting_float("FACE_PAD_DETECTOR_SCORE", 0.65),
                0.3, 5000,
            )
            recognizer = cv2.FaceRecognizerSF.create(str(recognizer_path), "")
            pad_net = cv2.dnn.readNetFromONNX(str(pad_path))
        except Exception as exc:
            raise FacePadError(
                "PAD_UNAVAILABLE",
                "Facial verification models could not be loaded on the server. "
                "Check the server logs and the bundled model files.",
                unavailable=True,
            ) from exc
        _MODELS = {"cv2": cv2, "detector": detector, "recognizer": recognizer, "pad_net": pad_net}
        return _MODELS


def _decode_frame(value, *, index: int):
    """Decode one browser JPEG into a bounded BGR image without storing it."""
    models = _load_models()
    cv2 = models["cv2"]
    import numpy as np
    from PIL import Image, ImageOps

    if not isinstance(value, str) or not value:
        raise FacePadError("PAD_FRAME_INVALID", f"Camera frame {index + 1} is missing.")
    encoded = value
    if encoded.startswith("data:"):
        header, separator, encoded = encoded.partition(",")
        if not separator or "base64" not in header.lower():
            raise FacePadError("PAD_FRAME_INVALID", f"Camera frame {index + 1} is not valid base64 JPEG data.")
    max_bytes = _setting_int("FACE_PAD_MAX_FRAME_BYTES", 1_200_000)
    if len(encoded) > max_bytes * 2:
        raise FacePadError("PAD_FRAME_TOO_LARGE", f"Camera frame {index + 1} is too large.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise FacePadError("PAD_FRAME_INVALID", f"Camera frame {index + 1} could not be decoded.") from exc
    if not raw or len(raw) > max_bytes:
        raise FacePadError("PAD_FRAME_TOO_LARGE", f"Camera frame {index + 1} is too large.")
    max_edge = _setting_int("FACE_PAD_MAX_FRAME_EDGE", 960)
    max_pixels = _setting_int("FACE_PAD_MAX_FRAME_PIXELS", 1_500_000)
    try:
        with Image.open(BytesIO(raw)) as probe:
            probe.verify()
        with Image.open(BytesIO(raw)) as image:
            image = ImageOps.exif_transpose(image)
            if image.width < 96 or image.height < 96:
                raise FacePadError("PAD_FRAME_INVALID", f"Camera frame {index + 1} is too small.")
            if image.width > max_edge or image.height > max_edge or image.width * image.height > max_pixels:
                raise FacePadError("PAD_FRAME_INVALID", f"Camera frame {index + 1} dimensions are not supported.")
            rgb = image.convert("RGB")
            pixels = np.asarray(rgb)
    except FacePadError:
        raise
    except Exception as exc:
        raise FacePadError("PAD_FRAME_INVALID", f"Camera frame {index + 1} is not a readable image.") from exc
    if pixels.ndim != 3 or pixels.shape[2] != 3:
        raise FacePadError("PAD_FRAME_INVALID", f"Camera frame {index + 1} is not a colour image.")
    return cv2.cvtColor(pixels, cv2.COLOR_RGB2BGR)


def _detect_one(models, image, *, index: int):
    cv2 = models["cv2"]
    detector = models["detector"]
    height, width = image.shape[:2]
    detector.setInputSize((int(width), int(height)))
    try:
        _retval, faces = detector.detect(image)
    except Exception as exc:
        raise FacePadError(
            "PAD_UNAVAILABLE", "The facial detector could not process the camera frame.",
            unavailable=True,
        ) from exc
    count = 0 if faces is None else len(faces)
    if count == 0:
        raise FacePadError(
            "PAD_NO_FACE",
            "No face was found in the secure capture. Center your face in good light and try again.",
        )
    if count > 1:
        raise FacePadError(
            "PAD_MULTIPLE_FACES",
            "More than one face was visible in the secure capture. Only the staff member may be in frame.",
        )
    face = faces[0]
    if float(face[14]) < _setting_float("FACE_PAD_DETECTOR_SCORE", 0.65):
        raise FacePadError("PAD_LOW_CONFIDENCE", "The face in the secure capture was not clear enough.")
    if float(face[2]) < 64 or float(face[3]) < 64:
        raise FacePadError("PAD_FACE_TOO_SMALL", "Move closer to the camera and capture again.")
    return face


def _normalise(vector, np):
    values = np.asarray(vector, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(values))
    if values.size != 128 or not math.isfinite(norm) or norm < 1e-8:
        raise FacePadError("PAD_EMBEDDING_FAILED", "A valid facial embedding could not be computed.")
    return values / norm


def _sface_descriptor(models, image, face):
    import numpy as np

    recognizer = models["recognizer"]
    try:
        aligned = recognizer.alignCrop(image, face)
        feature = recognizer.feature(aligned)
    except Exception as exc:
        raise FacePadError(
            "PAD_EMBEDDING_FAILED", "The facial identity could not be measured from the capture.",
        ) from exc
    return _normalise(feature, np)


def _frontality(face) -> float:
    """Higher is more frontal; used only to choose the enrollment frame."""
    try:
        left_eye = (float(face[4]), float(face[5]))
        right_eye = (float(face[6]), float(face[7]))
        nose = (float(face[8]), float(face[9]))
        eye_distance = math.hypot(right_eye[0] - left_eye[0], right_eye[1] - left_eye[1])
        if eye_distance < 1.0:
            return -999.0
        roll = abs(math.atan2(right_eye[1] - left_eye[1], right_eye[0] - left_eye[0]))
        yaw = abs(nose[0] - (left_eye[0] + right_eye[0]) / 2.0) / eye_distance
        return -(yaw + roll)
    except Exception:
        return -999.0


def _expanded_crop(image, face, *, scale: float = 2.7):
    """MiniFASNet's documented scale-2.7 context crop, clipped to the image."""
    import numpy as np

    height, width = image.shape[:2]
    x, y, box_w, box_h = [float(v) for v in face[:4]]
    if box_w <= 1 or box_h <= 1:
        raise FacePadError("PAD_FRAME_INVALID", "The detected face region was invalid.")
    scale = min((height - 1) / box_h, (width - 1) / box_w, float(scale))
    new_w = box_w * scale
    new_h = box_h * scale
    center_x = box_w / 2.0 + x
    center_y = box_h / 2.0 + y
    left = center_x - new_w / 2.0
    top = center_y - new_h / 2.0
    right = center_x + new_w / 2.0
    bottom = center_y + new_h / 2.0
    if left < 0:
        right -= left
        left = 0
    if top < 0:
        bottom -= top
        top = 0
    if right > width - 1:
        left -= right - width + 1
        right = width - 1
    if bottom > height - 1:
        top -= bottom - height + 1
        bottom = height - 1
    left_i, top_i = max(0, int(left)), max(0, int(top))
    right_i, bottom_i = min(width - 1, int(right)), min(height - 1, int(bottom))
    if right_i <= left_i or bottom_i <= top_i:
        raise FacePadError("PAD_FRAME_INVALID", "The facial context crop was empty.")
    crop = image[top_i:bottom_i + 1, left_i:right_i + 1]
    if crop.size == 0:
        raise FacePadError("PAD_FRAME_INVALID", "The facial context crop was empty.")
    return np.ascontiguousarray(crop)


def _antispoof_score(models, image, face) -> float:
    """Return MiniFASNetV2's probability that this is a LIVE presentation.

    The bundled ONNX graph is the official MiniFASNetV2 2.7/80x80 model. Its
    input is BGR float pixels in [0, 255] (the graph performs the scaling), and
    class index 1 is the upstream ``RealFace`` class.
    """
    import numpy as np

    cv2 = models["cv2"]
    crop = _expanded_crop(image, face, scale=2.7)
    crop = cv2.resize(crop, (80, 80), interpolation=cv2.INTER_LINEAR)
    blob = cv2.dnn.blobFromImage(
        crop.astype(np.float32), scalefactor=1.0, size=(80, 80),
        mean=(0, 0, 0), swapRB=False, crop=False,
    )
    try:
        models["pad_net"].setInput(blob)
        logits = np.asarray(models["pad_net"].forward()).reshape(-1)
    except Exception as exc:
        raise FacePadError(
            "PAD_UNAVAILABLE", "The presentation-attack detector could not process the capture.",
            unavailable=True,
        ) from exc
    if logits.size != 3 or not np.all(np.isfinite(logits)):
        raise FacePadError("PAD_UNAVAILABLE", "The presentation-attack detector returned an invalid result.", unavailable=True)
    shifted = logits - np.max(logits)
    probabilities = np.exp(shifted) / np.sum(np.exp(shifted))
    return float(probabilities[1])


def analyse_capture(frames) -> dict:
    """Validate PAD frames and return server-derived liveness/identity facts.

    ``frames`` is a list of ``{"t": milliseconds, "image": base64 JPEG}``.
    The caller (the liveness challenge service) has already checked nonce,
    staff binding, action, gesture and timing. This function deliberately has
    no database access and writes no files.
    """
    if not isinstance(frames, (list, tuple)):
        raise FacePadError("PAD_REQUIRED", "A secure camera capture is required.")
    minimum = max(2, _setting_int("FACE_PAD_MIN_FRAMES", 3))
    maximum = max(minimum, _setting_int("FACE_PAD_MAX_FRAMES", 8))
    if not minimum <= len(frames) <= maximum:
        raise FacePadError(
            "PAD_FRAME_COUNT",
            f"Capture between {minimum} and {maximum} secure camera frames.",
        )
    models = _load_models()
    import numpy as np

    scores = []
    descriptors = []
    frontalities = []
    previous_t = None
    for index, frame in enumerate(frames):
        if not isinstance(frame, dict):
            raise FacePadError("PAD_FRAME_INVALID", f"Camera frame {index + 1} is invalid.")
        try:
            timestamp = float(frame.get("t", 0))
        except (TypeError, ValueError) as exc:
            raise FacePadError("PAD_FRAME_INVALID", f"Camera frame {index + 1} has no valid timestamp.") from exc
        if not math.isfinite(timestamp) or timestamp < 0:
            raise FacePadError("PAD_FRAME_INVALID", f"Camera frame {index + 1} has no valid timestamp.")
        if previous_t is not None and timestamp <= previous_t:
            raise FacePadError("PAD_FRAME_INVALID", "Secure camera frames must be in time order.")
        previous_t = timestamp
        image = _decode_frame(frame.get("image"), index=index)
        face = _detect_one(models, image, index=index)
        scores.append(_antispoof_score(models, image, face))
        descriptors.append(_sface_descriptor(models, image, face))
        frontalities.append(_frontality(face))

    # A sequence that changes identity midway must not contribute frames from
    # two different people. The thresholds are deliberately permissive enough
    # for a blink/turn/nod, but reject a different face.
    reference = descriptors[0]
    identity_floor = _setting_float("FACE_PAD_FRAME_IDENTITY_MIN_COSINE", 0.30)
    for index, descriptor in enumerate(descriptors[1:], start=1):
        similarity = float(np.dot(reference, descriptor))
        if similarity < identity_floor:
            raise FacePadError(
                "PAD_IDENTITY_CHANGED",
                f"The face changed during the secure capture (frame {index + 1}). "
                "Keep the same staff member in front of the camera.",
            )

    ordered = sorted(scores)
    middle = len(ordered) // 2
    median = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2.0
    floor = _setting_float("FACE_PAD_FRAME_FLOOR", 0.35)
    required_score = _setting_float("FACE_PAD_MIN_SCORE", 0.60)
    passing = sum(1 for score in scores if score >= floor)
    needed = max(1, int(math.ceil(len(scores) * 0.75)))
    if median < required_score or passing < needed:
        raise FacePadError(
            "PAD_SPOOF",
            "The camera presentation did not pass the anti-spoofing check. "
            "Use a live face in front of the camera, not a photo or screen.",
        )
    best_index = max(range(len(descriptors)), key=lambda i: (frontalities[i], scores[i]))
    descriptor = descriptors[best_index]
    return {
        "verified": True,
        "method": "MINIFASNET_V2",
        "score": round(float(median), 6),
        "frame_scores": [round(float(score), 6) for score in scores],
        "frame_count": len(scores),
        "sface_descriptor": [round(float(value), 8) for value in descriptor],
        "identity_frame": best_index,
    }
