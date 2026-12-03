"""Server-side facial PAD/SFace integration tests.

The API tests mock the model inference boundary so they exercise the complete
enrollment/clock contract (challenge, PAD decision, SFace template, approval,
attendance, audit) without pretending a synthetic browser fixture is a real
camera. The model tests run the actual bundled ONNX networks on the official
OpenCV/MiniFASNet sample images: one live presentation and two attack images.
No physical webcam or front-desk hardware is claimed by this module.
"""
import base64
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apps.accounts.models import User
from apps.staff_operations.attendance_settings_models import AttendanceSettings
from apps.staff_operations.face_models import FaceTemplate, FaceVerificationAttempt
from apps.staff_operations.models import AttendanceRecord
from apps.staff_operations.services import face_pad_service, face_service

from .base import BaseAPITestCase
from .factories import make_staff
from .test_staff_face_verification import ENROLLED, OTHER_FACE, SAME_FACE, _liveness_payload

CLOCK = "/api/admin/staff-operations/attendance/clock/"
ENROLL = "/api/admin/staff-operations/face/enrollment/"

SFACE_A = [0.01] * 128
SFACE_B = [0.9] * 128


def _fake_pad_frames(count=3):
    return [
        {"t": 500 + index * 180, "image": "data:image/jpeg;base64,ZmFrZQ=="}
        for index in range(count)
    ]


def _pad_result(descriptor=None, score=0.97, method="MINIFASNET_V2"):
    return {
        "verified": True,
        "method": method,
        "score": score,
        "frame_scores": [score, score, score],
        "frame_count": 3,
        "sface_descriptor": list(descriptor if descriptor is not None else SFACE_A),
        "identity_frame": 0,
    }


class FacePadModelTests(SimpleTestCase):
    """Real ONNX smoke tests for the exact models shipped with the update."""

    fixtures_dir = Path(__file__).resolve().parent / "fixtures" / "face_pad"

    def _frames(self, name):
        payload = base64.b64encode((self.fixtures_dir / name).read_bytes()).decode("ascii")
        return [{"t": index * 180, "image": payload} for index in range(3)]

    def test_live_face_passes_pad_and_produces_sface_embedding(self):
        result = face_pad_service.analyse_capture(self._frames("live.jpg"))
        self.assertTrue(result["verified"])
        self.assertEqual(result["method"], "MINIFASNET_V2")
        self.assertGreaterEqual(result["score"], 0.60)
        self.assertEqual(len(result["sface_descriptor"]), 128)
        self.assertAlmostEqual(sum(v * v for v in result["sface_descriptor"]), 1.0, places=4)
        self.assertEqual(result["frame_count"], 3)

    def test_printed_or_replayed_face_is_rejected(self):
        for name in ("spoof_print.jpg", "spoof_replay.jpg"):
            with self.subTest(name=name):
                with self.assertRaises(face_pad_service.FacePadError) as caught:
                    face_pad_service.analyse_capture(self._frames(name))
                self.assertEqual(caught.exception.code, "PAD_SPOOF")

    def test_two_images_of_one_person_are_closer_than_a_different_person(self):
        models = face_pad_service._load_models()

        def descriptor(path):
            image = face_pad_service._decode_frame(
                base64.b64encode(path.read_bytes()).decode("ascii"), index=0
            )
            face = face_pad_service._detect_one(models, image, index=0)
            return face_pad_service._sface_descriptor(models, image, face)

        live = descriptor(self.fixtures_dir / "live.jpg")
        same = descriptor(self.fixtures_dir / "live.jpg")
        other = descriptor(self.fixtures_dir / "spoof_print.jpg")
        same_distance = face_service.distance(live, same)
        other_distance = face_service.distance(live, other)
        self.assertLess(same_distance, 0.01)
        self.assertGreater(other_distance, face_service.sface_match_threshold())


