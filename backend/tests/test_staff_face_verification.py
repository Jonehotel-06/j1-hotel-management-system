"""Facial verification for staff attendance: enrollment, clock gate, outcomes, retention.

Scope: descriptor matching against an approved enrollment plus the server-side
one-time liveness challenge. Descriptors and landmark sequences are synthetic
numeric fixtures, not camera images or a claim of physical-camera testing.
"""
from datetime import timedelta
from unittest import mock

from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.utils import timezone

from apps.accounts.desktop_policy import issue_desktop_key
from apps.accounts.models import User, Workstation
from apps.audit.models import AuditLog
from apps.staff_operations.face_models import (
    FaceLivenessChallenge, FaceTemplate, FaceVerificationAttempt,
)
from apps.staff_operations.models import AttendanceRecord
from apps.staff_operations.services import face_service

from .base import BaseAPITestCase
from .factories import make_staff

CLOCK = "/api/admin/staff-operations/attendance/clock/"
ENROLL = "/api/admin/staff-operations/face/enrollment/"
QUEUE = "/api/admin/staff-operations/face/enrollments/"
CHALLENGE = "/api/admin/staff-operations/face/liveness/challenge/"
METHOD = "/api/admin/staff-operations/biometrics/method/"

ENROLLED = [0.1] * 128
SAME_FACE = [0.1 + 0.001] * 128          # distance ~0.011
OTHER_FACE = [0.9] * 128                 # distance ~9.05


def _action(template_id, action):
    return f"/api/admin/staff-operations/face/enrollments/{template_id}/{action}/"


def _liveness_payload(client, *, purpose, action, descriptor, challenge_type=None):
    """Answer a real server challenge with a valid temporal descriptor sequence.

    These are numeric descriptor/landmark fixtures, not a claimed camera test.
    They exercise the same server nonce, gesture, timing, continuity and replay
    checks the browser must satisfy.
    """
    body = {"purpose": purpose, "action": action}
    response = client.post(CHALLENGE, body, format="json")
    assert response.status_code == 200, response.content
    challenge = response.data["data"]
    kind = challenge_type or challenge["challenge"]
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
    return {
        "challenge_id": challenge["challenge_id"],
        "nonce": challenge["nonce"],
        "duration_ms": 650,
        "final_descriptor": [float(value) + 0.00005 for value in descriptor],
        "sequence": sequence,
    }


class FaceEnrollmentWorkflowTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.worker = make_staff("face-worker@staff.dev", role=User.Role.HOUSEKEEPING)
        self.manager = make_staff("face-manager@staff.dev", role=User.Role.MANAGER)
        self.admin = make_staff("face-admin@staff.dev", role=User.Role.ADMIN)

    def _enroll_and_approve(self, user=None, descriptor=ENROLLED, approver=None):
        user = user or self.worker
        self.auth(user)
        response = self.client.post(ENROLL, {"descriptor": descriptor}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertNotIn("descriptor", response.content.decode())
        self.auth(approver or self.manager)
        approved = self.client.post(_action(response.data["data"]["id"], "approve"), {}, format="json")
        self.assertEqual(approved.status_code, 200, approved.content)
        return FaceTemplate.objects.get(pk=response.data["data"]["id"])

    def test_staff_request_is_pending_and_response_carries_no_biometric_values(self):
        self.auth(self.worker)
        response = self.client.post(ENROLL, {"descriptor": ENROLLED}, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["data"]["status"], "PENDING")
        # No biometric vector (or any numeric template) may be serialized.
        self.assertNotIn("descriptor", response.content.decode())
        self.assertNotIn("browser_descriptor", response.content.decode())
        status_response = self.client.get(ENROLL)
        self.assertFalse(status_response.data["data"]["enrolled"])

    def test_descriptor_validation_rejects_wrong_shape_and_types(self):
        self.auth(self.worker)
        bad_values = [
            [0.1] * 127, "not a list", [True] * 128, ["x"] * 128, [50.0] * 128,
        ]
        for value in bad_values:
            response = self.client.post(ENROLL, {"descriptor": value}, format="json")
            self.assertEqual(response.status_code, 400, value if not isinstance(value, list) else value[:2])
        self.assertFalse(FaceTemplate.objects.exists())

    def test_non_finite_descriptor_values_are_rejected_by_the_service(self):
        from django.core.exceptions import ValidationError as DjangoValidationError
        with self.assertRaises(DjangoValidationError):
            face_service.validate_descriptor([float("nan")] * 128)

    def test_staff_cannot_enrol_against_another_account_and_attempt_is_audited(self):
        with self.assertRaises(PermissionDenied):
            face_service.request_enrollment(staff=self.worker, actor=self.manager, descriptor=ENROLLED)
        self.assertFalse(FaceTemplate.objects.exists())
        self.assertTrue(AuditLog.objects.filter(action="FACE_ENROLLMENT_DENIED").exists())

    def test_self_approval_is_refused(self):
        self.auth(self.manager)
        response = self.client.post(ENROLL, {"descriptor": ENROLLED}, format="json")
        template_id = response.data["data"]["id"]
        refused = self.client.post(_action(template_id, "approve"), {}, format="json")
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(FaceTemplate.objects.get(pk=template_id).status, "PENDING")

    def test_worker_without_manage_capability_cannot_approve(self):
        self.auth(self.worker)
        response = self.client.post(ENROLL, {"descriptor": ENROLLED}, format="json")
        self.auth(self.worker)
        refused = self.client.post(_action(response.data["data"]["id"], "approve"), {}, format="json")
        self.assertEqual(refused.status_code, 403)

    def test_approval_sets_retention_expiry_and_is_audited(self):
        template = self._enroll_and_approve()
        self.assertEqual(template.status, "ACTIVE")
        self.assertIsNotNone(template.expires_at)
        self.assertEqual(template.decided_by_id, self.manager.pk)
        self.assertTrue(AuditLog.objects.filter(action="FACE_ENROLLMENT_APPROVED").exists())

    def test_new_approval_revokes_previous_and_database_allows_only_one_active(self):
        first = self._enroll_and_approve()
        second = self._enroll_and_approve(descriptor=OTHER_FACE, approver=self.admin)
        first.refresh_from_db()
        self.assertEqual(first.status, "REVOKED")
        self.assertEqual(first.descriptor, [])
        self.assertEqual(second.status, "ACTIVE")
        with self.assertRaises(IntegrityError), transaction.atomic():
            FaceTemplate.objects.create(staff=self.worker, status="ACTIVE", descriptor=ENROLLED)

    def test_second_pending_request_supersedes_first_pending(self):
        self.auth(self.worker)
        first = self.client.post(ENROLL, {"descriptor": ENROLLED}, format="json").data["data"]["id"]
        second = self.client.post(ENROLL, {"descriptor": SAME_FACE}, format="json").data["data"]["id"]
        self.assertEqual(FaceTemplate.objects.get(pk=first).status, "REJECTED")
        self.assertEqual(FaceTemplate.objects.get(pk=first).descriptor, [])
        self.assertEqual(FaceTemplate.objects.get(pk=second).status, "PENDING")

    def test_reject_and_revoke_clear_the_descriptor(self):
        self.auth(self.worker)
        pending = self.client.post(ENROLL, {"descriptor": ENROLLED}, format="json").data["data"]["id"]
        self.auth(self.manager)
        self.assertEqual(self.client.post(_action(pending, "reject"), {"note": "blurred"}, format="json").status_code, 200)
        rejected = FaceTemplate.objects.get(pk=pending)
        self.assertEqual((rejected.status, rejected.descriptor), ("REJECTED", []))
        active = self._enroll_and_approve()
        self.assertEqual(self.client.post(_action(active.pk, "revoke"), {}, format="json").status_code, 200)
        active.refresh_from_db()
        self.assertEqual((active.status, active.descriptor), ("REVOKED", []))

    def test_review_queue_requires_manage_capability_and_hides_descriptors(self):
        self.auth(self.worker)
        self.client.post(ENROLL, {"descriptor": ENROLLED}, format="json")
        self.assertEqual(self.client.get(QUEUE).status_code, 403)
        self.auth(self.manager)
        response = self.client.get(QUEUE, {"status": "pending"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["data"]), 1)
        self.assertNotIn("descriptor", response.content.decode())


class FaceClockGateTests(BaseAPITestCase):
    """Operational staff clock at the Receptionist Desktop (audit N4), so the
    clock requests here carry the desk key exactly as the desk browser does.
    What this class still pins is the FACE gate in front of the clock."""

    def setUp(self):
        super().setUp()
        self.worker = make_staff("face-clock@staff.dev", role=User.Role.HOUSEKEEPING)
        self.manager = make_staff("face-clock-mgr@staff.dev", role=User.Role.MANAGER)
        self.admin = make_staff("face-clock-admin@staff.dev", role=User.Role.ADMIN)
        self.workstation = Workstation.objects.create(
            name="Face Gate Desk", department=Workstation.Department.FRONT_DESK
        )
        self.desk_key = issue_desktop_key(self.workstation)
        self.workstation.save()
        self.template = self._active_template(ENROLLED)

    def _active_template(self, descriptor):
        t = FaceTemplate.objects.create(staff=self.worker, status="PENDING", descriptor=descriptor)
        face_service.approve_enrollment(template=t, approver=self.manager)
        return FaceTemplate.objects.get(pk=t.pk)

    def _clock(self, action="CLOCK_IN", key="k1", **extra):
        self.auth(self.worker)
        return self.client.post(
            CLOCK, {"action": action, "idempotency_key": key, **extra},
            format="json", HTTP_X_JONE_DESKTOP_KEY=self.desk_key,
        )

    def test_matching_probe_allows_clock_in_and_records_verified_attempt(self):
        response = self._clock(face_probe=SAME_FACE, idempotency_key="match-1")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(AttendanceRecord.objects.filter(staff=self.worker).count(), 1)
        attempt = FaceVerificationAttempt.objects.get(staff=self.worker)
        self.assertEqual(attempt.outcome, "VERIFIED")
        self.assertIsNotNone(attempt.distance)

    def test_non_matching_probe_refuses_and_writes_no_attendance(self):
        response = self._clock(face_probe=OTHER_FACE, idempotency_key="nomatch-1")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.data["code"], "FACE_VERIFICATION_FAILED")
        self.assertIn("NO_MATCH", response.data["message"])
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())
        self.assertEqual(FaceVerificationAttempt.objects.get(staff=self.worker).outcome, "NO_MATCH")
        self.assertNotIn("0.9", response.content.decode())

    def test_missing_enrollment_refuses_with_not_enrolled(self):
        self.template.delete()
        response = self._clock(face_probe=SAME_FACE, idempotency_key="none-1")
        self.assertEqual(response.status_code, 422)
        self.assertIn("NOT_ENROLLED", response.data["message"])
        self.assertFalse(AttendanceRecord.objects.exists())

    def test_expired_template_refuses_and_is_expired_by_the_check(self):
        FaceTemplate.objects.filter(pk=self.template.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        response = self._clock(face_probe=SAME_FACE, idempotency_key="exp-1")
        self.assertEqual(response.status_code, 422)
        self.assertIn("TEMPLATE_EXPIRED", response.data["message"])
        self.template.refresh_from_db()
        self.assertEqual((self.template.status, self.template.descriptor), ("EXPIRED", []))

    def test_malformed_probe_refuses_as_probe_invalid(self):
        response = self._clock(face_probe=[1, 2, 3], idempotency_key="bad-1")
        self.assertEqual(response.status_code, 422)
        self.assertIn("PROBE_INVALID", response.data["message"])
        self.assertFalse(AttendanceRecord.objects.exists())

    @override_settings(STAFF_FACE_VERIFICATION_REQUIRED=True)
    def test_required_mode_refuses_clock_without_probe(self):
        response = self._clock(idempotency_key="req-1")
        self.assertEqual(response.status_code, 422)
        self.assertIn("FACE_REQUIRED", response.data["message"])
        self.assertFalse(AttendanceRecord.objects.exists())

    def test_default_mode_keeps_existing_clock_behaviour_without_probe(self):
        response = self._clock(idempotency_key="legacy-1")
        self.assertEqual(response.status_code, 201)
        self.assertFalse(FaceVerificationAttempt.objects.exists())

    def test_repeated_request_with_same_key_returns_recorded_outcome_without_rematching(self):
        first = self._clock(face_probe=SAME_FACE, idempotency_key="idem-1")
        self.assertEqual(first.status_code, 201)
        with mock.patch.object(face_service, "distance", side_effect=AssertionError("must not re-match")):
            second = self._clock(face_probe=OTHER_FACE, idempotency_key="idem-1")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(FaceVerificationAttempt.objects.count(), 1)
        self.assertEqual(AttendanceRecord.objects.count(), 1)

    def test_clock_out_is_verified_the_same_way(self):
        self.assertEqual(self._clock(face_probe=SAME_FACE, idempotency_key="in-1").status_code, 201)
        refused = self._clock(action="CLOCK_OUT", face_probe=OTHER_FACE, idempotency_key="out-1")
        self.assertEqual(refused.status_code, 422)
        self.assertIsNone(AttendanceRecord.objects.get(staff=self.worker).clock_out_at)
        allowed = self._clock(action="CLOCK_OUT", face_probe=SAME_FACE, idempotency_key="out-2")
        self.assertEqual(allowed.status_code, 201, allowed.content)

    def test_manual_fallback_requires_supervisor_own_shift_and_reason(self):
        self.auth(self.worker)
        denied = self.client.post(CLOCK, {"action": "CLOCK_IN", "idempotency_key": "man-w",
                                          "manual_override_reason": "Camera broken at desk"}, format="json")
        self.assertEqual(denied.status_code, 403)
        self.assertFalse(AttendanceRecord.objects.exists())

        self.auth(self.manager)
        short = self.client.post(CLOCK, {"action": "CLOCK_IN", "idempotency_key": "man-s",
                                         "manual_override_reason": "x"}, format="json")
        self.assertEqual(short.status_code, 400)

    def test_supervisor_manual_fallback_is_recorded_and_audited(self):
        self.auth(self.manager)
        response = self.client.post(CLOCK, {"action": "CLOCK_IN", "idempotency_key": "man-ok",
                                            "manual_override_reason": "Camera unavailable at the front desk"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(FaceVerificationAttempt.objects.get().outcome, "MANUAL_OVERRIDE")
        self.assertTrue(AuditLog.objects.filter(action="ATTENDANCE_MANUAL_OVERRIDE").exists())

    def test_refused_attempt_is_audited_without_biometric_content(self):
        self._clock(face_probe=OTHER_FACE, idempotency_key="audit-1")
        row = AuditLog.objects.filter(action="ATTENDANCE_FACE_REFUSED").first()
        self.assertIsNotNone(row)
        self.assertNotIn("0.9", str(row.metadata))


class FaceRetentionTests(BaseAPITestCase):
    def test_retention_command_expires_due_templates_and_deletes_old_attempts(self):
        worker = make_staff("face-retain@staff.dev", role=User.Role.HOUSEKEEPING)
        due = FaceTemplate.objects.create(staff=worker, status="ACTIVE", descriptor=[0.1] * 128,
                                          expires_at=timezone.now() - timedelta(days=1))
        old = FaceVerificationAttempt.objects.create(staff=worker, action="CLOCK_IN", outcome="NO_MATCH", source_key="old-1")
        FaceVerificationAttempt.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=400))
        recent = FaceVerificationAttempt.objects.create(staff=worker, action="CLOCK_IN", outcome="VERIFIED", source_key="new-1")
        call_command("purge_face_data", stdout=mock.Mock())
        due.refresh_from_db()
        self.assertEqual((due.status, due.descriptor), ("EXPIRED", []))
        self.assertFalse(FaceVerificationAttempt.objects.filter(pk=old.pk).exists())
        self.assertTrue(FaceVerificationAttempt.objects.filter(pk=recent.pk).exists())


class FaceAttendanceSettingsAndSupervisedEnrollmentTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.worker = make_staff("face-mobile@staff.dev", role=User.Role.HOUSEKEEPING)
        self.manager = make_staff("face-mgr@staff.dev", role=User.Role.GENERAL_MANAGER)
        self.admin = make_staff("face-admin@staff.dev", role=User.Role.ADMIN)

    def test_supervised_staff_face_enrollment_and_maker_checker_approval(self):
        staff_url = f"/api/admin/staff-operations/face/staff/{self.worker.pk}/"
        self.auth(self.manager)
        res = self.client.post(staff_url, {"action": "enroll", "descriptor": ENROLLED}, format="json")
        self.assertEqual(res.status_code, 201, res.content)
        tpl_id = res.json()["data"]["id"]

        status_res = self.client.get(staff_url)
        self.assertEqual(status_res.status_code, 200)
        self.assertFalse(status_res.json()["data"]["enrolled"])
        self.assertEqual(status_res.json()["data"]["latest"]["status"], "PENDING")

        # Approve via queue action
        approve_res = self.client.post(_action(tpl_id, "approve"), {"note": "Verified in person"}, format="json")
        self.assertEqual(approve_res.status_code, 200, approve_res.content)

        status_after = self.client.get(staff_url)
        self.assertTrue(status_after.json()["data"]["enrolled"])

        # Revoke via staff endpoint
        revoke_res = self.client.post(staff_url, {"action": "revoke", "note": "Re-enrolling"}, format="json")
        self.assertEqual(revoke_res.status_code, 200, revoke_res.content)
        self.assertEqual(FaceTemplate.objects.get(pk=tpl_id).status, "REVOKED")

    @override_settings(FACE_PAD_REQUIRED=False)
    def test_enable_face_in_attendance_settings_allows_mobile_self_clock_with_valid_face_probe(self):
        from apps.staff_operations.attendance_settings_models import AttendanceSettings

        settings_obj = AttendanceSettings.get_settings()
        settings_obj.enable_self_attendance = False
        settings_obj.enable_face = True
        settings_obj.save(update_fields=["enable_self_attendance", "enable_face", "updated_at"])

        FaceTemplate.objects.create(
            staff=self.worker,
            status=FaceTemplate.Status.ACTIVE,
            descriptor=ENROLLED,
            decided_by=self.manager,
            decided_at=timezone.now(),
        )

        # Mobile worker without any workstation header can clock in using a
        # matching face probe and a genuine server-verified motion challenge.
        self.auth(self.worker)
        bad_probe = self.client.post(
            CLOCK,
            {
                "action": "CLOCK_IN",
                "face_probe": OTHER_FACE,
                "face_liveness": _liveness_payload(
                    self.client, purpose="CLOCK", action="CLOCK_IN", descriptor=OTHER_FACE
                ),
                "idempotency_key": "mob-face-bad",
            },
            format="json",
        )
        self.assertEqual(bad_probe.status_code, 422)
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())

        ok_liveness = _liveness_payload(
            self.client, purpose="CLOCK", action="CLOCK_IN", descriptor=SAME_FACE
        )
        ok_probe = self.client.post(
            CLOCK,
            {
                "action": "CLOCK_IN",
                "face_probe": SAME_FACE,
                "face_liveness": ok_liveness,
                "idempotency_key": "mob-face-ok",
            },
            format="json",
        )
        self.assertEqual(ok_probe.status_code, 201, ok_probe.content)
        rec = AttendanceRecord.objects.get(staff=self.worker)
        self.assertEqual(rec.verification_method, "FACE")
        attempt = FaceVerificationAttempt.objects.get(staff=self.worker, outcome="VERIFIED")
        self.assertTrue(attempt.liveness_verified)
        self.assertEqual(attempt.liveness_method, "CHALLENGE")

        # Replaying the same one-time challenge with a new idempotency key is
        # refused and cannot create a second attendance record.
        replay = self.client.post(
            CLOCK,
            {
                "action": "CLOCK_OUT",
                "face_probe": SAME_FACE,
                "face_liveness": ok_liveness,
                "idempotency_key": "mob-face-replay",
            },
            format="json",
        )
        self.assertEqual(replay.status_code, 422)
        self.assertEqual(AttendanceRecord.objects.filter(staff=self.worker).count(), 1)


