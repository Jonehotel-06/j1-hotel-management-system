"""Face-verified Reception Biometric Terminal actions.

A staff member standing at the enrolled Receptionist Desktop verifies their own
face (the same liveness + 1:1 template check the personal clock uses) while the
desk browser merely identifies them by identifier and carries the desk's desktop
key. These tests pin:

* the desk route is still enforced end to end - no desk key and no management
  role, no face action at all (403 before any capture is accepted);
* the liveness challenge is issued for the identified person, bound to this
  sign-in session, single-use, and action-matched - never replayable;
* the identifier only NAMES the person: the face must pass for them;
* a passed face check IS the clock action at the desk: exactly one attendance
  record, the sign-in code minted against it, and the record stamped FACE;
* attendance authority stays server-side: no client-claimed identity is taken
  as proof of anything.
"""
from django.test import override_settings
from django.utils import timezone

from apps.accounts.desktop_policy import issue_desktop_key
from apps.accounts.models import User, Workstation
from apps.staff_operations.attendance_settings_models import AttendanceSettings
from apps.staff_operations.biometric_models import TemporaryWorkstationCredential
from apps.staff_operations.face_models import FaceLivenessChallenge, FaceTemplate, FaceVerificationAttempt
from apps.staff_operations.models import AttendanceRecord
from apps.staff_operations.services import face_service

from .base import BaseAPITestCase
from .factories import make_staff

TERMINAL_URL = "/api/admin/staff-operations/biometrics/reception-terminal/"
CHALLENGE = "/api/admin/staff-operations/face/liveness/challenge/"

ENROLLED = [0.1] * 128
SAME_FACE = [0.1 + 0.001] * 128          # distance ~0.011
OTHER_FACE = [0.9] * 128                 # distance ~9.05


def _sequence_frames(descriptor, kind):
    eyes = [0.30, 0.30, 0.10, 0.12, 0.30, 0.30]
    yaws = [0.0, 0.02, 0.08, 0.20, 0.26, 0.22]
    pitches = [0.80, 0.80, 0.75, 0.64, 0.66, 0.78]
    sequence = []
    for index in range(6):
        values = [float(value) + (index * 0.00001) for value in descriptor]
        sequence.append({
            "t": index * 130,
            "eye_aspect": eyes[index] if kind == "BLINK" else 0.30,
            "yaw": yaws[index] if kind == "TURN" else 0.0,
            "pitch": pitches[index] if kind == "NOD" else 0.80,
            "movement": 0.01,
            "descriptor": values,
        })
    return sequence


