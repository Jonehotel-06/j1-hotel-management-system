"""Facial-verification records for staff attendance.

Privacy rules enforced here and in ``services/face_service.py``:
* Only a numeric face descriptor (a 128-number vector) is stored, never an image.
* Descriptors are cleared as soon as a template is rejected, revoked or expired.
* Attempt rows record the outcome code and distance only, never the probe.
"""
from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import TimeStampedModel


class FaceTemplate(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Awaiting approval"
        ACTIVE = "ACTIVE", "Active"
        REJECTED = "REJECTED", "Rejected"
        REVOKED = "REVOKED", "Revoked"
        EXPIRED = "EXPIRED", "Expired"

    staff = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="face_templates")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING, db_index=True)
    # The model that produced ``descriptor``. Existing rows use the original
    # browser face-api embedding (descriptor-128-v1). New camera enrollments
    # use OpenCV SFace (opencv-sface-128-v1), extracted server-side from the
    # verified live capture. The two embedding spaces are never compared.
    descriptor = models.JSONField(default=list, blank=True)
    model_version = models.CharField(max_length=40, default="descriptor-128-v1", db_index=True)
    # When a template uses SFace as its primary matcher, the browser's
    # face-api embedding is retained only to detect an attempted duplicate
    # enrollment against a legacy template. It is never returned by the API.
    browser_descriptor = models.JSONField(default=list, blank=True)
    requested_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="face_template_decisions")
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    decision_note = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        ordering = ["-requested_at", "-id"]
        indexes = [models.Index(fields=["staff", "status"], name="facetpl_staff_status_idx")]
        constraints = [
            # Database-level guarantee: at most one ACTIVE template per staff member.
            models.UniqueConstraint(fields=["staff"], condition=Q(status="ACTIVE"), name="one_active_face_template_per_staff"),
        ]

    def clear_descriptor(self):
        self.descriptor = []
        self.browser_descriptor = []

    @staticmethod
    def _enc_key() -> bytes:
        import hashlib
        raw = str(getattr(settings, "FACE_TEMPLATE_ENCRYPTION_KEY", "") or settings.SECRET_KEY or "jone-face-key")
        return hashlib.sha256(f"jone-face-tpl-v1:{raw}".encode("utf-8")).digest()

    @classmethod
    def encrypt_vector(cls, values) -> dict:
        import base64
        import hashlib
        import hmac
        import json
        import os

        if not values:
            return []
        payload = json.dumps([float(v) for v in values], separators=(",", ":")).encode("utf-8")
        nonce = os.urandom(16)
        key = cls._enc_key()
        keystream = bytearray()
        counter = 0
        while len(keystream) < len(payload):
            keystream.extend(hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest())
            counter += 1
        ct = bytes(a ^ b for a, b in zip(payload, keystream))
        tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()
        return {
            "v": 1,
            "n": base64.b64encode(nonce).decode("ascii"),
            "c": base64.b64encode(ct).decode("ascii"),
            "t": base64.b64encode(tag).decode("ascii"),
        }

    @classmethod
    def decrypt_vector(cls, stored) -> list[float]:
        import base64
        import hashlib
        import hmac
        import json

        if not stored:
            return []
        if isinstance(stored, list):
            return [float(v) for v in stored]
        if isinstance(stored, dict) and stored.get("v") == 1:
            nonce = base64.b64decode(stored["n"])
            ct = base64.b64decode(stored["c"])
            tag = base64.b64decode(stored["t"])
            key = cls._enc_key()
            expected = hmac.new(key, nonce + ct, hashlib.sha256).digest()
            if not hmac.compare_digest(tag, expected):
                raise ValueError("Face template integrity check failed.")
            keystream = bytearray()
            counter = 0
            while len(keystream) < len(ct):
                keystream.extend(hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest())
                counter += 1
            pt = bytes(a ^ b for a, b in zip(ct, keystream))
            return [float(v) for v in json.loads(pt.decode("utf-8"))]
        return []

    def set_descriptor(self, values):
        self.descriptor = self.encrypt_vector(values)

    def get_descriptor(self) -> list[float]:
        return self.decrypt_vector(self.descriptor)


class FaceVerificationAttempt(models.Model):
    staff = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="face_verification_attempts")
    action = models.CharField(max_length=20)
    outcome = models.CharField(max_length=24, db_index=True)
    distance = models.FloatField(null=True, blank=True)
    source_key = models.CharField(max_length=160, unique=True)
    # True only when the server validated a one-time challenge response for
    # this attempt. Legacy descriptor-only submissions remain distinguishable
    # in the audit trail instead of being silently presented as PAD-checked.
    liveness_verified = models.BooleanField(default=False, db_index=True)
    liveness_method = models.CharField(max_length=32, blank=True, default="")
    # PAD evidence is metadata only: a score and a boolean. The image frames
    # themselves are processed in memory and never written to disk or the DB.
    pad_verified = models.BooleanField(default=False, db_index=True)
    pad_score = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class StaffBiometricPreference(TimeStampedModel):
    """The attendance verification method a staff member last selected.

    This is a preference only. It never grants a capability and never bypasses
    the server-side global method switches, enrollment approval or workstation
    policy. Keeping it on the account (rather than only in browser storage) is
    what makes the selected method survive a refresh, a new browser session and
    another login on the same account.
    """

    class Method(models.TextChoices):
        FINGERPRINT = "FINGERPRINT", "Fingerprint Scanner"
        FACE = "FACE", "Facial Verification"

    staff = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="biometric_preference",
    )
    method = models.CharField(
        max_length=16,
        choices=Method.choices,
        default=Method.FINGERPRINT,
        db_index=True,
    )

    class Meta:
        verbose_name = "Staff biometric preference"
        verbose_name_plural = "Staff biometric preferences"

    def __str__(self):
        return f"{self.staff_id}: {self.method}"


class FaceLivenessChallenge(models.Model):
    """One-time, short-lived challenge for camera presentation-attack checks.

    The challenge nonce is stored only as a SHA-256 digest. The row never holds
    an image, a video frame, a face descriptor or reusable biometric material;
    it only binds a browser capture session to one staff member, one purpose and
    one attendance action for a short period. The response metrics are checked
    and discarded; no raw frame data is retained.
    """

    class Purpose(models.TextChoices):
        CLOCK = "CLOCK", "Self attendance"
        ENROLL = "ENROLL", "Facial enrollment"
        TERMINAL = "TERMINAL", "Reception terminal"

    staff = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="face_liveness_challenges",
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="face_liveness_challenges_requested",
    )
    purpose = models.CharField(max_length=12, choices=Purpose.choices, db_index=True)
    action = models.CharField(max_length=24, blank=True, default="", db_index=True)
    challenge = models.CharField(max_length=12)
    nonce_hash = models.CharField(max_length=64, unique=True)
    binding_hash = models.CharField(max_length=64, db_index=True)
    expires_at = models.DateTimeField(db_index=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["staff", "purpose", "expires_at"], name="facelive_staff_purpose_idx"),
        ]

    def __str__(self):
        return f"{self.staff_id}:{self.purpose}:{self.challenge}:{self.created_at:%Y-%m-%d %H:%M:%S}"