class BiometricMethodPreferenceTests(BaseAPITestCase):
    """The method selector is a per-account preference with admin-only availability."""

    def setUp(self):
        super().setUp()
        from apps.staff_operations.attendance_settings_models import AttendanceSettings
        self.worker = make_staff("method-worker@staff.dev", role=User.Role.HOUSEKEEPING)
        self.manager = make_staff("method-manager@staff.dev", role=User.Role.MANAGER)
        self.admin = make_staff("method-admin@staff.dev", role=User.Role.ADMIN)
        settings_obj = AttendanceSettings.get_settings()
        settings_obj.enable_fingerprint = True
        settings_obj.enable_face = True
        settings_obj.save(update_fields=["enable_fingerprint", "enable_face", "updated_at"])

    def test_choice_is_saved_on_the_account_and_restored_after_reauth(self):
        self.auth(self.worker)
        initial = self.client.get(METHOD)
        self.assertEqual(initial.status_code, 200, initial.content)
        self.assertEqual(initial.data["data"]["selected_method"], "FINGERPRINT")
        self.assertEqual(
            {row["code"] for row in initial.data["data"]["methods"]},
            {"FINGERPRINT", "FACE"},
        )
        saved = self.client.patch(METHOD, {"method": "FACE"}, format="json")
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(saved.data["data"]["selected_method"], "FACE")
        self.assertTrue(
            AuditLog.objects.filter(
                action="BIOMETRIC_METHOD_SELECTED", metadata__method="FACE",
            ).exists()
        )
        # A fresh authenticated session reads the account row, not a cookie or
        # browser-local value.
        self.auth(self.worker)
        restored = self.client.get(METHOD)
        self.assertEqual(restored.data["data"]["selected_method"], "FACE")

    def test_disabled_method_and_cross_account_selection_are_refused(self):
        from apps.staff_operations.attendance_settings_models import AttendanceSettings
        settings_obj = AttendanceSettings.get_settings()
        settings_obj.enable_face = False
        settings_obj.save(update_fields=["enable_face", "updated_at"])
        self.auth(self.worker)
        disabled = self.client.patch(METHOD, {"method": "FACE"}, format="json")
        self.assertEqual(disabled.status_code, 400)
        other = self.client.get(METHOD, {"staff_id": self.admin.pk})
        self.assertEqual(other.status_code, 403)
        # The same action is available to an attendance manager and is still
        # constrained by the target account's enabled methods.
        self.auth(self.manager)
        managed = self.client.patch(
            METHOD, {"staff_id": self.worker.pk, "method": "FINGERPRINT"}, format="json",
        )
        self.assertEqual(managed.status_code, 200, managed.content)

    def test_only_admin_can_change_method_availability(self):
        self.auth(self.manager)
        denied = self.client.patch(
            "/api/admin/staff-operations/attendance-settings/",
            {"enable_face": False}, format="json",
        )
        self.assertEqual(denied.status_code, 403)
        self.auth(self.worker)
        denied_worker = self.client.patch(
            "/api/admin/staff-operations/attendance-settings/",
            {"enable_face": False}, format="json",
        )
        self.assertEqual(denied_worker.status_code, 403)
        self.auth(self.admin)
        allowed = self.client.patch(
            "/api/admin/staff-operations/attendance-settings/",
            {"enable_face": False}, format="json",
        )
        self.assertEqual(allowed.status_code, 200, allowed.content)