@override_settings(FACE_PAD_REQUIRED=False)
class ReceptionTerminalFaceTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.worker = make_staff("rt-face.worker@staff.dev", role=User.Role.HOUSEKEEPING)
        self.receptionist = make_staff("rt-face.desk@staff.dev", role=User.Role.RECEPTIONIST)
        self.outsider = make_staff("rt-face.outsider@staff.dev", role=User.Role.WAITER)
        self.manager = make_staff("rt-face.manager@staff.dev", role=User.Role.MANAGER)
        self.desk = Workstation.objects.create(
            name="Reception Face Desk", department=Workstation.Department.FRONT_DESK
        )
        self.desk_key = issue_desktop_key(self.desk)
        self.desk.save()
        self.desk_headers = {"HTTP_X_JONE_DESKTOP_KEY": self.desk_key}
        tpl = FaceTemplate.objects.create(
            staff=self.worker, status=FaceTemplate.Status.PENDING, descriptor=ENROLLED
        )
        face_service.approve_enrollment(template=tpl, approver=self.manager)

    def _terminal(self, payload, *, user=None, headers=None):
        if user is not None:
            self.auth(user)
        else:
            self.unauth()
        hdrs = self.desk_headers if headers is None else headers
        return self.client.post(TERMINAL_URL, payload, format="json", **hdrs)

    def _liveness_payload(self, action, descriptor, lookup):
        self.auth(self.receptionist)
        body = {"purpose": "TERMINAL", "action": action, **lookup}
        response = self.client.post(CHALLENGE, body, format="json", **self.desk_headers)
        assert response.status_code == 200, response.content
        challenge = response.data["data"]
        kind = challenge["challenge"]
        return {
            "challenge_id": challenge["challenge_id"],
            "nonce": challenge["nonce"],
            "duration_ms": 650,
            "final_descriptor": [float(value) + 0.00005 for value in descriptor],
            "sequence": _sequence_frames(descriptor, kind),
        }

    def _face_clock(self, action="CLOCK_IN", *, descriptor=SAME_FACE, key="face-1",
                    user=None, liveness=True):
        lookup = {"email": self.worker.email}
        payload = {"action": action, "face_clock": "true", "idempotency_key": key, **lookup}
        if liveness:
            payload["face_liveness"] = self._liveness_payload(action, descriptor, lookup)
        payload["face_probe"] = descriptor
        return self._terminal(payload, user=user or self.receptionist)

    def test_desk_without_key_and_without_management_is_refused_before_any_capture(self):
        response = self._terminal(
            {"action": "CLOCK_IN", "face_clock": "true",
             "idempotency_key": "x1", "email": self.worker.email},
            user=self.outsider, headers={},  # no desk key
        )
        self.assertEqual(response.status_code, 403, response.content)
        self.assertFalse(AttendanceRecord.objects.exists())

    def test_desk_without_key_cannot_request_a_challenge_for_a_colleague(self):
        self.auth(self.outsider)
        response = self.client.post(
            CHALLENGE,
            {"purpose": "TERMINAL", "action": "CLOCK_IN", "email": self.worker.email},
            format="json",  # no desk key
        )
        self.assertEqual(response.status_code, 403, response.content)

    def test_challenge_for_a_colleague_is_issued_for_the_desk_account(self):
        self.auth(self.receptionist)
        response = self.client.post(
            CHALLENGE,
            {"purpose": "TERMINAL", "action": "CLOCK_IN", "email": self.worker.email},
            format="json", **self.desk_headers,
        )
        self.assertEqual(response.status_code, 200, response.content)
        challenge = response.data["data"]
        row = FaceLivenessChallenge.objects.get(pk=challenge["challenge_id"])
        self.assertEqual(row.staff_id, self.worker.pk)
        self.assertEqual(row.requested_by_id, self.receptionist.pk)
        self.assertEqual(row.purpose, "TERMINAL")

    def test_challenge_for_an_unknown_identifier_is_refused(self):
        self.auth(self.receptionist)
        response = self.client.post(
            CHALLENGE,
            {"purpose": "TERMINAL", "action": "CLOCK_IN", "email": "nobody@staff.dev"},
            format="json", **self.desk_headers,
        )
        self.assertEqual(response.status_code, 400, response.content)

    def test_face_clock_in_at_the_desk_creates_one_record_and_a_bound_code(self):
        response = self._face_clock()
        self.assertEqual(response.status_code, 200, response.content)
        data = response.data["data"]
        self.assertEqual(data["action"], "CLOCK_IN")
        self.assertEqual(data["status"], "CLOCKED_IN")
        self.assertEqual(data["staff_id"], self.worker.pk)
        self.assertEqual(data["verification_method"], "FACE")
        self.assertTrue(data.get("access_code"))
        record = AttendanceRecord.objects.get(staff=self.worker)
        self.assertEqual(record.verification_method, "FACE")
        cred = TemporaryWorkstationCredential.objects.get(staff=self.worker)
        self.assertTrue(cred.session_active)
        self.assertEqual(cred.attendance_record_id, record.pk)
        self.assertTrue(
            FaceVerificationAttempt.objects.filter(staff=self.worker, outcome="VERIFIED").exists()
        )

    def test_face_mismatch_records_nothing(self):
        response = self._face_clock(descriptor=OTHER_FACE, key="face-mismatch")
        self.assertEqual(response.status_code, 422, response.content)
        self.assertIn("NO_MATCH", str(response.data))
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())
        self.assertFalse(TemporaryWorkstationCredential.objects.filter(staff=self.worker).exists())

    def test_liveness_cannot_be_replayed_for_a_second_action(self):
        liveness = self._liveness_payload("CLOCK_IN", SAME_FACE, {"email": self.worker.email})
        first = self._terminal(
            {"action": "CLOCK_IN", "face_clock": "true", "email": self.worker.email,
             "face_probe": SAME_FACE, "face_liveness": liveness, "idempotency_key": "face-replay"},
            user=self.receptionist,
        )
        self.assertEqual(first.status_code, 200, first.content)
        replay = self._terminal(
            {"action": "CLOCK_OUT", "face_clock": "true", "email": self.worker.email,
             "face_probe": SAME_FACE, "face_liveness": liveness, "idempotency_key": "face-replay-2"},
            user=self.receptionist,
        )
        self.assertEqual(replay.status_code, 422, replay.content)
        self.assertEqual(AttendanceRecord.objects.filter(staff=self.worker).count(), 1)

    def test_liveness_binding_to_a_different_action_is_refused(self):
        liveness = self._liveness_payload("VERIFY_STATUS", SAME_FACE, {"email": self.worker.email})
        response = self._terminal(
            {"action": "CLOCK_IN", "face_clock": "true", "email": self.worker.email,
             "face_probe": SAME_FACE, "face_liveness": liveness, "idempotency_key": "face-wrong-action"},
            user=self.receptionist,
        )
        self.assertEqual(response.status_code, 422, response.content)
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())

    def test_missing_liveness_payload_is_refused(self):
        response = self._face_clock(liveness=False, key="face-noliveness")
        self.assertEqual(response.status_code, 422, response.content)
        self.assertFalse(AttendanceRecord.objects.exists())

    def test_operator_own_challenge_binds_to_the_operator_not_the_worker(self):
        body = {"purpose": "TERMINAL", "action": "CLOCK_IN"}  # no identifier → operator's own challenge
        self.auth(self.receptionist)
        response = self.client.post(CHALLENGE, body, format="json", **self.desk_headers)
        self.assertEqual(response.status_code, 200, response.content)
        row = FaceLivenessChallenge.objects.get(pk=response.data["data"]["challenge_id"])
        self.assertEqual(row.staff_id, self.receptionist.pk)

    def test_verify_status_is_read_only_and_reports_enrolment(self):
        liveness = self._liveness_payload(
            "VERIFY_STATUS", SAME_FACE, {"email": self.worker.email}
        )
        response = self._terminal(
            {"action": "VERIFY_STATUS", "face_clock": "true", "email": self.worker.email,
             "face_probe": SAME_FACE, "face_liveness": liveness, "idempotency_key": "face-verify-1"},
            user=self.receptionist,
        )
        self.assertEqual(response.status_code, 200, response.content)
        data = response.data["data"]
        self.assertTrue(data["enrolled"])
        self.assertEqual(data["staff_id"], self.worker.pk)
        self.assertFalse(AttendanceRecord.objects.exists())
        self.assertFalse(TemporaryWorkstationCredential.objects.exists())

    def test_full_face_shift_at_the_desk_clock_in_break_out(self):
        clock_in = self._face_clock("CLOCK_IN", key="shift-in")
        self.assertEqual(clock_in.status_code, 200, clock_in.content)
        start_break = self._face_clock("BREAK_STARTED", key="shift-break")
        self.assertEqual(start_break.status_code, 200, start_break.content)
        end_break = self._face_clock("BREAK_ENDED", key="shift-break-end")
        self.assertEqual(end_break.status_code, 200, end_break.content)
        clock_out = self._face_clock("CLOCK_OUT", key="shift-out")
        self.assertEqual(clock_out.status_code, 200, clock_out.content)
        self.assertEqual(AttendanceRecord.objects.filter(staff=self.worker).count(), 1)
        record = AttendanceRecord.objects.get(staff=self.worker)
        self.assertIsNotNone(record.clock_out_at)
        self.assertEqual(record.verification_method, "FACE")
        self.assertFalse(
            TemporaryWorkstationCredential.objects.filter(staff=self.worker, session_active=True).exists()
        )

    def test_clock_out_without_an_open_record_is_refused(self):
        response = self._face_clock("CLOCK_OUT", key="shift-orphan")
        self.assertEqual(response.status_code, 400, response.content)

    @override_settings(STAFF_FACE_VERIFICATION_REQUIRED=True)
    def test_required_face_deployment_still_authenticates_at_the_desk(self):
        from apps.staff_operations.attendance_settings_models import AttendanceSettings

        settings_obj = AttendanceSettings.get_settings()
        settings_obj.enable_face = True
        settings_obj.save(update_fields=["enable_face", "updated_at"])
        response = self._face_clock(key="req-face")
        self.assertEqual(response.status_code, 200, response.content)
        rec = AttendanceRecord.objects.get(staff=self.worker)
        self.assertEqual(rec.verification_method, "FACE")

    def test_face_clock_does_not_consume_the_fingerprint_path(self):
        response = self._face_clock(key="face-only")
        self.assertEqual(response.status_code, 200, response.content)
        from apps.staff_operations.biometric_models import FingerprintVerificationAttempt

        self.assertFalse(FingerprintVerificationAttempt.objects.filter(staff=self.worker).exists())

    def test_issue_code_action_mints_a_code_after_face_passes(self):
        response = self._face_clock("ISSUE_CODE", key="face-issue-code")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.data["data"].get("access_code"))
        self.assertEqual(AttendanceRecord.objects.filter(staff=self.worker).count(), 1)

    def test_terminal_face_action_rejects_actions_outside_the_face_surface(self):
        response = self._terminal(
            {"action": "MANUAL_FALLBACK", "face_clock": "true",
             "idempotency_key": "face-manual", "email": self.worker.email},
            user=self.receptionist,
        )
        self.assertEqual(response.status_code, 400, response.content)