@override_settings(FACE_PAD_REQUIRED=True)
class FacePadApiIntegrationTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.worker = make_staff("pad-worker@staff.dev", role=User.Role.HOUSEKEEPING)
        self.other = make_staff("pad-other@staff.dev", role=User.Role.HOUSEKEEPING)
        self.manager = make_staff("pad-manager@staff.dev", role=User.Role.MANAGER)
        settings_obj = AttendanceSettings.get_settings()
        settings_obj.enable_face = True
        settings_obj.enable_self_attendance = False
        settings_obj.save(update_fields=["enable_face", "enable_self_attendance", "updated_at"])

    def _enroll(self, *, descriptor=ENROLLED, sface=SFACE_A, user=None):
        user = user or self.worker
        self.auth(user)
        payload = _liveness_payload(
            self.client, purpose="ENROLL", action="", descriptor=descriptor
        )
        payload["pad_frames"] = _fake_pad_frames()
        with mock.patch.object(
            face_pad_service, "analyse_capture", return_value=_pad_result(sface)
        ) as analyse:
            response = self.client.post(
                ENROLL, {"descriptor": descriptor, "face_liveness": payload}, format="json"
            )
        self.assertEqual(response.status_code, 201, response.content)
        analyse.assert_called_once()
        return response

    def _approve(self, template_id):
        self.auth(self.manager)
        response = self.client.post(
            f"/api/admin/staff-operations/face/enrollments/{template_id}/approve/",
            {"note": "PAD integration test approval"}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)

    def _clock(self, *, liveness, key, probe=SAME_FACE):
        self.auth(self.worker)
        return self.client.post(
            CLOCK,
            {
                "action": "CLOCK_IN", "face_probe": probe,
                "face_liveness": liveness, "idempotency_key": key,
            },
            format="json",
        )

    def _clock_payload(self, descriptor=SAME_FACE):
        self.auth(self.worker)
        payload = _liveness_payload(
            self.client, purpose="CLOCK", action="CLOCK_IN", descriptor=descriptor
        )
        payload["pad_frames"] = _fake_pad_frames()
        return payload

    def test_sface_template_is_enrolled_approved_and_used_for_clock(self):
        response = self._enroll()
        template = FaceTemplate.objects.get(pk=response.data["data"]["id"])
        self.assertEqual(template.model_version, face_service.SFACE_MODEL_VERSION)
        self.assertEqual(template.descriptor, SFACE_A)
        self.assertEqual(template.browser_descriptor, ENROLLED)
        self.assertNotIn("image", response.content.decode().lower())
        self._approve(template.pk)

        with mock.patch.object(
            face_pad_service, "analyse_capture", return_value=_pad_result(SFACE_A)
        ):
            clocked = self._clock(liveness=self._clock_payload(), key="pad-sface-clock")
        self.assertEqual(clocked.status_code, 201, clocked.content)
        record = AttendanceRecord.objects.get(staff=self.worker)
        self.assertEqual(record.verification_method, "FACE")
        attempt = FaceVerificationAttempt.objects.filter(
            staff=self.worker, outcome="VERIFIED"
        ).latest("created_at")
        self.assertTrue(attempt.pad_verified)
        self.assertAlmostEqual(attempt.pad_score, 0.97)
        self.assertTrue(attempt.liveness_verified)
        self.assertIn("MINIFASNET_V2", attempt.liveness_method)

    def test_spoof_is_refused_without_attendance_and_fresh_challenge_can_retry(self):
        self._enroll()
        self._approve(FaceTemplate.objects.get(staff=self.worker).pk)
        payload = self._clock_payload()
        with mock.patch.object(
            face_pad_service, "analyse_capture",
            side_effect=face_pad_service.FacePadError("PAD_SPOOF", "Printed or replayed face."),
        ):
            refused = self._clock(liveness=payload, key="pad-spoof")
        self.assertEqual(refused.status_code, 422, refused.content)
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())
        self.assertIn("Printed or replayed face", refused.data["message"])

        # A new one-time challenge (not the consumed one) can be retried.
        with mock.patch.object(
            face_pad_service, "analyse_capture", return_value=_pad_result(SFACE_A)
        ):
            retried = self._clock(liveness=self._clock_payload(), key="pad-spoof-retry")
        self.assertEqual(retried.status_code, 201, retried.content)

    def test_pad_unavailable_fails_closed_with_503_and_no_attendance(self):
        self._enroll()
        self._approve(FaceTemplate.objects.get(staff=self.worker).pk)
        with mock.patch.object(
            face_pad_service, "analyse_capture",
            side_effect=face_pad_service.FacePadError(
                "PAD_UNAVAILABLE", "Model unavailable", unavailable=True
            ),
        ):
            response = self._clock(liveness=self._clock_payload(), key="pad-unavailable")
        self.assertEqual(response.status_code, 503, response.content)
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())

    def test_different_sface_identity_cannot_clock(self):
        self._enroll()
        self._approve(FaceTemplate.objects.get(staff=self.worker).pk)
        with mock.patch.object(
            face_pad_service, "analyse_capture", return_value=_pad_result(SFACE_B)
        ):
            response = self._clock(
                liveness=self._clock_payload(), key="pad-wrong-face"
            )
        self.assertEqual(response.status_code, 422, response.content)
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())

    def test_duplicate_sface_identity_cannot_enroll_to_another_account(self):
        self._enroll()
        self._approve(FaceTemplate.objects.get(staff=self.worker).pk)
        self.auth(self.other)
        payload = _liveness_payload(
            self.client, purpose="ENROLL", action="", descriptor=OTHER_FACE
        )
        payload["pad_frames"] = _fake_pad_frames()
        with mock.patch.object(
            face_pad_service, "analyse_capture", return_value=_pad_result(SFACE_A)
        ):
            response = self.client.post(
                ENROLL, {"descriptor": OTHER_FACE, "face_liveness": payload}, format="json"
            )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("FACE_ALREADY_ENROLLED", response.content.decode())
        self.assertFalse(FaceTemplate.objects.filter(staff=self.other).exists())