# These tests exercise the synthetic temporal gesture protocol. Real image
# presentation-attack detection is covered separately against the bundled
# YuNet/MiniFASNetV2/SFace models; a synthetic landmark sequence is not a
# camera image and therefore cannot satisfy the PAD pipeline.
@override_settings(FACE_PAD_REQUIRED=False)
class FacialLivenessSecurityTests(BaseAPITestCase):
    """Nonce, session, gesture, expiry and replay checks are server-side."""

    def setUp(self):
        super().setUp()
        from apps.staff_operations.attendance_settings_models import AttendanceSettings
        self.worker = make_staff("live-worker@staff.dev", role=User.Role.HOUSEKEEPING)
        self.other = make_staff("live-other@staff.dev", role=User.Role.HOUSEKEEPING)
        self.manager = make_staff("live-manager@staff.dev", role=User.Role.MANAGER)
        self.workstation = Workstation.objects.create(
            name="Liveness Desk", department=Workstation.Department.FRONT_DESK,
        )
        self.desk_key = issue_desktop_key(self.workstation)
        self.workstation.save()
        settings_obj = AttendanceSettings.get_settings()
        settings_obj.enable_face = True
        settings_obj.save(update_fields=["enable_face", "updated_at"])
        self.template = FaceTemplate.objects.create(
            staff=self.worker, status=FaceTemplate.Status.PENDING, descriptor=ENROLLED,
        )
        face_service.approve_enrollment(template=self.template, approver=self.manager)

    def _payload(self, descriptor=SAME_FACE, action="CLOCK_IN", challenge_type=None):
        self.auth(self.worker)
        return _liveness_payload(
            self.client, purpose="CLOCK", action=action,
            descriptor=descriptor, challenge_type=challenge_type,
        )

    def _clock(self, payload, *, key="live-clock", probe=SAME_FACE, action="CLOCK_IN"):
        self.auth(self.worker)
        body = {"action": action, "idempotency_key": key, "face_probe": probe}
        if payload is not None:
            body["face_liveness"] = payload
        return self.client.post(
            CLOCK, body, format="json", HTTP_X_JONE_DESKTOP_KEY=self.desk_key,
        )

    def test_tampered_nonce_is_refused_without_attendance(self):
        payload = self._payload()
        payload["nonce"] = "0" * 64
        response = self._clock(payload)
        self.assertEqual(response.status_code, 422)
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())

    def test_challenge_cannot_be_used_by_another_account(self):
        payload = self._payload()
        self.auth(self.other)
        response = self.client.post(
            CLOCK,
            {"action": "CLOCK_IN", "idempotency_key": "other-live",
             "face_probe": SAME_FACE, "face_liveness": payload},
            format="json",
        )
        self.assertEqual(response.status_code, 422)
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.other).exists())

    def test_expired_challenge_is_refused(self):
        payload = self._payload()
        FaceLivenessChallenge.objects.filter(pk=payload["challenge_id"]).update(
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        response = self._clock(payload)
        self.assertEqual(response.status_code, 422)
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())

    def test_liveness_face_must_be_the_face_submitted_for_matching(self):
        # Complete a genuine challenge with one face, then submit a different
        # descriptor as the attendance probe. The server must not accept the
        # challenge as proof for that other descriptor.
        payload = self._payload(descriptor=OTHER_FACE)
        response = self._clock(payload, probe=SAME_FACE, key="live-identity-swap")
        self.assertEqual(response.status_code, 422)
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())

    def test_failed_gesture_leaves_no_attendance_and_a_new_challenge_can_retry(self):
        payload = self._payload()
        for frame in payload["sequence"]:
            frame["eye_aspect"] = 0.30  # no blink/turn/nod motion
            frame["yaw"] = 0.0
            frame["pitch"] = 0.80
        failed = self._clock(payload, key="live-bad-gesture")
        self.assertEqual(failed.status_code, 422)
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())
        retry = self._clock(self._payload(), key="live-retry")
        self.assertEqual(retry.status_code, 201, retry.content)
        self.assertEqual(AttendanceRecord.objects.filter(staff=self.worker).count(), 1)


