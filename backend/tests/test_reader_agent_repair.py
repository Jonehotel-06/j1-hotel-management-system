# tests/test_reader_agent_repair.py
"""Additive reader-agent repair tests: granular status and capture progress.

No hardware and no vendor SDK are used here. These pin the server contract the
repaired dashboard relies on: a running agent is not a ready reader, progress
is signed and non-authoritative, and diagnostics never carry biometric data.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import timedelta

from django.utils import timezone

from apps.accounts.models import User, Workstation
from apps.staff_operations.models import AttendanceRecord
from apps.staff_operations.reader_agent_models import ReaderAgent, ReaderAgentSession, ReaderAgentTemplate
from apps.staff_operations.services import reader_agent_service as svc

from .base import BaseAPITestCase
from .factories import make_staff

BASE = "/api/admin/staff-operations/reader-agent"
FMD = base64.b64encode(b"\x46\x4d\x52\x00" + b"\x11" * 700).decode()


def _kind_of(path: str) -> str:
    for kind, header_kind in (
        ("heartbeat", "HEARTBEAT"),
        ("gallery", "GALLERY"),
        ("identify", "IDENTIFY"),
        ("enroll", "ENROLL"),
        ("session-fail", "SESSION_FAIL"),
        ("session-progress", "SESSION_PROGRESS"),
    ):
        if f"/{kind}/" in path:
            return header_kind
    return "HEARTBEAT"


class ReaderAgentRepairBase(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.worker = make_staff("repair.worker@jonehotel.com", role=User.Role.HOUSEKEEPING)
        self.supervisor = make_staff("repair.supervisor@jonehotel.com", role=User.Role.MANAGER)
        self.workstation = Workstation.objects.create(
            name="Reception Desk PC", department=Workstation.Department.FRONT_DESK,
        )
        self.agent, self.key = svc.provision_agent(
            actor=self.supervisor, workstation=self.workstation, label="Reception Desk PC reader",
        )
        self.template = ReaderAgentTemplate.objects.create(
            staff=self.worker, status=ReaderAgentTemplate.Status.ACTIVE, fmd=FMD, fmd_size=704,
            views=3, requested_by=self.supervisor, decided_by=self.supervisor,
            decided_at=timezone.now(), expires_at=timezone.now() + timedelta(days=365),
        )

    def signed_post(self, path, payload, *, nonce=None, key=None):
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        nonce = nonce or f"repair-{timezone.now().timestamp()}-{id(payload)}"
        timestamp = int(timezone.now().timestamp())
        canonical = "\n".join([
            "jone-reader-agent-v1", self.agent.reference, nonce, str(timestamp), _kind_of(path),
            hashlib.sha256(body).hexdigest(),
        ]).encode()
        signature = hmac.new(bytes.fromhex(key or self.key), canonical, hashlib.sha256).hexdigest()
        return self.client.post(
            path, data=body, content_type="application/json",
            HTTP_X_JONE_AGENT_REFERENCE=self.agent.reference,
            HTTP_X_JONE_AGENT_NONCE=nonce,
            HTTP_X_JONE_AGENT_TIMESTAMP=str(timestamp),
            HTTP_X_JONE_AGENT_KIND=_kind_of(path),
            HTTP_X_JONE_AGENT_SIGNATURE=signature,
        )

    def heartbeat(self, state):
        return self.signed_post(f"{BASE}/agent/heartbeat/", {"state": state})

    def new_session(self, action="CLOCK_IN"):
        session, token = svc.create_session(
            actor=self.supervisor, action=action, workstation_reference=self.workstation.reference,
        )
        return session, token


class GranularStatusTests(ReaderAgentRepairBase):
    def test_ready_requires_proven_reader_ready_not_just_heartbeat(self):
        response = self.heartbeat({
            "device_status": "ready", "reader_ready": True, "reader_open": True,
            "reader_initialized": True, "usb_present": True, "sdk_available": True,
            "capture_state": "idle", "detail": "Reader ready.", "driver_mode": "LEGACY_SDK",
            "diagnostics": {"reader_ready": True, "reader_open": True, "init_rc": 0, "open_rc": 0},
        })
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["data"]["session_progress"])
        self.agent.refresh_from_db()
        status = svc.agent_status(self.agent)
        self.assertTrue(status["online"])
        self.assertTrue(status["agent_running"])
        self.assertTrue(status["reader_connected"])
        self.assertTrue(status["reader_initialized"])
        self.assertTrue(status["reader_open"])
        self.assertTrue(status["reader_ready"])
        self.assertEqual(status["capture_state"], "idle")

    def test_agent_running_with_missing_sdk_is_not_reader_ready(self):
        response = self.heartbeat({
            "device_status": "sdk_unavailable", "reader_ready": False, "reader_open": False,
            "reader_initialized": False, "usb_present": True, "sdk_available": False,
            "detail": "dpfpdd.dll/dpfj.dll not found", "driver_mode": "UNKNOWN",
        })
        self.assertEqual(response.status_code, 200)
        self.agent.refresh_from_db()
        status = svc.agent_status(self.agent)
        self.assertTrue(status["agent_running"])
        self.assertFalse(status["reader_ready"])
        self.assertFalse(status["sdk_available"])
        self.assertIn("not found", status["detail"])

    def test_usb_present_without_open_reader_is_not_ready(self):
        self.heartbeat({
            "device_status": "driver_mode_mismatch", "reader_ready": False, "reader_open": False,
            "reader_initialized": True, "usb_present": True, "sdk_available": True,
            "driver_mode": "WBF", "detail": "WBF driver bound",
        })
        self.agent.refresh_from_db()
        status = svc.agent_status(self.agent)
        self.assertTrue(status["reader_connected"])
        self.assertFalse(status["reader_ready"])
        self.assertEqual(status["driver_mode"], "WBF")

    def test_stale_heartbeat_is_not_running_or_ready(self):
        self.heartbeat({"device_status": "ready", "reader_ready": True, "reader_open": True,
                        "reader_initialized": True, "usb_present": True, "sdk_available": True})
        self.agent.refresh_from_db()
        self.agent.last_seen_at = timezone.now() - timedelta(seconds=300)
        self.agent.save(update_fields=["last_seen_at", "updated_at"])
        status = svc.agent_status(self.agent)
        self.assertFalse(status["online"])
        self.assertFalse(status["agent_running"])
        self.assertFalse(status["reader_ready"])

    def test_diagnostics_drop_biometric_fields(self):
        self.heartbeat({
            "device_status": "ready", "reader_ready": True, "reader_open": True,
            "reader_initialized": True, "usb_present": True, "sdk_available": True,
            "diagnostics": {"reader_ready": True, "fmd": "SECRET", "image": "SECRET",
                            "template": "SECRET", "detail": "ok"},
        })
        self.agent.refresh_from_db()
        diag = self.agent.last_heartbeat["diagnostics"]
        self.assertNotIn("fmd", diag)
        self.assertNotIn("image", diag)
        self.assertNotIn("template", diag)
        self.assertEqual(diag["detail"], "ok")

    def test_setup_status_exposes_granular_agent_state(self):
        self.heartbeat({"device_status": "ready", "reader_ready": True, "reader_open": True,
                        "reader_initialized": True, "usb_present": True, "sdk_available": True,
                        "capture_state": "idle"})
        self.auth(self.supervisor)
        response = self.client.get(f"{BASE}/agents/setup-status/")
        self.assertEqual(response.status_code, 200, response.content)
        agent = response.json()["data"]["agent"]
        self.assertTrue(agent["reader_ready"])
        self.assertTrue(agent["agent_running"])
        self.assertEqual(agent["capture_state"], "idle")

    def test_winusb_driver_mode_heartbeat_marks_reader_ready(self):
        response = self.heartbeat({
            "device_status": "ready", "reader_ready": True, "reader_open": True,
            "reader_initialized": True, "usb_present": True, "sdk_available": True,
            "driver_mode": "WINUSB", "sdk_version": "Open-URU4000 (WinUSB) 1.0",
            "detail": "DigitalPersona 4500 is open via WinUSB.",
        })
        self.assertEqual(response.status_code, 200)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.driver_mode, "WINUSB")
        self.assertEqual(self.agent.last_error, "")
        status = svc.agent_status(self.agent)
        self.assertEqual(status["driver_mode"], "WINUSB")
        self.assertTrue(status["reader_ready"])
        self.assertEqual(status["capture_state"], "idle")


class SessionProgressTests(ReaderAgentRepairBase):
    def test_signed_progress_updates_pending_session_without_consuming_it(self):
        session, token = self.new_session()
        response = self.signed_post(f"{BASE}/agent/session-progress/", {
            "session_token": token, "operation": "CLOCK_IN", "state": "finger_detected",
            "detail": "Finger detected. Hold it still.", "step": 1, "total_steps": 1,
        })
        self.assertEqual(response.status_code, 200, response.content)
        session.refresh_from_db()
        self.assertEqual(session.status, ReaderAgentSession.Status.PENDING)
        self.assertEqual(session.result["progress"]["state"], "finger_detected")
        self.assertFalse(AttendanceRecord.objects.exists())
        self.auth(self.supervisor)
        poll = self.client.get(f"{BASE}/sessions/{token}/")
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["result"]["progress"]["state"], "finger_detected")

    def test_unsigned_progress_is_refused(self):
        _session, token = self.new_session()
        response = self.client.post(f"{BASE}/agent/session-progress/", {
            "session_token": token, "operation": "CLOCK_IN", "state": "captured",
        }, content_type="application/json")
        self.assertEqual(response.status_code, 401)

    def test_progress_for_wrong_action_is_refused(self):
        _session, token = self.new_session(action="CLOCK_IN")
        response = self.signed_post(f"{BASE}/agent/session-progress/", {
            "session_token": token, "operation": "ENROLL", "state": "waiting_finger",
        })
        self.assertEqual(response.status_code, 409)
        self.assertIn("SESSION_ACTION_MISMATCH", response.json()["code"])

    def test_progress_never_records_attendance_or_overrides_done(self):
        session, token = self.new_session()
        self.signed_post(f"{BASE}/agent/session-progress/", {
            "session_token": token, "operation": "CLOCK_IN", "state": "matched",
        })
        self.assertFalse(AttendanceRecord.objects.exists())
        session.status = ReaderAgentSession.Status.DONE
        session.result = {"staff_id": self.worker.pk}
        session.save(update_fields=["status", "result", "updated_at"])
        response = self.signed_post(f"{BASE}/agent/session-progress/", {
            "session_token": token, "operation": "CLOCK_IN", "state": "failed",
        })
        self.assertEqual(response.status_code, 200)
        session.refresh_from_db()
        self.assertEqual(session.status, ReaderAgentSession.Status.DONE)
        self.assertNotIn("progress", session.result)
        self.assertFalse(AttendanceRecord.objects.exists())

    def test_invalid_progress_state_is_refused(self):
        _session, token = self.new_session()
        response = self.signed_post(f"{BASE}/agent/session-progress/", {
            "session_token": token, "operation": "CLOCK_IN", "state": "definitely_ready",
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("PROGRESS_STATE_INVALID", response.json()["code"])
