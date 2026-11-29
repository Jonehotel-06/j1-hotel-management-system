"""J-ONE Reader Agent -- native Windows component for the DigitalPersona 4500.

A single per-user process owns the fingerprint reader. It is started by a
scheduled task at logon and on demand through the jone-reader: URL scheme.
There is no HTTP server, no localhost bridge, and no browser access to the
sensor. The browser receives only a backend-verified result, never an image or
template. The agent talks HTTPS to the J-ONE API.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_core import AgentError, ReaderAgentCore, STATE_NOT_PROVISIONED, AGENT_VERSION  # noqa: E402
from agent_store import AgentPaths, AgentStore, SingleInstance, configure_logging  # noqa: E402

HEARTBEAT_INTERVAL_SECONDS = 10
SPOOL_POLL_SECONDS = 0.25
LOCAL_STATUS_INTERVAL_SECONDS = 2.0

_SERVER_TERMINAL_CODES = frozenset({
    "NO_MATCH", "STAFF_NOT_ELIGIBLE", "ATTENDANCE_REFUSED", "CODE_ISSUE_REFUSED",
    "ALREADY_ENROLLED", "SESSION_ALREADY_USED", "SESSION_EXPIRED",
    "SESSION_ACTION_MISMATCH", "SESSION_UNKNOWN",
})


def make_core(store: AgentStore, logger) -> ReaderAgentCore:
    from dp_sdk import DpSdk
    return ReaderAgentCore(store=store, sdk_factory=DpSdk, logger=logger)


def parse_uri(raw: str) -> tuple[str, dict]:
    raw = str(raw or "").strip().strip('"')
    if not raw:
        raise SystemExit("The agent was started without a request.")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme != "jone-reader":
        raise SystemExit(f"Unsupported request: {raw}")
    verb = (parsed.netloc or parsed.path or "").strip("/").lower() or "start"
    query = {key: values[-1] for key, values in urllib.parse.parse_qs(parsed.query).items()}
    return verb, query


def request_from_uri(raw: str) -> dict:
    verb, query = parse_uri(raw)
    if verb == "provision":
        payload = _decode_provision(query.get("payload", ""))
        return {"kind": "provision", **payload}
    if verb in {"capture", "identify"}:
        return {"kind": "capture", "session": query.get("session", ""), "api": query.get("api", ""),
                "action": (query.get("action") or "CLOCK_IN").upper(), "requested_at": time.time()}
    if verb == "enroll":
        return {"kind": "enroll", "session": query.get("session", ""), "api": query.get("api", ""),
                "staff_id": query.get("staff_id", ""),
                "finger_position": query.get("finger_position") or "RIGHT_INDEX", "requested_at": time.time()}
    if verb in {"start", "status", "repair"}:
        return {"kind": "status", "api": query.get("api", ""), "requested_at": time.time()}
    raise SystemExit(f"Unsupported reader request: {verb}")


def _decode_provision(payload: str) -> dict:
    padded = payload + "=" * (-len(payload) % 4)
    data = json.loads(base64.urlsafe_b64decode(padded.encode()).decode("utf-8"))
    if not data.get("reference") or not data.get("key") or not data.get("api"):
        raise SystemExit("The setup code is incomplete; generate it again from the J-ONE dashboard.")
    return {"reference": data["reference"], "signing_key": data["key"], "api_base": data["api"],
            "workstation_reference": data.get("workstation_reference", "")}


def execute_request(core: ReaderAgentCore, request: dict, logger) -> dict:
    kind = request.get("kind")
    if kind == "provision":
        core.provision(reference=request["reference"], signing_key=request["signing_key"],
                       api_base=request["api_base"], workstation_reference=request.get("workstation_reference", ""))
        try:
            core.heartbeat()
        except AgentError as exc:
            logger.warning("Provisioned, but the first heartbeat failed: %s", exc.message)
        return {"status": "provisioned", "reference": request["reference"]}
    if not core.is_provisioned():
        raise AgentError("AGENT_NOT_PROVISIONED",
                         "This computer is not set up for fingerprint capture yet. In the J-ONE dashboard press "
                         "'Set up fingerprint reader on this computer' once.",
                         status=STATE_NOT_PROVISIONED, retry=False)
    _adopt_api_base(core, request.get("api"))
    if kind == "status":
        state = core.device_state()
        try:
            core.heartbeat()
        except AgentError as exc:
            logger.warning("Heartbeat during status failed: %s", exc.message)
        return state
    if kind == "capture":
        session = str(request.get("session") or "")
        if not session:
            raise AgentError("SESSION_MISSING", "The fingerprint request has no session token.", retry=False)
        return core.identify(session_token=session, action=str(request.get("action") or "CLOCK_IN"))
    if kind == "enroll":
        session = str(request.get("session") or "")
        staff_id = request.get("staff_id")
        if not session or not staff_id:
            raise AgentError("SESSION_MISSING", "The enrolment request is incomplete.", retry=False)
        return core.enroll(session_token=session, staff_id=int(staff_id),
                           finger_position=str(request.get("finger_position") or "RIGHT_INDEX"))
    raise AgentError("REQUEST_UNKNOWN", f"Unknown reader request: {kind}", retry=False)


def _adopt_api_base(core: ReaderAgentCore, api: str | None) -> None:
    if not api:
        return
    config = core.config
    if config.get("api_base"):
        return
    config["api_base"] = str(api).rstrip("/")
    core.store.save_config(config)


RESTART_BACKOFF_START_SECONDS = 2.0
RESTART_BACKOFF_MAX_SECONDS = 60.0


def run_supervised(store: AgentStore, logger, *, once: bool = False) -> int:
    delay = RESTART_BACKOFF_START_SECONDS
    while True:
        try:
            return run(store, logger, once=once)
        except KeyboardInterrupt:  # pragma: no cover
            logger.info("J-ONE Reader Agent stopped by the operator.")
            return 0
        except Exception:
            logger.exception("J-ONE Reader Agent crashed; restarting in %.0f s", delay)
            try:
                make_core(store, logger).heartbeat()
            except Exception:
                pass
            time.sleep(delay)
            delay = min(delay * 2, RESTART_BACKOFF_MAX_SECONDS)


def _report_request_failure(core: ReaderAgentCore, request: dict, exc: AgentError, logger) -> None:
    kind = request.get("kind")
    session = str(request.get("session") or "").strip()
    if kind in {"capture", "enroll"} and session and exc.code not in _SERVER_TERMINAL_CODES:
        core.report_session_failure(session_token=session, code=exc.code, message=exc.message)
    try:
        core.heartbeat()
    except Exception:
        pass


def _maybe_refresh_gallery_from_heartbeat(core: ReaderAgentCore, hb_result: dict | None, logger) -> None:
    if not isinstance(hb_result, dict) or not hb_result.get("gallery_etag") or not core.is_provisioned():
        return
    try:
        cached = core._cached_gallery or core.store.load_gallery()
        if cached.get("etag") != hb_result.get("gallery_etag"):
            core.sync_gallery(force=True)
    except Exception as exc:
        logger.debug("Background gallery refresh skipped: %s", exc)


def _write_local_status(store: AgentStore, core: ReaderAgentCore | None = None) -> None:
    status = {"pid": os.getpid(), "agent_version": AGENT_VERSION, "timestamp": time.time(),
              "state_dir": str(store.paths.root)}
    if core is not None:
        try:
            state = core.device_state()
            status.update({"device_status": state.get("device_status"), "reader_ready": state.get("reader_ready"),
                           "capture_state": state.get("capture_state")})
        except Exception:
            pass
    store.write_status(status)


def run(store: AgentStore, logger, *, once: bool = False) -> int:
    core = make_core(store, logger)
    last_heartbeat = 0.0
    last_local_status = 0.0
    handled_sessions: set[str] = set()
    logger.info("J-ONE Reader Agent %s starting (state dir %s)", AGENT_VERSION, store.paths.root)
    try:
        while True:
            handled = False
            for path in store.pending_requests():
                request = store.claim_request(path)
                if not request:
                    continue
                session = str(request.get("session") or "")
                if session and session in handled_sessions:
                    logger.info("Skipping duplicate spooled request for session %s", session[:8])
                    continue
                handled = True
                logger.info("Handling %s request", request.get("kind"))
                try:
                    result = execute_request(core, request, logger)
                    if session:
                        handled_sessions.add(session)
                    logger.info("Request finished: %s", json.dumps(result, default=str)[:400])
                except AgentError as exc:
                    logger.warning("Request failed: %s %s", exc.code, exc.message)
                    _report_request_failure(core, request, exc, logger)
                except Exception as exc:  # pragma: no cover
                    logger.exception("Unexpected agent failure: %s", exc)
            now = time.time()
            if now - last_local_status >= LOCAL_STATUS_INTERVAL_SECONDS:
                last_local_status = now
                _write_local_status(store, core)
            if now - last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
                last_heartbeat = now
                try:
                    hb = core.heartbeat()
                    _maybe_refresh_gallery_from_heartbeat(core, hb, logger)
                except AgentError as exc:
                    logger.debug("Heartbeat skipped: %s", exc.message)
                except Exception as exc:  # pragma: no cover
                    logger.debug("Heartbeat error: %s", exc)
            if once and not handled:
                return 0
            time.sleep(SPOOL_POLL_SECONDS)
    finally:
        core.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="J-ONE Reader Agent (DigitalPersona 4500)")
    parser.add_argument("--uri", help="jone-reader: URI passed by Windows")
    parser.add_argument("--provision", help="one-click setup payload from the dashboard")
    parser.add_argument("--run", action="store_true", help="run the background agent")
    parser.add_argument("--once", action="store_true", help="process pending requests and exit")
    parser.add_argument("--status", action="store_true", help="print the reader state as JSON")
    parser.add_argument("--diagnose", action="store_true", help="print SDK/driver/USB diagnostics as JSON")
    parser.add_argument("--require-ready", action="store_true", help="with --diagnose, exit nonzero unless the reader is capture-ready")
    parser.add_argument("--bind-winusb", action="store_true", help="bind Windows inbox winusb.inf to the DigitalPersona 4500 (requires Admin)")
    parser.add_argument("--revert-winusb", action="store_true", help="remove WinUSB binding and restore Windows default driver (requires Admin)")
    parser.add_argument("--self-test-capture", action="store_true", help="read one finger without sending anything")
    parser.add_argument("--state-dir", help="override the state directory (support/diagnostics)")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    paths = AgentPaths(Path(args.state_dir)) if args.state_dir else AgentPaths()
    store = AgentStore(paths)
    logger = configure_logging(paths, verbose=args.verbose)

    if args.bind_winusb:
        import dp_winusb
        try:
            res = dp_winusb.bind_winusb_driver()
            print(json.dumps({"ok": True, **res}, indent=2, default=str))
            return 0
        except dp_winusb.WinUsbError as exc:
            print(json.dumps({"ok": False, "code": exc.code, "message": exc.message}, indent=2), file=sys.stderr)
            return 2

    if args.revert_winusb:
        import dp_winusb
        try:
            res = dp_winusb.revert_winusb_driver()
            print(json.dumps({"ok": True, **res}, indent=2, default=str))
            return 0
        except dp_winusb.WinUsbError as exc:
            print(json.dumps({"ok": False, "code": exc.code, "message": exc.message}, indent=2), file=sys.stderr)
            return 2

    if args.diagnose:
        from dp_sdk import DpSdk, usb_reader_present, running_python_bits, os_architecture
        import dp_winusb
        usb_present, usb_instances = usb_reader_present()
        winusb_devs, winusb_missing = dp_winusb.discover_winusb_devices()
        report = {"usb_present": usb_present, "usb_instances": usb_instances,
                  "python_arch": running_python_bits(), "os_arch": os_architecture(),
                  "state_dir": str(paths.root), "agent_version": AGENT_VERSION,
                  "winusb_interfaces": len(winusb_devs), "winusb_missing_guids": winusb_missing}
        sdk = None
        try:
            sdk = DpSdk()
            sdk_report = sdk.load()
            report["sdk"] = sdk_report.as_dict()
            report["backend_mode"] = sdk._backend_mode
            report["reader_ready"] = bool(sdk_report.reader_ready)
        except Exception as exc:
            report["sdk_error"] = {"code": getattr(exc, "code", "ERROR"),
                                   "message": getattr(exc, "message", str(exc))}
            if sdk is not None:
                report["sdk"] = sdk.report.as_dict()
            report["reader_ready"] = False
        finally:
            if sdk is not None:
                sdk.shutdown()
        print(json.dumps(report, indent=2, default=str))
        if args.require_ready and not report.get("reader_ready"):
            return 3
        return 0

    if args.self_test_capture:
        core = make_core(store, logger)
        try:
            sdk = core.ensure_ready()
            capture = sdk.capture(timeout_ms=15000)
            fmd = sdk.fmd_from_capture(capture)
            print(json.dumps({"ok": True, "image": f"{capture.width}x{capture.height}@{capture.dpi}",
                              "fmd_bytes": len(fmd), "note": "Nothing was sent anywhere."}, indent=2))
            return 0
        except Exception as exc:
            print(json.dumps({"ok": False, "code": getattr(exc, "code", "ERROR"),
                              "message": getattr(exc, "message", str(exc))}, indent=2))
            return 2
        finally:
            core.close()

    if args.status:
        core = make_core(store, logger)
        try:
            print(json.dumps(core.device_state(), indent=2, default=str))
        finally:
            core.close()
        return 0

    if args.provision:
        core = make_core(store, logger)
        result = execute_request(core, {"kind": "provision", **_decode_provision(args.provision)}, logger)
        print(json.dumps(result, indent=2, default=str))
        if args.run:
            instance = SingleInstance(paths.mutex_name)
            if not instance.acquire():
                logger.info("J-ONE Reader Agent is already running.")
                return 0
            try:
                return run_supervised(store, logger, once=args.once)
            finally:
                instance.release()
        return 0

    if args.uri:
        request = request_from_uri(args.uri)
        instance = SingleInstance(paths.mutex_name)
        if not instance.acquire():
            store.push_request(request)
            logger.info("Agent already running; request handed over")
            return 0
        try:
            core = make_core(store, logger)
            try:
                execute_request(core, request, logger)
            except AgentError as exc:
                logger.warning("Request failed: %s %s", exc.code, exc.message)
                _report_request_failure(core, request, exc, logger)
            if not args.once:
                return run_supervised(store, logger)
            return 0
        finally:
            instance.release()

    if args.run or args.once:
        instance = SingleInstance(paths.mutex_name)
        if not instance.acquire():
            logger.info("J-ONE Reader Agent is already running.")
            return 0
        try:
            return run_supervised(store, logger, once=args.once)
        finally:
            instance.release()

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