class ReceptionTerminalFaceChallengeScopingTests(BaseAPITestCase):
    """Issuance-side scoping of TERMINAL challenges for other members of staff."""

    def setUp(self):
        super().setUp()
        self.worker = make_staff("scope.worker@staff.dev", role=User.Role.HOUSEKEEPING)
        self.receptionist = make_staff("scope.desk@staff.dev", role=User.Role.RECEPTIONIST)
        self.manager = make_staff("scope.manager@staff.dev", role=User.Role.MANAGER)
        self.desk = Workstation.objects.create(
            name="Scope Desk", department=Workstation.Department.FRONT_DESK
        )
        self.desk_key = issue_desktop_key(self.desk)
        self.desk.save()
        self.desk_headers = {"HTTP_X_JONE_DESKTOP_KEY": self.desk_key}

    def _challenge(self, body, *, user, headers=None):
        self.auth(user)
        hdrs = self.desk_headers if headers is None else headers
        return self.client.post(CHALLENGE, body, format="json", **hdrs)

    def test_management_may_issue_a_terminal_challenge_for_a_colleague_off_desk(self):
        response = self._challenge(
            {"purpose": "TERMINAL", "action": "CLOCK_IN", "staff_id": self.worker.pk},
            user=self.manager, headers={},
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_receptionist_without_desk_key_is_refused_for_another_account(self):
        response = self._challenge(
            {"purpose": "TERMINAL", "action": "CLOCK_IN", "staff_id": self.worker.pk},
            user=self.receptionist, headers={},
        )
        self.assertEqual(response.status_code, 403, response.content)

    def test_terminal_challenge_action_is_recorded_on_the_row(self):
        response = self._challenge(
            {"purpose": "TERMINAL", "action": "BREAK_ENDED", "email": self.worker.email},
            user=self.receptionist,
        )
        self.assertEqual(response.status_code, 200, response.content)
        row = FaceLivenessChallenge.objects.get(pk=response.data["data"]["challenge_id"])
        self.assertEqual((row.purpose, row.action), ("TERMINAL", "BREAK_ENDED"))

    def test_identifiers_for_enroll_are_refused_not_silently_ignored(self):
        # Silently ignoring the identifier would issue an ENROLL challenge for
        # the operator while looking like one for the worker. Refused loudly.
        response = self._challenge(
            {"purpose": "ENROLL", "action": "", "email": self.worker.email},
            user=self.receptionist,
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(FaceLivenessChallenge.objects.filter(staff=self.worker).exists())

    def test_identifiers_for_clock_are_refused_not_silently_ignored(self):
        response = self._challenge(
            {"purpose": "CLOCK", "action": "CLOCK_IN", "email": self.worker.email},
            user=self.receptionist,
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(FaceLivenessChallenge.objects.filter(staff=self.worker).exists())

    def test_clock_purpose_keeps_the_existing_rules(self):
        response = self._challenge(
            {"purpose": "CLOCK", "action": "CLOCK_IN", "staff_id": self.worker.pk},
            user=self.receptionist,
        )
        self.assertEqual(response.status_code, 403, response.content)