@override_settings(FACE_PAD_REQUIRED=False)
class FaceEnrollmentConflictTests(BaseAPITestCase):
    """One human face cannot be enrolled against two staff accounts."""

    def setUp(self):
        super().setUp()
        from apps.staff_operations.attendance_settings_models import AttendanceSettings
        self.worker = make_staff("dup-worker@staff.dev", role=User.Role.HOUSEKEEPING)
        self.other = make_staff("dup-other@staff.dev", role=User.Role.HOUSEKEEPING)
        self.manager = make_staff("dup-manager@staff.dev", role=User.Role.MANAGER)
        settings_obj = AttendanceSettings.get_settings()
        settings_obj.enable_face = True
        settings_obj.save(update_fields=["enable_face", "updated_at"])

    def _enroll(self, user, descriptor=ENROLLED):
        self.auth(user)
        liveness = _liveness_payload(
            self.client, purpose="ENROLL", action="", descriptor=descriptor,
        )
        return self.client.post(
            ENROLL,
            {"descriptor": descriptor, "face_liveness": liveness},
            format="json",
        )

    def _approve(self, template_id):
        self.auth(self.manager)
        return self.client.post(_action(template_id, "approve"), {}, format="json")

    def test_duplicate_active_face_is_refused_for_another_account(self):
        first = self._enroll(self.worker)
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(self._approve(first.data["data"]["id"]).status_code, 200)
        duplicate = self._enroll(self.other)
        self.assertEqual(duplicate.status_code, 400, duplicate.content)
        self.assertIn("already enrolled", duplicate.content.decode())
        self.assertFalse(FaceTemplate.objects.filter(staff=self.other).exists())
        self.assertTrue(AuditLog.objects.filter(action="FACE_ENROLLMENT_CONFLICT").exists())

    def test_enrollment_liveness_must_match_the_submitted_descriptor(self):
        self.auth(self.worker)
        liveness = _liveness_payload(
            self.client, purpose="ENROLL", action="", descriptor=OTHER_FACE,
        )
        response = self.client.post(
            ENROLL,
            {"descriptor": ENROLLED, "face_liveness": liveness},
            format="json",
        )
        self.assertEqual(response.status_code, 422, response.content)
        self.assertFalse(FaceTemplate.objects.filter(staff=self.worker).exists())

    def test_same_account_can_replace_its_own_enrollment(self):
        first = self._enroll(self.worker)
        self._approve(first.data["data"]["id"])
        replacement = self._enroll(self.worker, descriptor=SAME_FACE)
        self.assertEqual(replacement.status_code, 201, replacement.content)
        self.assertEqual(self._approve(replacement.data["data"]["id"]).status_code, 200)
        old = FaceTemplate.objects.get(pk=first.data["data"]["id"])
        self.assertEqual((old.status, old.descriptor), (FaceTemplate.Status.REVOKED, []))
        self.assertTrue(
            FaceTemplate.objects.filter(
                staff=self.worker, status=FaceTemplate.Status.ACTIVE,
            ).exists()
        )

    def test_approval_rechecks_conflict_for_preexisting_pending_rows(self):
        # Simulate two captures taken while neither account had an active
        # template, then approve them in sequence. The second approval must
        # still refuse instead of activating the same face twice.
        first = FaceTemplate.objects.create(
            staff=self.worker, status=FaceTemplate.Status.PENDING, descriptor=ENROLLED,
        )
        second = FaceTemplate.objects.create(
            staff=self.other, status=FaceTemplate.Status.PENDING, descriptor=ENROLLED,
        )
        self.assertEqual(self._approve(first.pk).status_code, 200)
        refused = self._approve(second.pk)
        self.assertEqual(refused.status_code, 400, refused.content)
        second.refresh_from_db()
        self.assertEqual(second.status, FaceTemplate.Status.PENDING)
        self.assertFalse(
            FaceTemplate.objects.filter(
                staff=self.other, status=FaceTemplate.Status.ACTIVE,
            ).exists()
        )

    def test_authorized_manager_can_revoke_for_replacement(self):
        first = self._enroll(self.worker)
        self._approve(first.data["data"]["id"])
        self.auth(self.manager)
        revoked = self.client.post(
            "/api/admin/staff-operations/face/staff/%s/" % self.worker.pk,
            {"action": "revoke", "note": "Replacing enrollment after review"},
            format="json",
        )
        self.assertEqual(revoked.status_code, 200, revoked.content)
        enrolled = self._enroll(self.other)
        self.assertEqual(enrolled.status_code, 201, enrolled.content)


