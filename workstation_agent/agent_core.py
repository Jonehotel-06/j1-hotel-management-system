"""Device state machine and signed protocol client for the J-ONE Reader Agent.

The agent never reports a reader as ready because a Python process exists or a
USB device is present. Readiness requires the vendor SDK to load, initialise,
enumerate, open, and report a capture-ready DigitalPersona 4500. Capture,
feature extraction, and matching are performed by the vendor SDK; the backend
still makes the final attendance/enrolment decision.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone as dt_timezone
from typing import Any, Callable, Protocol

STATE_NOT_PROVISIONED = "not_provisioned"
STATE_SDK_UNAVAILABLE = "sdk_unavailable"
STATE_SDK_INCOMPATIBLE = "sdk_incompatible"
STATE_DRIVER_MODE_MISMATCH = "driver_mode_mismatch"
STATE_SERVICE_UNAVAILABLE = "service_unavailable"
STATE_NOT_CONNECTED = "not_connected"
STATE_INITIALIZING = "initializing"
STATE_READY = "ready"
STATE_BUSY = "busy"
STATE_ERROR = "error"

CAPTURE_STATE_IDLE = "idle"
CAPTURE_STATE_WAITING_FINGER = "waiting_finger"
CAPTURE_STATE_FINGER_DETECTED = "finger_detected"
CAPTURE_STATE_CAPTURING = "capturing"
CAPTURE_STATE_PROCESSING = "processing"
CAPTURE_STATE_CAPTURED = "captured"
CAPTURE_STATE_MATCHED = "matched"
CAPTURE_STATE_NOT_MATCHED = "not_matched"
CAPTURE_STATE_TIMEOUT = "capture_timeout"
CAPTURE_STATE_FAILED = "failed"

CAPTURE_BUDGET_SECONDS = 20
ENROLL_IMPRESSIONS = 4
MAX_ENROLL_IMPRESSIONS = 6
GALLERY_SYNC_TTL_SECONDS = 15
AGENT_VERSION = "1.2.0"

FINGER_POSITIONS: dict[str, int] = {
    "UNKNOWN": 0, "RIGHT_THUMB": 1, "RIGHT_INDEX": 2, "RIGHT_MIDDLE": 3,
    "RIGHT_RING": 4, "RIGHT_LITTLE": 5, "LEFT_THUMB": 6, "LEFT_INDEX": 7,
    "LEFT_MIDDLE": 8, "LEFT_RING": 9, "LEFT_LITTLE": 10,
}


class AgentError(Exception):
    def __init__(self, code: str, message: str, *, status: str = STATE_ERROR, retry: bool = True):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retry = retry


class NetworkError(AgentError):
    def __init__(self, message: str):
        super().__init__("NETWORK_UNAVAILABLE", message, status="offline")


class SdkLike(Protocol):  # pragma: no cover
    report: Any
    def load(self): ...
    def initialize(self): ...
    def open(self, device): ...
    def close(self): ...
    def query_devices(self): ...
    def capture(self, timeout_ms: int = ...): ...
    def fmd_from_capture(self, capture, finger_position: int = ...): ...
    def identify(self, probe_fmd, gallery, *, threshold: int, max_candidates: int = ...): ...
    def enrollment_fmd(self, fmds): ...


class HttpClient:
    """HTTPS JSON to the J-ONE API. No localhost server or inbound port."""

    def __init__(self, api_base: str, *, timeout: int = 20, logger: logging.Logger | None = None):
        self.api_base = str(api_base or "").rstrip("/")
        self.timeout = timeout
        self.logger = logger or logging.getLogger("jone.reader.agent")
        if not self.api_base.startswith("https://") and not self.api_base.startswith("http://localhost"):
            raise AgentError("API_BASE_INSECURE",
                             "The J-ONE API address must be HTTPS; refusing to send signed reader requests to "
                             f"{self.api_base or '(empty)'}.", retry=False)

    def post_json(self, path: str, body: bytes, headers: dict[str, str]) -> tuple[int, dict]:
        url = self.api_base + path
        request = urllib.request.Request(url, data=body, method="POST")
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json")
        request.add_header("User-Agent", f"JONE-ReaderAgent/{AGENT_VERSION}")
        for key, value in headers.items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
                return response.status, _json(raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read() if hasattr(exc, "read") else b""
            return exc.code, _json(raw)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise NetworkError("The J-ONE server could not be reached from this computer. Check the internet connection "
                               f"and try again ({getattr(exc, 'reason', exc)}).")


def _json(raw: bytes) -> dict:
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {"data": data}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"message": "The server response could not be read."}


class ReaderAgentCore:
    def __init__(self, *, store, sdk_factory: Callable[[], SdkLike],
                 http_factory: Callable[[str], HttpClient] | None = None,
                 logger: logging.Logger | None = None, clock: Callable[[], float] = time.time):
        self.store = store
        self._sdk_factory = sdk_factory
        self._http_factory = http_factory or (lambda base: HttpClient(base, logger=self.logger))
        self.logger = logger or logging.getLogger("jone.reader.agent")
        self.clock = clock
        self._sdk: SdkLike | None = None
        self._state = STATE_NOT_CONNECTED
        self._detail = ""
        self._capture_state = CAPTURE_STATE_IDLE
        self._device = None
        self._cached_gallery: dict | None = None
        self._gallery_synced_at: float = 0.0
        self._server_gallery_etag: str = ""
        self._server_match_threshold: int | None = None
        self._operation_active = False
        self._last_sdk_error_code = ""
        # Additive server capability. Older servers simply omit it; the agent
        # then keeps the original request set instead of inventing a new API.
        self._session_progress_enabled = False

    @property
    def config(self) -> dict:
        return self.store.load_config()

    def is_provisioned(self) -> bool:
        return self.store.is_provisioned()

    def provision(self, *, reference: str, signing_key: str, api_base: str, workstation_reference: str = "") -> dict:
        config = dict(self.store.load_config())
        config.update({"reference": str(reference), "signing_key": str(signing_key),
                       "api_base": str(api_base).rstrip("/"),
                       "workstation_reference": str(workstation_reference or "")})
        self.store.save_config(config)
        self._cached_gallery = None
        self._gallery_synced_at = 0.0
        self._server_gallery_etag = ""
        self.logger.info("Provisioned as %s for %s", config["reference"], config["api_base"])
        return config

    def _sdk_or_none(self) -> SdkLike | None:
        if self._sdk is None:
            try:
                self._sdk = self._sdk_factory()
                self._sdk.load()
            except Exception as exc:
                self._sdk = None
                self._last_sdk_error_code = getattr(exc, "code", "SDK_UNAVAILABLE")
                self._set_state(_state_from_sdk_error(exc), getattr(exc, "message", str(exc)))
                self.logger.warning("SDK load failed: %s", getattr(exc, "message", exc))
                return None
        return self._sdk

    def _set_state(self, state: str, detail: str, capture_state: str | None = None) -> None:
        self._state = state
        self._detail = detail
        if capture_state is not None:
            self._capture_state = capture_state

    def _report(self, sdk: SdkLike | None) -> Any:
        return getattr(sdk, "report", None)

    def _reader_ready(self, report: Any) -> bool:
        if report is None:
            return False
        if hasattr(report, "reader_ready"):
            return bool(report.reader_ready)
        # Injected test doubles may predate the explicit readiness field. The
        # real DpSdk always supplies reader_ready; never use this fallback for it.
        return bool(getattr(report, "devices", []))

    def _state_from_report(self, report: Any) -> tuple[str, str]:
        if report is None:
            return STATE_INITIALIZING, "Starting the fingerprint reader…"
        if self._reader_ready(report):
            return STATE_READY, getattr(report, "detail", "") or "Reader ready for fingerprint acquisition."
        if not getattr(report, "sdk_available", False):
            code = self._last_sdk_error_code
            if code == "SDK_INCOMPATIBLE":
                return STATE_SDK_INCOMPATIBLE, getattr(report, "detail", "") or "The SDK runtime is incompatible."
            return STATE_SDK_UNAVAILABLE, getattr(report, "detail", "") or "The DigitalPersona SDK runtime is missing."
        if getattr(report, "driver_mode", "") == "WBF":
            return STATE_DRIVER_MODE_MISMATCH, getattr(report, "detail", "") or "The reader is using a WBF/Windows Hello driver."
        init_rc = getattr(report, "init_rc", None)
        if init_rc not in (None, 0):
            return STATE_SERVICE_UNAVAILABLE, getattr(report, "detail", "") or "The DigitalPersona device interface did not initialise."
        if not getattr(report, "usb_present", False) and not getattr(report, "devices", []):
            return STATE_NOT_CONNECTED, getattr(report, "detail", "") or "No fingerprint reader is connected."
        if getattr(report, "device_status", None) == 1:
            return STATE_BUSY, getattr(report, "detail", "") or "The reader is busy with another operation."
        if getattr(report, "usb_present", False) and not getattr(report, "devices", []):
            return STATE_DRIVER_MODE_MISMATCH, getattr(report, "detail", "") or "The reader is plugged in but the SDK cannot use it."
        return STATE_ERROR, getattr(report, "detail", "") or "The reader is not ready."

    def device_state(self) -> dict:
        if not self.is_provisioned():
            self._set_state(STATE_NOT_PROVISIONED, "This computer is not set up for fingerprint capture yet.")
        else:
            sdk = self._sdk_or_none()
            if sdk is not None:
                if self._state != STATE_BUSY and hasattr(sdk, "refresh_status"):
                    try:
                        sdk.refresh_status()
                    except Exception as exc:
                        self.logger.debug("Reader status refresh failed: %s", exc)
                report = self._report(sdk)
                devices = getattr(report, "devices", []) if report is not None else []
                if devices:
                    self._device = devices[0]
                else:
                    if self._device is not None:
                        try:
                            sdk.close()
                        except Exception:
                            pass
                        self._device = None
                if self._state != STATE_BUSY:
                    state, detail = self._state_from_report(report)
                    self._set_state(state, detail)
        report = self._report(self._sdk)
        sdk_report = report.as_dict() if report is not None and callable(getattr(report, "as_dict", None)) else {}
        return {
            "device_status": self._state,
            "detail": self._detail,
            "device_serial": getattr(self._device, "serial", "") if self._device is not None else "",
            "model": getattr(self._device, "product", "") if self._device is not None else "",
            "firmware": getattr(self._device, "firmware", "") if self._device is not None else "",
            "driver_mode": sdk_report.get("driver_mode", "UNKNOWN"),
            "sdk_available": bool(sdk_report.get("sdk_available")),
            "sdk_version": sdk_report.get("sdk_version", ""),
            "busy": self._state == STATE_BUSY,
            "capture_state": self._capture_state,
            "reader_ready": bool(sdk_report.get("reader_ready", self._state == STATE_READY)),
            "reader_initialized": bool(sdk_report.get("reader_initialized", False)),
            "reader_open": bool(sdk_report.get("reader_open", False)),
            "usb_present": bool(sdk_report.get("usb_present", False)),
            "diagnostics": sdk_report,
        }

    def ensure_ready(self) -> SdkLike:
        sdk = self._sdk_or_none()
        if sdk is None:
            raise self._last_sdk_error()
        report = self._report(sdk)
        if hasattr(sdk, "refresh_status"):
            try:
                report = sdk.refresh_status()
            except Exception as exc:
                raise AgentError(getattr(exc, "code", "DEVICE_ERROR"), getattr(exc, "message", str(exc)),
                                 status=getattr(exc, "status", STATE_ERROR))
        if not self._reader_ready(report):
            state, detail = self._state_from_report(report)
            self._set_state(state, detail)
            raise AgentError(_error_code_for_state(state), detail, status=state,
                             retry=state not in {STATE_SDK_UNAVAILABLE, STATE_SDK_INCOMPATIBLE, STATE_NOT_PROVISIONED})
        devices = getattr(report, "devices", [])
        if devices:
            self._device = devices[0]
        self._set_state(STATE_READY, getattr(report, "detail", "") or "Fingerprint reader ready.", CAPTURE_STATE_IDLE)
        return sdk

    def _last_sdk_error(self) -> AgentError:
        return AgentError(self._last_sdk_error_code or self._state.upper(),
                          self._detail or "The fingerprint reader is not available.",
                          status=self._state, retry=False)

    def _reset_sdk(self) -> None:
        if self._sdk is not None:
            try:
                if hasattr(self._sdk, "shutdown"):
                    self._sdk.shutdown()
                else:
                    self._sdk.close()
            except Exception:
                pass
        self._sdk = None
        self._device = None

    def _sign_headers(self, kind: str, body: bytes, config: dict) -> tuple[dict, str]:
        nonce = secrets.token_hex(16)
        timestamp = str(int(self.clock()))
        message = "\n".join(["jone-reader-agent-v1", config["reference"], nonce, timestamp, kind,
                             hashlib.sha256(body or b"").hexdigest()]).encode("utf-8")
        signature = hmac.new(bytes.fromhex(config["signing_key"]), message, hashlib.sha256).hexdigest()
        headers = {"X-JONE-Agent-Reference": config["reference"], "X-JONE-Agent-Nonce": nonce,
                   "X-JONE-Agent-Timestamp": timestamp, "X-JONE-Agent-Kind": kind,
                   "X-JONE-Agent-Signature": signature}
        return headers, nonce

    def call(self, kind: str, path: str, payload: dict) -> dict:
        config = self.config
        if not (config.get("reference") and config.get("signing_key")):
            raise AgentError("AGENT_NOT_PROVISIONED",
                             "This computer is not set up for fingerprint capture yet. Open the J-ONE dashboard and "
                             "press 'Set up fingerprint reader on this computer'.",
                             status=STATE_NOT_PROVISIONED, retry=False)
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        headers, nonce = self._sign_headers(kind, body, config)
        client = self._http_factory(config["api_base"])
        status, data = client.post_json(path, body, headers)
        if 200 <= status < 300 and data.get("success", True):
            self.logger.info("%s ok (nonce %s)", kind, nonce[:8])
            return data.get("data", data)
        code = str(data.get("code") or f"HTTP_{status}")
        message = str(data.get("message") or "The J-ONE server refused the reader request.")
        self.logger.warning("%s refused: %s %s", kind, code, message)
        raise AgentError(code, message, status="error", retry=code not in {
            "AGENT_UNKNOWN", "AGENT_SIGNATURE_INVALID", "AGENT_NOT_PROVISIONED", "AGENT_TIMESTAMP_STALE"})

    def heartbeat(self) -> dict:
        state = self.device_state()
        state.update({"agent_version": AGENT_VERSION, "python": _python_version(), "hostname": _hostname()})
        data = self.call("HEARTBEAT", "/api/admin/staff-operations/reader-agent/agent/heartbeat/", {"state": state})
        if isinstance(data, dict):
            if data.get("gallery_etag"):
                self._server_gallery_etag = str(data["gallery_etag"])
            if data.get("match_threshold"):
                try:
                    self._server_match_threshold = int(data["match_threshold"])
                except (TypeError, ValueError):
                    pass
            self._session_progress_enabled = bool(data.get("session_progress", False))
        return data

    def _progress(self, session_token: str, operation: str, state: str, detail: str,
                  step: int = 0, total_steps: int = 0) -> None:
        if not session_token or not self.is_provisioned() or not self._session_progress_enabled:
            return
        payload = {"session_token": session_token, "operation": operation, "state": state,
                   "detail": detail[:300], "step": int(step), "total_steps": int(total_steps)}
        try:
            self.call("SESSION_PROGRESS", "/api/admin/staff-operations/reader-agent/agent/session-progress/", payload)
        except Exception as exc:
            self.logger.debug("Progress report skipped: %s", exc)

    def report_session_failure(self, *, session_token: str, code: str, message: str) -> dict | None:
        if not session_token or not self.is_provisioned():
            return None
        payload = {"session_token": str(session_token), "error_code": str(code or "AGENT_ERROR")[:64],
                   "error_message": str(message or "Fingerprint action failed.")[:500],
                   "device_state": self.device_state()}
        try:
            return self.call("SESSION_FAIL", "/api/admin/staff-operations/reader-agent/agent/session-fail/", payload)
        except Exception as exc:
            self.logger.debug("Could not report session failure: %s", exc)
            return None

    def sync_gallery(self, *, force: bool = False) -> dict:
        cached = self._cached_gallery or self.store.load_gallery()
        now = self.clock()
        etag_matches = (not self._server_gallery_etag) or (cached.get("etag") == self._server_gallery_etag)
        if not force and cached.get("templates") and etag_matches and (now - self._gallery_synced_at) < GALLERY_SYNC_TTL_SECONDS:
            self._cached_gallery = cached
            return cached
        payload = {"etag": cached.get("etag", "")} if cached.get("etag") and cached.get("templates") and not force else {}
        data = self.call("GALLERY", "/api/admin/staff-operations/reader-agent/agent/gallery/", payload)
        if data.get("unchanged") and cached.get("templates"):
            self._gallery_synced_at = self.clock()
            self._server_gallery_etag = str(data.get("etag") or cached.get("etag") or "")
            self._cached_gallery = cached
            return cached
        gallery = {"etag": data.get("etag", ""), "templates": data.get("templates", [])}
        self.store.save_gallery(gallery)
        self._cached_gallery = gallery
        self._gallery_synced_at = self.clock()
        self._server_gallery_etag = str(gallery["etag"] or "")
        self.logger.info("Gallery synced: %d enrolled template(s)", len(gallery["templates"]))
        return gallery

    def _capture_fmd(self, sdk: SdkLike, *, finger_position: int = 2, budget: int = CAPTURE_BUDGET_SECONDS,
                     session_token: str = "", operation: str = "", step: int = 0, total_steps: int = 0):
        deadline = self.clock() + budget
        last_error: Exception | None = None
        self._set_state(STATE_BUSY, "Reading fingerprint…", CAPTURE_STATE_WAITING_FINGER)
        self._progress(session_token, operation, CAPTURE_STATE_WAITING_FINGER,
                       "Place the finger flat on the sensor and hold it still.", step, total_steps)
        while self.clock() < deadline:
            remaining_ms = int(min(8000, max(1000, (deadline - self.clock()) * 1000)))
            try:
                def phase(name: str) -> None:
                    detail = {
                        CAPTURE_STATE_WAITING_FINGER: "Waiting for a finger on the sensor.",
                        CAPTURE_STATE_FINGER_DETECTED: "Finger detected. Hold it still.",
                        CAPTURE_STATE_CAPTURING: "Capturing the fingerprint image.",
                        CAPTURE_STATE_CAPTURED: "Fingerprint image captured.",
                    }.get(name, "Reading fingerprint…")
                    self._set_state(STATE_BUSY, detail, name)
                    self._progress(session_token, operation, name, detail, step, total_steps)
                if getattr(sdk, "accepts_phase_callback", False):
                    capture = sdk.capture(timeout_ms=remaining_ms, on_phase=phase)
                else:
                    capture = sdk.capture(timeout_ms=remaining_ms)
                self._set_state(STATE_BUSY, "Processing fingerprint…", CAPTURE_STATE_PROCESSING)
                self._progress(session_token, operation, CAPTURE_STATE_PROCESSING,
                               "Extracting fingerprint features.", step, total_steps)
                return sdk.fmd_from_capture(capture, finger_position)
            except AgentError:
                raise
            except Exception as exc:
                last_error = exc
                status = getattr(exc, "status", "")
                code = getattr(exc, "code", "CAPTURE_FAILED")
                if status == "capture_quality":
                    self._progress(session_token, operation, CAPTURE_STATE_FAILED,
                                   getattr(exc, "message", "Fingerprint quality was rejected."), step, total_steps)
                    continue
                if status == "capture_timeout":
                    self._set_state(STATE_READY, "Capture timed out.", CAPTURE_STATE_TIMEOUT)
                    self._progress(session_token, operation, CAPTURE_STATE_TIMEOUT,
                                   "No usable fingerprint was read in time.", step, total_steps)
                    raise AgentError("CAPTURE_TIMEOUT", getattr(exc, "message", "No usable fingerprint was read in time."),
                                     status="capture_timeout")
                if status == STATE_NOT_CONNECTED or code == "READER_GONE":
                    self._reset_sdk()
                    self._set_state(STATE_NOT_CONNECTED, "The reader was disconnected during the read.", CAPTURE_STATE_FAILED)
                    raise AgentError("READER_DISCONNECTED", "The fingerprint reader was disconnected during the read.",
                                     status=STATE_NOT_CONNECTED)
                if status == "busy":
                    raise AgentError("READER_BUSY", getattr(exc, "message", "The reader is busy."), status="busy")
                raise AgentError(code, getattr(exc, "message", str(exc)), status=status or STATE_ERROR,
                                 retry=bool(getattr(exc, "retry", True)))
        self._set_state(STATE_READY, "Capture timed out.", CAPTURE_STATE_TIMEOUT)
        raise AgentError("CAPTURE_TIMEOUT", getattr(last_error, "message", "") or "No usable fingerprint was read in time.",
                         status="capture_timeout")

    def _wait_for_finger_lift(self, sdk: SdkLike, *, max_wait: float = 3.0,
                              session_token: str = "", operation: str = "", step: int = 0, total_steps: int = 0) -> None:
        status_fn = getattr(sdk, "status", None)
        if not callable(status_fn):
            return
        deadline = self.clock() + max_wait
        self._progress(session_token, operation, CAPTURE_STATE_WAITING_FINGER,
                       "Lift the finger, then place the same finger again.", step, total_steps)
        while self.clock() < deadline:
            try:
                st = status_fn()
                if not isinstance(st, dict) or not st.get("finger_detected"):
                    return
            except Exception:
                return
            time.sleep(0.15)

    def identify(self, *, session_token: str, action: str) -> dict:
        if self._operation_active:
            raise AgentError("READER_BUSY", "Another fingerprint operation is already running.", status="busy")
        self._operation_active = True
        try:
            return self._identify_locked(session_token=session_token, action=action)
        finally:
            self._operation_active = False

    def _identify_locked(self, *, session_token: str, action: str) -> dict:
        sdk = self.ensure_ready()
        gallery = self.sync_gallery()
        templates = gallery.get("templates", [])
        if not templates:
            self._set_state(STATE_READY, "Reader ready.", CAPTURE_STATE_IDLE)
            raise AgentError("NO_ENROLLED_STAFF",
                             "No staff member has an approved fingerprint on this system yet, so there is nothing to match.",
                             retry=False)
        config = self.config
        threshold = int(self._server_match_threshold or config.get("match_threshold") or 2_147_483)
        operation = str(action or "CLOCK_IN").upper()
        try:
            probe = self._capture_fmd(sdk, session_token=session_token, operation=operation)
            self._set_state(STATE_BUSY, "Comparing fingerprint…", CAPTURE_STATE_PROCESSING)
            self._progress(session_token, operation, CAPTURE_STATE_PROCESSING, "Comparing with enrolled fingerprints.")
            rows = [(index, _b64decode(row.get("fmd", ""))) for index, row in enumerate(templates)]
            rows = [(index, fmd) for index, fmd in rows if fmd]
            matches = sdk.identify(probe, rows, threshold=threshold, max_candidates=5) if rows else []
        except AgentError:
            if self._sdk is not None:
                self._set_state(STATE_READY, "Reader ready.", CAPTURE_STATE_FAILED)
            raise
        except Exception as exc:
            self._set_state(STATE_READY, "Reader ready.", CAPTURE_STATE_FAILED)
            raise AgentError(getattr(exc, "code", "IDENTIFY_FAILED"), getattr(exc, "message", str(exc)),
                             status=getattr(exc, "status", STATE_ERROR))
        candidates = [{"staff_id": templates[index].get("staff_id"),
                       "template_id": templates[index].get("template_id"), "score": int(score)}
                      for index, score in matches]
        self.logger.info("Identify produced %d candidate(s)", len(candidates))
        if candidates:
            self._set_state(STATE_READY, "Fingerprint matched.", CAPTURE_STATE_MATCHED)
            self._progress(session_token, operation, CAPTURE_STATE_MATCHED, "Fingerprint matched an enrolled staff member.")
        else:
            self._set_state(STATE_READY, "Fingerprint did not match.", CAPTURE_STATE_NOT_MATCHED)
            self._progress(session_token, operation, CAPTURE_STATE_NOT_MATCHED, "No enrolled staff member matched.")
        payload = {"session_token": session_token, "candidates": candidates,
                   "captured_at": datetime.now(dt_timezone.utc).isoformat(),
                   "device_state": self.device_state(), "nonce": ""}
        try:
            result = self.call("IDENTIFY", "/api/admin/staff-operations/reader-agent/agent/identify/", payload)
            self._set_state(STATE_READY, "Fingerprint verified.", CAPTURE_STATE_IDLE)
            return result
        except AgentError:
            self._set_state(STATE_READY, "Fingerprint not accepted.", CAPTURE_STATE_FAILED)
            raise

    def enroll(self, *, session_token: str, staff_id: int, finger_position: str = "RIGHT_INDEX",
               impressions: int = ENROLL_IMPRESSIONS) -> dict:
        if self._operation_active:
            raise AgentError("READER_BUSY", "Another fingerprint operation is already running.", status="busy")
        self._operation_active = True
        try:
            return self._enroll_locked(session_token=session_token, staff_id=staff_id,
                                       finger_position=finger_position, impressions=impressions)
        finally:
            self._operation_active = False

    def _enroll_locked(self, *, session_token: str, staff_id: int, finger_position: str, impressions: int) -> dict:
        sdk = self.ensure_ready()
        norm_pos = str(finger_position or "RIGHT_INDEX").upper()
        position = FINGER_POSITIONS.get(norm_pos, 2)
        incremental = all(hasattr(sdk, name) for name in
                          ("start_enrollment", "add_to_enrollment", "create_enrollment_fmd", "finish_enrollment"))
        views = 0
        operation = "ENROLL"
        try:
            if incremental:
                sdk.start_enrollment()
                try:
                    ready = False
                    limit = max(int(impressions or ENROLL_IMPRESSIONS), MAX_ENROLL_IMPRESSIONS)
                    for index in range(limit):
                        if index > 0:
                            self._wait_for_finger_lift(sdk, session_token=session_token, operation=operation,
                                                       step=index + 1, total_steps=limit)
                        self.logger.info("Enrolment impression %d (max %d)", index + 1, limit)
                        fmd = self._capture_fmd(sdk, finger_position=position, session_token=session_token,
                                                operation=operation, step=index + 1, total_steps=limit)
                        self._set_state(STATE_BUSY, "Building enrolment template…", CAPTURE_STATE_PROCESSING)
                        state = sdk.add_to_enrollment(fmd)
                        views += 1
                        if state == "ready":
                            ready = True
                            break
                    if not ready:
                        raise AgentError("ENROLL_NOT_READY",
                                         "More consistent scans of the same finger are needed for enrolment. Try again.")
                    enrollment = sdk.create_enrollment_fmd()
                finally:
                    sdk.finish_enrollment()
            else:
                fmds = []
                for index in range(impressions):
                    if index > 0:
                        self._wait_for_finger_lift(sdk, session_token=session_token, operation=operation,
                                                   step=index + 1, total_steps=impressions)
                    self.logger.info("Enrolment impression %d/%d", index + 1, impressions)
                    fmds.append(self._capture_fmd(sdk, finger_position=position, session_token=session_token,
                                                  operation=operation, step=index + 1, total_steps=impressions))
                self._set_state(STATE_BUSY, "Building enrolment template…", CAPTURE_STATE_PROCESSING)
                enrollment = sdk.enrollment_fmd(fmds)
                views = len(fmds)
        except AgentError:
            if self._sdk is not None:
                self._set_state(STATE_READY, "Reader ready.", CAPTURE_STATE_FAILED)
            raise
        except Exception as exc:
            self._set_state(STATE_READY, "Reader ready.", CAPTURE_STATE_FAILED)
            raise AgentError(getattr(exc, "code", "ENROLL_FAILED"), getattr(exc, "message", str(exc)),
                             status=getattr(exc, "status", STATE_ERROR))
        payload = {"session_token": session_token, "staff_id": staff_id, "finger_position": norm_pos,
                   "fmd": _b64encode(enrollment), "views": views}
        try:
            result = self.call("ENROLL", "/api/admin/staff-operations/reader-agent/agent/enroll/", payload)
            self._set_state(STATE_READY, "Fingerprint captured for enrolment.", CAPTURE_STATE_IDLE)
            return result
        except AgentError:
            self._set_state(STATE_READY, "Enrolment could not be saved.", CAPTURE_STATE_FAILED)
            raise

    def close(self) -> None:
        self._reset_sdk()


def _state_from_sdk_error(exc: Exception) -> str:
    status = getattr(exc, "status", "") or ""
    if status in {STATE_SDK_UNAVAILABLE, STATE_SDK_INCOMPATIBLE, STATE_NOT_CONNECTED,
                  STATE_DRIVER_MODE_MISMATCH, STATE_SERVICE_UNAVAILABLE, STATE_READY, STATE_BUSY, STATE_ERROR}:
        return status
    code = getattr(exc, "code", "")
    if code == "SDK_INCOMPATIBLE":
        return STATE_SDK_INCOMPATIBLE
    if code in {"SDK_UNAVAILABLE", "SERVICE_UNAVAILABLE"}:
        return STATE_SDK_UNAVAILABLE if code == "SDK_UNAVAILABLE" else STATE_SERVICE_UNAVAILABLE
    return STATE_ERROR


def _error_code_for_state(state: str) -> str:
    return {
        STATE_SDK_UNAVAILABLE: "SDK_UNAVAILABLE", STATE_SDK_INCOMPATIBLE: "SDK_INCOMPATIBLE",
        STATE_DRIVER_MODE_MISMATCH: "DRIVER_MODE_MISMATCH", STATE_SERVICE_UNAVAILABLE: "SERVICE_UNAVAILABLE",
        STATE_NOT_CONNECTED: "READER_NOT_CONNECTED", STATE_NOT_PROVISIONED: "AGENT_NOT_PROVISIONED",
    }.get(state, "READER_NOT_READY")


def _b64decode(value: str) -> bytes:
    import base64
    try:
        return base64.b64decode(value, validate=True)
    except Exception:
        return b""


def _b64encode(value: bytes) -> str:
    import base64
    return base64.b64encode(value).decode("ascii")


def _python_version() -> str:
    import platform
    return platform.python_version()


def _hostname() -> str:
    import socket
    try:
        return socket.gethostname()[:80]
    except Exception:  # pragma: no cover
        return ""
