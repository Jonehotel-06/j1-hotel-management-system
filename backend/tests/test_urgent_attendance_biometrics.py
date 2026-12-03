from unittest import mock

from django.test import override_settings
from apps.staff_operations.attendance_settings_models import AttendanceSettings
from apps.staff_operations.models import AttendanceRecord
from tests.test_staff_face_verification import (
    SAME_FACE, OTHER_FACE, ENROLLED, CLOCK, _liveness_payload,
)
from tests.base import BaseAPITestCase
from tests.factories import make_staff
from apps.accounts.models import User
from apps.staff_operations.face_models import FaceTemplate
from apps.staff_operations.services import face_pad_service, face_service
from tests.test_staff_face_verification import Workstation, issue_desktop_key


@override_settings(STAFF_BIOMETRIC_VERIFICATION_REQUIRED=True, STAFF_FINGERPRINT_VERIFICATION_REQUIRED=False)
class EitherBiometricAttendanceTests(BaseAPITestCase):
    def setUp(self):
        super().setUp()
        self.worker = make_staff("either-worker@test.dev", role=User.Role.HOUSEKEEPING)
        self.manager = make_staff("either-manager@test.dev", role=User.Role.MANAGER)
        workstation = Workstation.objects.create(name="Either biometric desk", department=Workstation.Department.FRONT_DESK)
        self.desk_key = issue_desktop_key(workstation)
        workstation.save()
        template = FaceTemplate.objects.create(staff=self.worker, status="PENDING", descriptor=ENROLLED)
        face_service.approve_enrollment(template=template, approver=self.manager)
        settings = AttendanceSettings.get_settings()
        settings.enable_face = True
        settings.save(update_fields=['enable_face', 'updated_at'])

    def _clock(self, key, **extra):
        self.auth(self.worker)
        return self.client.post(CLOCK, {"action": "CLOCK_IN", "idempotency_key": key, **extra},
                                format="json", HTTP_X_JONE_DESKTOP_KEY=self.desk_key)

    def _liveness(self, action='CLOCK_IN', descriptor=SAME_FACE):
        self.auth(self.worker)
        payload = _liveness_payload(
            self.client, purpose='CLOCK', action=action, descriptor=descriptor,
        )
        payload['pad_frames'] = [
            {'t': 500 + index * 180, 'image': 'data:image/jpeg;base64,ZmFrZQ=='}
            for index in range(3)
        ]
        return payload

    def _clock_with_pad(self, **extra):
        # The model boundary is mocked; the API/contract under test is not.
        with mock.patch.object(
            face_pad_service, 'analyse_capture',
            return_value={
                'verified': True, 'method': 'MINIFASNET_V2', 'score': 0.97,
                'frame_scores': [0.97, 0.97, 0.97], 'frame_count': 3,
                'sface_descriptor': [0.01] * 128, 'identity_frame': 0,
            },
        ):
            return self._clock(**extra)

    def test_face_is_accepted_as_alternative_to_generic_biometric(self):
        response = self._clock_with_pad(
            face_probe=SAME_FACE, face_liveness=self._liveness(), key='either-match',
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(AttendanceRecord.objects.get(staff=self.worker).verification_method, 'FACE')

    def test_bad_face_and_missing_probe_are_rejected(self):
        # A valid liveness challenge proves a live capture; it must not make a
        # non-matching face acceptable.
        bad = self._clock_with_pad(
            face_probe=OTHER_FACE,
            face_liveness=self._liveness(descriptor=OTHER_FACE),
            key='either-bad',
        )
        self.assertEqual(bad.status_code, 422)
        # Descriptor-only submissions cannot bypass the liveness requirement.
        self.assertEqual(self._clock(face_probe=SAME_FACE, key='either-no-liveness').status_code, 422)
        self.assertEqual(self._clock(key='either-none').status_code, 422)
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())

    @override_settings(STAFF_FINGERPRINT_VERIFICATION_REQUIRED=True)
    def test_explicit_fingerprint_only_cannot_be_bypassed_with_face(self):
        response = self._clock(
            face_probe=SAME_FACE,
            face_liveness=self._liveness(),
            key='fingerprint-only',
        )
        self.assertEqual(response.status_code, 422)
        self.assertFalse(AttendanceRecord.objects.filter(staff=self.worker).exists())