class FaceCapturePolicyTests(BaseAPITestCase):
    """The browser capture policy issued with a challenge.

    Regression: the client used to reject a real face at a 0.72 detector score
    ("Face detection confidence is too low 68%"). The server now issues the
    operating point, so the policy cannot drift between the modal and the API.
    Identity matching, liveness and PAD are NOT part of this policy.
    """

    def setUp(self):
        super().setUp()
        self.staff = make_staff("policy@staff.dev", role=User.Role.RECEPTIONIST)
        self.auth(self.staff)

    def _challenge(self):
        response = self.client.post(CHALLENGE, {"purpose": "ENROLL"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["data"]

    def test_challenge_carries_the_detector_operating_point(self):
        data = self._challenge()
        self.assertEqual(data["detector_score_threshold"], 0.58)
        self.assertEqual(data["min_detector_score"], 0.58)
        self.assertEqual(data["confident_detector_score"], 0.72)
        self.assertEqual(data["confident_frames_required"], 4)
        self.assertEqual(data["fallback_frames_required"], 6)
        self.assertEqual(data["fallback_average_score"], 0.64)

    def test_the_admission_floor_is_below_the_measured_68_percent_case(self):
        """A real 68% detection must reach the multi-frame gate, not be vetoed."""
        data = self._challenge()
        self.assertLess(data["min_detector_score"], 0.68)
        self.assertLessEqual(data["confident_detector_score"], 0.72)

    def test_policy_values_are_bounded_and_cannot_disable_checks(self):
        with override_settings(
            FACE_DETECTOR_SCORE_THRESHOLD=0.0,
            FACE_DETECTOR_CONFIDENT_SCORE=0.0,
            FACE_DETECTOR_FALLBACK_AVERAGE=0.0,
            FACE_DETECTOR_FALLBACK_FRAMES=0,
            FACE_DETECTOR_CONFIDENT_FRAMES=0,
        ):
            policy = face_service.capture_policy()
        # A misconfigured setting must not become "accept everything".
        self.assertGreaterEqual(policy["min_detector_score"], 0.30)
        self.assertGreaterEqual(policy["confident_detector_score"], policy["min_detector_score"])
        self.assertGreaterEqual(policy["fallback_average_score"], policy["min_detector_score"])
        self.assertLessEqual(policy["fallback_average_score"], policy["confident_detector_score"])
        self.assertGreaterEqual(policy["confident_frames_required"], 1)
        self.assertGreaterEqual(policy["fallback_frames_required"], 2)

    def test_identity_gates_are_unchanged(self):
        """Restoring detection must not touch the identity/PAD controls."""
        self.assertEqual(face_service.match_threshold(), 0.5)
        self.assertEqual(face_service.sface_match_threshold(), 1.128)
        self.assertEqual(face_service.sface_duplicate_threshold(), 1.05)
        # PAD is only required while facial verification itself is enabled;
        # assert the policy, not a particular deployment's switch position.
        self.assertEqual(
            face_service.pad_required(),
            face_service.liveness_required() and face_service.pad_required(),
        )
        self.assertEqual(face_service.LIVENESS_IDENTITY_MAX_DISTANCE, 0.05)
        self.assertEqual(face_service.MIN_LIVENESS_FRAMES, 4)
