"""Facial verification for staff attendance.

Two embedding generations are supported without ever comparing vectors from
different model spaces:

* legacy templates (``descriptor-128-v1``) keep their original browser
  face-api descriptor and server-side Euclidean matching;
* new camera enrollments (``opencv-sface-128-v1``) use an SFace descriptor
  extracted on the server from a capture that also passed MiniFASNetV2
  presentation-attack detection.

No camera image is stored by either path.

Rules:
* Enrollment is self-service to request, and must be approved by a different
  user holding ``attendance.manage``. A staff member can never enrol against
  another account.
* Only one ACTIVE template per staff member (DB constraint + service lock).
* A probe that does not match, is not enrolled, or is expired never creates an
  attendance record. Every verification attempt is logged with its outcome.
* Manual fallback needs ``attendance.manage`` on the clocking account itself, and a
  reason (the clock endpoint is self-only). It is audited as ATTENDANCE_MANUAL_OVERRIDE.
* Repeating a clock request with the same idempotency key returns the recorded
  verification outcome rather than matching again.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import secrets
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models, transaction
from django.utils import timezone

from apps.accounts.capabilities import has_capability
from apps.core.approvals import override_note, require_independent_approver
from apps.accounts.models import User
from apps.audit.services import log_action

from ..face_models import FaceTemplate, FaceVerificationAttempt

DESCRIPTOR_LENGTH = 128
MIN_MANUAL_REASON_LENGTH = 10
FACE_API_MODEL_VERSION = "descriptor-128-v1"
SFACE_MODEL_VERSION = "opencv-sface-128-v1"
LIVENESS_CHALLENGES = ("BLINK", "TURN", "NOD")
MIN_LIVENESS_FRAMES = 4
MAX_LIVENESS_FRAMES = 24
MIN_LIVENESS_DURATION_MS = 450
MAX_LIVENESS_DURATION_MS = 120_000
LIVENESS_IDENTITY_MAX_DISTANCE = 0.05

# ---------------------------------------------------------------------------
# Camera detector operating point sent to the browser with each challenge.
#
# These describe the CLIENT face detector (TinyFaceDetector at inputSize 320),
# not identity matching. They are issued by the server so the capture policy is
# versioned in one place and cannot drift between the modal and the API:
#   * ``detector_score_threshold`` — admission floor for one frame. 0.72 was
#     rejecting real staff because TinyFaceDetector routinely scores ordinary,
#     well-lit faces at 0.60-0.72 ("confidence is too low (68%)"). The floor now
#     matches the detector's own 0.5 confidence default with headroom for a
#     compressed webcam frame.
#   * ``min_detector_score`` — a frame below this carries no evidence and is
#     treated as "no face", never as a failed identity check.
#   * ``confident_detector_score`` / ``confident_frames_required`` — the
#     evidence rule: a run of consecutive frames at the ORIGINAL 0.72 level.
#   * ``fallback_frames_required`` / ``fallback_average_score`` — the graded
#     rule for the reported case: twice as many consecutive frames averaging
#     >= 0.64. Both rules are enforced on a single continuous streak.
# Identity matching, the liveness gesture, PAD and the SFace threshold are not
# affected by any of these values.
# ---------------------------------------------------------------------------
DEFAULT_DETECTOR_SCORE_THRESHOLD = 0.58
DEFAULT_MIN_DETECTOR_SCORE = 0.58
DEFAULT_CONFIDENT_DETECTOR_SCORE = 0.72
DEFAULT_CONFIDENT_FRAMES_REQUIRED = 4
DEFAULT_FALLBACK_FRAMES_REQUIRED = 6
DEFAULT_FALLBACK_AVERAGE_SCORE = 0.64


def _setting_float(name: str, default: float) -> float:
    from django.conf import settings

    try:
        return float(getattr(settings, name, default))
    except (TypeError, ValueError):
        return float(default)


def _setting_int(name: str, default: int) -> int:
    from django.conf import settings

    try:
        return int(getattr(settings, name, default))
    except (TypeError, ValueError):
        return int(default)


def capture_policy() -> dict:
    """The browser capture policy, bounded so a bad setting cannot disable checks."""
    threshold = min(max(_setting_float("FACE_DETECTOR_SCORE_THRESHOLD", DEFAULT_DETECTOR_SCORE_THRESHOLD), 0.30), 0.95)
    confident = min(max(_setting_float("FACE_DETECTOR_CONFIDENT_SCORE", DEFAULT_CONFIDENT_DETECTOR_SCORE), threshold), 0.99)
    fallback_average = min(max(_setting_float("FACE_DETECTOR_FALLBACK_AVERAGE", DEFAULT_FALLBACK_AVERAGE_SCORE), threshold), confident)
    return {
        "detector_score_threshold": round(threshold, 4),
        "min_detector_score": round(threshold, 4),
        "confident_detector_score": round(confident, 4),
        "confident_frames_required": max(_setting_int("FACE_DETECTOR_CONFIDENT_FRAMES", DEFAULT_CONFIDENT_FRAMES_REQUIRED), 1),
        "fallback_frames_required": max(_setting_int("FACE_DETECTOR_FALLBACK_FRAMES", DEFAULT_FALLBACK_FRAMES_REQUIRED), 2),
        "fallback_average_score": round(fallback_average, 4),
    }


class FaceOutcome:
    VERIFIED = "VERIFIED"
    MANUAL_OVERRIDE = "MANUAL_OVERRIDE"
    NOT_ENROLLED = "NOT_ENROLLED"
    TEMPLATE_EXPIRED = "TEMPLATE_EXPIRED"
    NO_MATCH = "NO_MATCH"
    PROBE_INVALID = "PROBE_INVALID"
    FACE_REQUIRED = "FACE_REQUIRED"
    LIVENESS_REQUIRED = "LIVENESS_REQUIRED"
    LIVENESS_FAILED = "LIVENESS_FAILED"
    LIVENESS_EXPIRED = "LIVENESS_EXPIRED"

    PASSING = frozenset({VERIFIED, MANUAL_OVERRIDE})


class FaceLivenessFailure(Exception):
    """A one-time challenge or its response could not be accepted."""

    def __init__(self, code: str, message: str, *, expired: bool = False, unavailable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.unavailable = bool(unavailable)
        self.outcome = FaceOutcome.LIVENESS_EXPIRED if expired else FaceOutcome.LIVENESS_FAILED


def face_verification_required() -> bool:
    if bool(getattr(settings, "STAFF_FACE_VERIFICATION_REQUIRED", False)):
        return True
    try:
        from ..attendance_settings_models import AttendanceSettings

        return bool(AttendanceSettings.get_settings().enable_face)
    except Exception:
        return False


def match_threshold() -> float:
    return float(getattr(settings, "FACE_MATCH_MAX_DISTANCE", 0.5))


def sface_match_threshold() -> float:
    """OpenCV SFace's documented same-identity L2 threshold."""
    return float(getattr(settings, "FACE_SFACE_MAX_DISTANCE", 1.128))


def sface_duplicate_threshold() -> float:
    return float(getattr(settings, "FACE_SFACE_DUPLICATE_MAX_DISTANCE", 1.05))


def pad_required() -> bool:
    """Image-based PAD is required for facial flows unless explicitly disabled."""
    if not liveness_required():
        return False
    return bool(getattr(settings, "FACE_PAD_REQUIRED", True))


def retention_days() -> int:
    return int(getattr(settings, "FACE_TEMPLATE_RETENTION_DAYS", 365))


def liveness_required() -> bool:
    """Whether descriptor-only (non-challenge) face submissions are refused.

    The production browser always performs the challenge. This switch lets a
    deployment that has completed its front-desk camera testing reject legacy
    descriptor-only API clients as well; it is kept separate from
    ``STAFF_FACE_VERIFICATION_REQUIRED`` so existing attendance integrations do
    not break silently when the camera flow is released.
    """
    configured = getattr(settings, "FACE_LIVENESS_REQUIRED", "")
    if isinstance(configured, bool):
        return configured
    text = str(configured or "").strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    if bool(getattr(settings, "STAFF_FACE_VERIFICATION_REQUIRED", False)):
        return True
    try:
        from ..attendance_settings_models import AttendanceSettings

        return bool(AttendanceSettings.get_settings().enable_face)
    except Exception:
        return False


def liveness_challenge_ttl() -> int:
    return max(30, int(getattr(settings, "FACE_LIVENESS_CHALLENGE_TTL_SECONDS", 180)))


def duplicate_max_distance() -> float:
    return float(getattr(settings, "FACE_DUPLICATE_MAX_DISTANCE", 0.42))


def _binding_digest(raw: str) -> str:
    return hashlib.sha256(str(raw or "").encode()).hexdigest()


def _request_binding(request) -> str:
    """Bind a challenge to the caller's authenticated browser session.

    JWT auth is stateless, so the token's ``jti`` is the session identifier.
    The user id and user agent are included as defence in depth; the nonce
    itself and the one-time database row remain the primary replay controls.
    """
    user = getattr(request, "user", None)
    user_id = getattr(user, "pk", "") or ""
    auth = getattr(request, "auth", None)
    token_id = ""
    if auth is not None:
        try:
            token_id = str(auth.get("jti") or "")
        except AttributeError:
            token_id = ""
    if not token_id:
        token_id = getattr(getattr(request, "session", None), "session_key", "") or ""
    return f"{user_id}:{token_id}:{request.META.get('HTTP_USER_AGENT', '')[:250]}"


def clock_source_key(*, staff: User, action: str, raw_key) -> str:
    """Bounded, scoped key: one verification per staff, action and client idempotency key."""
    import hashlib
    digest = hashlib.sha256(f"{staff.pk}:{action}:{raw_key}".encode()).hexdigest()
    return f"face-clock:{digest}"


def validate_descriptor(raw) -> list[float]:
    if not isinstance(raw, (list, tuple)) or len(raw) != DESCRIPTOR_LENGTH:
        raise ValidationError({"descriptor": f"A face descriptor must contain exactly {DESCRIPTOR_LENGTH} numbers."})
    values: list[float] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValidationError({"descriptor": "Face descriptor values must be numbers."})
        value = float(item)
        if not math.isfinite(value) or abs(value) > 10:
            raise ValidationError({"descriptor": "Face descriptor values are out of range."})
        values.append(value)
    return values


def distance(a: list[float], b: list[float]) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def _clear(template: FaceTemplate, status: str, *, decided_by: User | None, note: str = "") -> None:
    template.status = status
    template.clear_descriptor()
    template.decided_at = timezone.now()
    template.decided_by = decided_by
    template.decision_note = note[:200]
    template.save(update_fields=[
        "status", "descriptor", "browser_descriptor", "decided_at",
        "decided_by", "decision_note", "updated_at",
    ])


def _enrollment_vectors(*, descriptor=None, sface_descriptor=None, browser_descriptor=None,
                        model_version: str = FACE_API_MODEL_VERSION):
    """Validate the pair of representations used for a new enrollment.

    SFace is the server-side identity matcher. The browser descriptor is kept
    only so the duplicate check can also compare against legacy templates.
    """
    if model_version == SFACE_MODEL_VERSION:
        server_values = validate_descriptor(sface_descriptor)
        browser_values = validate_descriptor(
            browser_descriptor if browser_descriptor is not None else descriptor
        )
        return server_values, browser_values, model_version
    values = validate_descriptor(descriptor)
    return values, [], FACE_API_MODEL_VERSION


def request_enrollment(*, staff: User, actor: User, descriptor=None,
                       sface_descriptor=None, browser_descriptor=None,
                       model_version: str = FACE_API_MODEL_VERSION) -> FaceTemplate:
    if actor.pk != staff.pk:
        log_action(actor=actor, action="FACE_ENROLLMENT_DENIED", instance=None,
                   metadata={"staff_id": staff.pk, "reason": "cross_account"})
        raise PermissionDenied("Facial enrollment can only be requested for your own account.")
    values, browser_values, model_version = _enrollment_vectors(
        descriptor=descriptor, sface_descriptor=sface_descriptor,
        browser_descriptor=browser_descriptor, model_version=model_version,
    )
    with transaction.atomic():
        # Lock the staff member's rows so concurrent requests cannot both become pending-and-active.
        list(FaceTemplate.objects.select_for_update().filter(staff=staff).values_list("pk", flat=True))
        for old in FaceTemplate.objects.filter(staff=staff, status=FaceTemplate.Status.PENDING):
            _clear(old, FaceTemplate.Status.REJECTED, decided_by=None, note="superseded by a newer request")
        template = FaceTemplate.objects.create(
            staff=staff, status=FaceTemplate.Status.PENDING,
            descriptor=FaceTemplate.encrypt_vector(values), browser_descriptor=browser_values,
            model_version=model_version,
        )
    log_action(
        actor=actor, action="FACE_ENROLLMENT_REQUESTED", instance=template,
        metadata={"staff_id": staff.pk, "model_version": model_version},
    )
    return template


def request_supervised_enrollment(*, staff: User, actor: User, descriptor=None,
                                  sface_descriptor=None, browser_descriptor=None,
                                  model_version: str = FACE_API_MODEL_VERSION) -> FaceTemplate:
    """Allow an authorized supervisor/manager (holding ``attendance.manage``) to capture a staff member's face enrollment."""
    if not has_capability(actor, "attendance.manage"):
        log_action(actor=actor, action="FACE_ENROLLMENT_DENIED", instance=None,
                   metadata={"staff_id": staff.pk, "reason": "missing_manage_capability"})
        raise PermissionDenied("Supervised facial enrollment requires attendance management rights.")
    values, browser_values, model_version = _enrollment_vectors(
        descriptor=descriptor, sface_descriptor=sface_descriptor,
        browser_descriptor=browser_descriptor, model_version=model_version,
    )
    with transaction.atomic():
        list(FaceTemplate.objects.select_for_update().filter(staff=staff).values_list("pk", flat=True))
        for old in FaceTemplate.objects.filter(staff=staff, status=FaceTemplate.Status.PENDING):
            _clear(old, FaceTemplate.Status.REJECTED, decided_by=actor, note="superseded by a newer supervised capture")
        template = FaceTemplate.objects.create(
            staff=staff,
            status=FaceTemplate.Status.PENDING,
            descriptor=FaceTemplate.encrypt_vector(values),
            browser_descriptor=browser_values,
            model_version=model_version,
            decision_note=f"Captured by {actor.email}"[:200],
        )
    log_action(
        actor=actor,
        action="FACE_ENROLLMENT_REQUESTED",
        instance=template,
        metadata={"staff_id": staff.pk, "supervised_by": actor.pk, "model_version": model_version},
    )
    return template


def approve_enrollment(*, template: FaceTemplate, approver: User) -> FaceTemplate:
    if not has_capability(approver, "attendance.manage"):
        raise PermissionDenied("Approving facial enrollment requires attendance management rights.")
    try:
        override = require_independent_approver(
            requester=template.staff, actor=approver, workflow="facial enrollment",
        )
    except PermissionDenied:
        log_action(actor=approver, action="FACE_ENROLLMENT_DENIED", instance=template,
                   metadata={"staff_id": template.staff_id, "reason": "self_approval"})
        raise
    with transaction.atomic():
        # Serialize approvals before re-checking cross-account conflicts. The
        # unique constraint only covers one staff member's own ACTIVE row; it
        # cannot stop two different accounts approving the same face at the
        # same time. Locking the (small) template set in primary-key order
        # makes the second approver wait, then see the first approver's
        # committed ACTIVE row and refuse, without lock-order deadlocks.
        list(FaceTemplate.objects.select_for_update().order_by("pk").values_list("pk", flat=True))
        locked = FaceTemplate.objects.select_for_update().get(pk=template.pk)
        if locked.status != FaceTemplate.Status.PENDING:
            raise ValidationError({"status": "Only pending enrollments can be approved."})
        # A second approval must not quietly activate the same human face
        # against another account, even when both requests were captured while
        # no active template existed. The query excludes this staff member and
        # is re-run at approval time under the row lock.
        # Only an ACTIVE enrollment on another account blocks approval; a
        # second pending capture is the reviewer's queue to resolve, and it
        # will be refused once this approval creates the active conflict.
        if locked.model_version == SFACE_MODEL_VERSION:
            assert_no_conflicting_face(
                staff=locked.staff,
                model_version=SFACE_MODEL_VERSION,
                sface_descriptor=locked.get_descriptor(),
                browser_descriptor=locked.browser_descriptor,
                include_pending=False,
            )
        else:
            assert_no_conflicting_face(
                staff=locked.staff, descriptor=locked.get_descriptor(), include_pending=False,
            )
        for previous in FaceTemplate.objects.select_for_update().filter(staff_id=locked.staff_id, status=FaceTemplate.Status.ACTIVE):
            _clear(previous, FaceTemplate.Status.REVOKED, decided_by=approver, note="replaced by a newer approved enrollment")
        if override:
            locked.decision_note = override_note(locked.decision_note, override)[:200]
        locked.status = FaceTemplate.Status.ACTIVE
        locked.decided_at = timezone.now()
        locked.decided_by = approver
        locked.expires_at = locked.decided_at + timedelta(days=retention_days())
        fields = ["status", "decided_at", "decided_by", "expires_at", "updated_at"]
        if override:
            fields.append("decision_note")
        try:
            locked.save(update_fields=fields)
        except IntegrityError as exc:  # pragma: no cover - guarded by the lock above
            raise ValidationError({"status": "This staff member already has an active enrollment."}) from exc
    log_action(actor=approver, action="FACE_ENROLLMENT_APPROVED", instance=locked,
               metadata={"staff_id": locked.staff_id, **({"admin_override": override} if override else {})})
    return locked


def reject_or_revoke(*, template: FaceTemplate, actor: User, revoke: bool, note: str = "") -> FaceTemplate:
    if not has_capability(actor, "attendance.manage"):
        raise PermissionDenied("Managing facial enrollment requires attendance management rights.")
    allowed = {FaceTemplate.Status.PENDING} | ({FaceTemplate.Status.ACTIVE} if revoke else set())
    with transaction.atomic():
        locked = FaceTemplate.objects.select_for_update().get(pk=template.pk)
        if locked.status not in allowed:
            raise ValidationError({"status": "This enrollment cannot be changed in its current state."})
        _clear(locked, FaceTemplate.Status.REVOKED if revoke else FaceTemplate.Status.REJECTED, decided_by=actor, note=note)
    action = "FACE_ENROLLMENT_REVOKED" if revoke else "FACE_ENROLLMENT_REJECTED"
    log_action(actor=actor, action=action, instance=locked, metadata={"staff_id": locked.staff_id})
    return locked


def expire_due_templates(now=None) -> int:
    now = now or timezone.now()
    count = 0
    for template in FaceTemplate.objects.filter(status=FaceTemplate.Status.ACTIVE, expires_at__lte=now):
        _clear(template, FaceTemplate.Status.EXPIRED, decided_by=None, note="retention period ended")
        count += 1
    return count


def _record(
    *,
    staff: User,
    action: str,
    outcome: str,
    source_key: str,
    distance_value=None,
    liveness_verified: bool = False,
    liveness_method: str = "",
    pad_verified: bool = False,
    pad_score=None,
) -> FaceVerificationAttempt:
    attempt, _ = FaceVerificationAttempt.objects.get_or_create(
        source_key=source_key,
        defaults={
            "staff": staff,
            "action": action,
            "outcome": outcome,
            "distance": distance_value,
            "liveness_verified": bool(liveness_verified),
            "liveness_method": str(liveness_method or "")[:32],
            "pad_verified": bool(pad_verified),
            "pad_score": pad_score,
        },
    )
    return attempt


def record_liveness_failure(*, staff: User, action: str, source_key: str, outcome: str) -> None:
    """Record a camera-challenge failure in the same evidence trail as a mismatch.

    Kept in the service layer so a failed/replayed/expired challenge leaves an
    audit row even though it never reaches descriptor matching. It contains
    no descriptor, image or landmark sequence.
    """
    allowed = {FaceOutcome.LIVENESS_FAILED, FaceOutcome.LIVENESS_EXPIRED, FaceOutcome.LIVENESS_REQUIRED}
    safe_outcome = outcome if outcome in allowed else FaceOutcome.LIVENESS_FAILED
    _record(staff=staff, action=action, outcome=safe_outcome, source_key=source_key)


def verify_for_clock(
    *,
    staff: User,
    actor: User,
    action: str,
    source_key: str,
    probe,
    manual_reason: str = "",
    liveness_verified: bool = False,
    liveness_method: str = "",
    server_descriptor=None,
    pad_verified: bool = False,
    pad_score=None,
) -> tuple[str, bool]:
    """Return ``(outcome, passed)``. Records every attempt; never writes attendance itself."""
    prior = FaceVerificationAttempt.objects.filter(source_key=source_key).first()
    if prior:
        return prior.outcome, prior.outcome in FaceOutcome.PASSING

    if manual_reason:
        # The clock endpoint is self-only, so the override is a supervisor's own-shift fallback.
        if actor.pk != staff.pk or not has_capability(actor, "attendance.manage"):
            raise PermissionDenied("Manual attendance fallback is limited to supervisors clocking their own shift.")
        reason = str(manual_reason).strip()
        if len(reason) < MIN_MANUAL_REASON_LENGTH:
            raise ValidationError({"manual_override_reason": f"Give a reason of at least {MIN_MANUAL_REASON_LENGTH} characters."})
        _record(staff=staff, action=action, outcome=FaceOutcome.MANUAL_OVERRIDE, source_key=source_key)
        log_action(actor=actor, action="ATTENDANCE_MANUAL_OVERRIDE", instance=None,
                   metadata={"staff_id": staff.pk, "action": action, "reason": reason[:200]})
        return FaceOutcome.MANUAL_OVERRIDE, True

    template = FaceTemplate.objects.filter(staff=staff, status=FaceTemplate.Status.ACTIVE).first()
    if template is None:
        _record(staff=staff, action=action, outcome=FaceOutcome.NOT_ENROLLED, source_key=source_key)
        return FaceOutcome.NOT_ENROLLED, False
    if template.expires_at and template.expires_at <= timezone.now():
        expire_due_templates()
        _record(staff=staff, action=action, outcome=FaceOutcome.TEMPLATE_EXPIRED, source_key=source_key)
        return FaceOutcome.TEMPLATE_EXPIRED, False

    # Preserve the established "no probe at all" outcome before evaluating a
    # missing challenge. A descriptor-only or server-embedding request that
    # cannot satisfy the required challenge is still refused below.
    if probe is None and server_descriptor is None:
        _record(staff=staff, action=action, outcome=FaceOutcome.FACE_REQUIRED, source_key=source_key)
        return FaceOutcome.FACE_REQUIRED, False

    # Descriptor matching alone is not a presentation-attack defence. When the
    # deployment has facial verification enabled, the caller must have
    # completed the one-time challenge and the view passes that verified fact
    # here. The flag is server-derived; the browser cannot assert it.
    if liveness_required() and not liveness_verified:
        _record(staff=staff, action=action, outcome=FaceOutcome.LIVENESS_REQUIRED, source_key=source_key)
        return FaceOutcome.LIVENESS_REQUIRED, False

    server_side = template.model_version == SFACE_MODEL_VERSION
    candidate = server_descriptor if server_side else probe
    if candidate is None:
        _record(staff=staff, action=action, outcome=FaceOutcome.FACE_REQUIRED, source_key=source_key)
        return FaceOutcome.FACE_REQUIRED, False
    try:
        values = validate_descriptor(candidate)
    except ValidationError:
        _record(staff=staff, action=action, outcome=FaceOutcome.PROBE_INVALID, source_key=source_key)
        return FaceOutcome.PROBE_INVALID, False

    gap = distance(values, template.get_descriptor())
    threshold = sface_match_threshold() if server_side else match_threshold()
    outcome = FaceOutcome.VERIFIED if gap <= threshold else FaceOutcome.NO_MATCH
    _record(
        staff=staff,
        action=action,
        outcome=outcome,
        source_key=source_key,
        distance_value=round(gap, 4),
        liveness_verified=liveness_verified,
        liveness_method=liveness_method,
        pad_verified=pad_verified,
        pad_score=pad_score,
    )
    return outcome, outcome == FaceOutcome.VERIFIED


# ---------------------------------------------------------------------------
# Liveness / presentation-attack protection
# ---------------------------------------------------------------------------

def issue_liveness_challenge(
    *,
    staff: User,
    requested_by: User,
    purpose: str,
    action: str = "",
    request=None,
) -> dict:
    """Create a short-lived, single-use camera challenge bound to one browser.

    The raw nonce is returned once and only its digest is stored. The binding
    digest is the authenticated session key, which prevents a challenge issued
    to one logged-in browser from being replayed from another session. An
    authenticated cookie-only client without a session key still has a binding
    derived from the user agent, but the browser implementation always uses the
    server-side session key.
    """
    from apps.staff_operations.models import FaceLivenessChallenge

    if purpose not in FaceLivenessChallenge.Purpose.values:
        raise ValidationError({"purpose": "Unknown facial-verification purpose."})
    if request is None:
        raise ValidationError({"detail": "A request is required to issue a facial challenge."})
    session_key = _request_binding(request)
    challenge = secrets.choice(LIVENESS_CHALLENGES)
    nonce = secrets.token_urlsafe(32)
    now = timezone.now()
    binding = session_key
    row = FaceLivenessChallenge.objects.create(
        staff=staff,
        requested_by=requested_by,
        purpose=purpose,
        action=str(action or "")[:24],
        challenge=challenge,
        nonce_hash=_binding_digest(nonce),
        binding_hash=_binding_digest(binding),
        expires_at=now + timedelta(seconds=liveness_challenge_ttl()),
    )
    log_action(
        actor=requested_by,
        action="FACE_LIVENESS_CHALLENGE_ISSUED",
        instance=row,
        metadata={"staff_id": staff.pk, "purpose": purpose, "challenge": challenge},
        request=request,
    )
    return {
        "challenge_id": row.pk,
        "nonce": nonce,
        "challenge": challenge,
        "expires_at": row.expires_at.isoformat(),
        "expires_in": liveness_challenge_ttl(),
        "min_frames": MIN_LIVENESS_FRAMES,
        "max_frames": MAX_LIVENESS_FRAMES,
        "min_duration_ms": MIN_LIVENESS_DURATION_MS,
        "max_duration_ms": MAX_LIVENESS_DURATION_MS,
        # Detector operating point for the browser capture (see capture_policy).
        **capture_policy(),
        "instructions": {
            "BLINK": "Look at the camera and blink once naturally.",
            "TURN": "Look at the camera, then turn your head slightly left or right.",
            "NOD": "Look at the camera, then nod your head slowly.",
        }[challenge],
    }


def _require_number(value, field: str, minimum: float, maximum: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise FaceLivenessFailure("LIVENESS_INVALID", f"{field} is required.")
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise FaceLivenessFailure("LIVENESS_INVALID", f"{field} is outside the accepted range.")
    return number


def validate_liveness_response(
    *,
    staff: User,
    request,
    data,
    expected_purpose: str,
    expected_action: str = "",
) -> dict:
    """Consume a challenge and validate its challenge-response.

    The browser captures temporal landmarks and a few JPEG frames. The server
    independently re-checks the gesture geometry, timing, descriptor
    continuity and single-use nonce, then runs MiniFASNetV2 presentation-attack
    detection and computes an SFace embedding on the frames. The descriptor is
    matched against the enrolled template by the normal verification path, so
    a liveness pass is never an identity proof on its own. No frames or images
    are persisted by this function.
    """
    from apps.staff_operations.models import FaceLivenessChallenge

    if not hasattr(data, "get"):
        raise FaceLivenessFailure("LIVENESS_REQUIRED", "A facial liveness challenge is required.")
    payload = data.get("liveness")
    if not isinstance(payload, dict):
        raise FaceLivenessFailure("LIVENESS_REQUIRED", "A facial liveness challenge is required.")
    try:
        challenge_id = int(payload.get("challenge_id") or 0)
    except (TypeError, ValueError):
        raise FaceLivenessFailure("LIVENESS_INVALID", "The facial challenge is invalid.")
    nonce = str(payload.get("nonce") or "")
    if challenge_id <= 0 or not nonce:
        raise FaceLivenessFailure("LIVENESS_INVALID", "The facial challenge is invalid.")
    row = FaceLivenessChallenge.objects.filter(pk=challenge_id).first()
    if row is None or row.staff_id != staff.pk:
        raise FaceLivenessFailure("LIVENESS_INVALID", "The facial challenge does not belong to this staff account.")
    if row.requested_by_id and row.requested_by_id != getattr(getattr(request, "user", None), "pk", None):
        raise FaceLivenessFailure("LIVENESS_INVALID", "The facial challenge belongs to another operator.")
    if row.purpose != expected_purpose or (expected_action and row.action != expected_action):
        raise FaceLivenessFailure("LIVENESS_INVALID", "The facial challenge was issued for a different action.")
    if not hmac.compare_digest(row.nonce_hash, _binding_digest(nonce)):
        raise FaceLivenessFailure("LIVENESS_INVALID", "The facial challenge is invalid.")
    now = timezone.now()
    if row.consumed_at is not None:
        raise FaceLivenessFailure("LIVENESS_REPLAYED", "This facial challenge was already used. Start a new capture.")
    if row.expires_at <= now:
        raise FaceLivenessFailure("LIVENESS_EXPIRED", "The facial challenge expired. Start a new capture.", expired=True)
    binding = _request_binding(request)
    if not hmac.compare_digest(row.binding_hash, _binding_digest(binding)):
        raise FaceLivenessFailure("LIVENESS_INVALID", "The facial challenge belongs to another sign-in session.")

    sequence = payload.get("sequence")
    if not isinstance(sequence, (list, tuple)):
        raise FaceLivenessFailure("LIVENESS_INVALID", "The facial capture did not contain a motion sequence.")
    if not MIN_LIVENESS_FRAMES <= len(sequence) <= MAX_LIVENESS_FRAMES:
        raise FaceLivenessFailure(
            "LIVENESS_INVALID",
            f"Capture between {MIN_LIVENESS_FRAMES} and {MAX_LIVENESS_FRAMES} motion frames.",
        )
    duration = _require_number(
        payload.get("duration_ms"), "Capture duration", MIN_LIVENESS_DURATION_MS, MAX_LIVENESS_DURATION_MS
    )
    final_descriptor = payload.get("final_descriptor")
    try:
        final_values = validate_descriptor(final_descriptor)
    except ValidationError:
        raise FaceLivenessFailure("LIVENESS_INVALID", "The final facial descriptor is invalid.")

    parsed = []
    previous = None
    for index, item in enumerate(sequence):
        if not isinstance(item, dict):
            raise FaceLivenessFailure("LIVENESS_INVALID", f"Frame {index + 1} is invalid.")
        t = _require_number(item.get("t"), f"Frame {index + 1} timestamp", 0, MAX_LIVENESS_DURATION_MS)
        if previous is not None and t <= previous:
            raise FaceLivenessFailure("LIVENESS_INVALID", "Facial capture frames must be in time order.")
        previous = t
        eye = _require_number(item.get("eye_aspect"), f"Frame {index + 1} eye", 0.05, 0.7)
        yaw = _require_number(item.get("yaw"), f"Frame {index + 1} yaw", -1.5, 1.5)
        pitch = _require_number(item.get("pitch"), f"Frame {index + 1} pitch", -1.5, 1.5)
        movement = _require_number(item.get("movement"), f"Frame {index + 1} movement", 0.0, 1.0)
        try:
            values = validate_descriptor(item.get("descriptor"))
        except ValidationError:
            raise FaceLivenessFailure("LIVENESS_INVALID", f"Frame {index + 1} descriptor is invalid.")
        if distance(values, final_values) > 0.42:
            raise FaceLivenessFailure(
                "LIVENESS_IDENTITY_CHANGED",
                "The face changed too much during the capture. Keep the same person in front of the camera.",
            )
        parsed.append({"t": t, "eye": eye, "yaw": yaw, "pitch": pitch, "movement": movement, "descriptor": values})

    if parsed[-1]["t"] - parsed[0]["t"] < MIN_LIVENESS_DURATION_MS * 0.75:
        raise FaceLivenessFailure("LIVENESS_TOO_FAST", "The facial motion was too fast to verify.")
    if duration > max(parsed[-1]["t"] - parsed[0]["t"] + 3_000, 5_000):
        raise FaceLivenessFailure("LIVENESS_INVALID", "The facial capture timing is inconsistent.")

    challenge = row.challenge
    if challenge == "BLINK":
        eyes = [frame["eye"] for frame in parsed]
        baseline = max(eyes)
        dip = baseline - min(eyes)
        if baseline <= 0 or dip < max(0.025, baseline * 0.20):
            raise FaceLivenessFailure(
                "LIVENESS_FAILED",
                "We did not detect a natural blink. Look at the camera, blink, and try again.",
            )
    elif challenge == "TURN":
        yaws = [frame["yaw"] for frame in parsed]
        if max(yaws) - min(yaws) < 0.16:
            raise FaceLivenessFailure(
                "LIVENESS_FAILED",
                "We did not detect a clear head turn. Turn your head slightly and try again.",
            )
    elif challenge == "NOD":
        pitches = [frame["pitch"] for frame in parsed]
        if max(pitches) - min(pitches) < 0.13:
            raise FaceLivenessFailure(
                "LIVENESS_FAILED",
                "We did not detect a clear nod. Nod slowly and try again.",
            )
    if max(frame["movement"] for frame in parsed) > 0.45:
        raise FaceLivenessFailure("LIVENESS_FAILED", "The camera or face moved too abruptly. Keep the camera steady.")

    # Consume only a fully valid response, so a failed gesture can be retried
    # only by requesting a fresh challenge after the camera re-check. The
    # nonce is consumed before the (more expensive) image analysis so a failed
    # spoof attempt cannot be retried with the same challenge.
    consumed = FaceLivenessChallenge.objects.filter(pk=row.pk, consumed_at__isnull=True).update(
        consumed_at=timezone.now()
    )
    if consumed != 1:
        raise FaceLivenessFailure("LIVENESS_REPLAYED", "This facial challenge was already used. Start a new capture.")

    pad_result = None
    if pad_required():
        from . import face_pad_service

        try:
            pad_result = face_pad_service.analyse_capture(payload.get("pad_frames"))
        except face_pad_service.FacePadError as exc:
            log_action(
                actor=request.user if getattr(request, "user", None) and request.user.is_authenticated else None,
                action="FACE_LIVENESS_PAD_REFUSED",
                instance=row,
                metadata={
                    "staff_id": staff.pk, "purpose": row.purpose,
                    "challenge": challenge, "reason": exc.code,
                },
                request=request,
            )
            raise FaceLivenessFailure(exc.code, exc.message, unavailable=exc.unavailable)

    method = "CHALLENGE" if pad_result is None else f"{pad_result['method']}+{challenge}"
    metadata = {
        "staff_id": staff.pk, "purpose": row.purpose, "challenge": challenge,
        "frames": len(parsed),
    }
    if pad_result is not None:
        metadata.update({
            "pad_method": pad_result["method"],
            "pad_score": pad_result["score"],
            "pad_frames": pad_result["frame_count"],
        })
    log_action(
        actor=request.user if getattr(request, "user", None) and request.user.is_authenticated else None,
        action="FACE_LIVENESS_VERIFIED",
        instance=row,
        metadata=metadata,
        request=request,
    )
    result = {
        "verified": True,
        "method": method,
        "challenge_id": row.pk,
        "frames": len(parsed),
        # Kept server-side only; the caller uses it to bind the descriptor
        # being matched to the person who actually completed the challenge.
        "final_descriptor": final_values,
        "pad_verified": pad_result is not None,
        "pad_score": pad_result["score"] if pad_result is not None else None,
        "sface_descriptor": pad_result["sface_descriptor"] if pad_result is not None else None,
    }
    return result


def assert_liveness_identity(liveness: dict, descriptor) -> None:
    """Bind the probe being matched to the completed challenge's final face.

    Without this check a caller could answer a challenge with one face and then
    submit a different descriptor as the attendance/enrollment probe. The
    browser sends the same averaged descriptor in both places, so the tolerance
    only absorbs JSON/float representation noise, not another identity.
    """
    if not liveness:
        return
    try:
        values = validate_descriptor(descriptor)
        final_values = validate_descriptor(liveness.get("final_descriptor"))
    except ValidationError:
        raise FaceLivenessFailure(
            "LIVENESS_INVALID",
            "The facial descriptor submitted for matching is invalid.",
        )
    if distance(values, final_values) > LIVENESS_IDENTITY_MAX_DISTANCE:
        raise FaceLivenessFailure(
            "LIVENESS_IDENTITY_CHANGED",
            "The face submitted for matching is not the face that completed the liveness challenge.",
        )


def assert_no_conflicting_face(
    *,
    staff: User,
    descriptor=None,
    model_version: str = FACE_API_MODEL_VERSION,
    sface_descriptor=None,
    browser_descriptor=None,
    replace: bool = False,
    request=None,
    include_pending: bool = True,
) -> None:
    """Stop one person's face being enrolled to another staff account.

    The legacy and SFace embeddings live in different vector spaces, so a
    cross-generation comparison is made only through the browser descriptor
    captured at enrollment. A new SFace template always stores that companion
    descriptor; legacy rows already have one in ``descriptor``.
    """
    if model_version == SFACE_MODEL_VERSION:
        server_values = validate_descriptor(sface_descriptor)
        browser_values = validate_descriptor(
            browser_descriptor if browser_descriptor is not None else descriptor
        )
    else:
        server_values = None
        browser_values = validate_descriptor(descriptor)

    conflicts = []
    statuses = [FaceTemplate.Status.ACTIVE]
    if include_pending:
        statuses.append(FaceTemplate.Status.PENDING)
    candidates = (
        FaceTemplate.objects.filter(status__in=statuses)
        .exclude(staff=staff)
        .exclude(descriptor=[])
        .select_related("staff")
        .order_by("status", "-requested_at")
    )
    for template in candidates:
        candidate_is_sface = template.model_version == SFACE_MODEL_VERSION
        matched = False
        if server_values is not None and candidate_is_sface:
            matched = distance(server_values, template.get_descriptor()) <= sface_duplicate_threshold()
        if not matched and browser_values:
            if candidate_is_sface:
                other_browser = list(template.browser_descriptor or [])
            else:
                other_browser = template.get_descriptor()
            if other_browser:
                try:
                    matched = distance(browser_values, other_browser) <= duplicate_max_distance()
                except (TypeError, ValueError):
                    matched = False
        if matched:
            conflicts.append(template)
            if len(conflicts) >= 3:
                break
    if not conflicts:
        return
    conflict_ids = [template.staff_id for template in conflicts]
    log_action(
        actor=getattr(request, "user", None) if request is not None else None,
        action="FACE_ENROLLMENT_CONFLICT",
        instance=None,
        metadata={"staff_id": staff.pk, "conflicting_staff_ids": conflict_ids},
        request=request,
        summary="Facial enrollment blocked because the face is already enrolled to another staff account",
    )
    raise ValidationError(
        {
            "descriptor": (
                "This face is already enrolled to another staff account. "
                "Contact an authorized administrator to review or replace the existing enrollment."
            ),
            "code": "FACE_ALREADY_ENROLLED",
            "conflicting_staff_ids": conflict_ids,
        }
    )


def get_method_preference(staff: User) -> str:
    from apps.staff_operations.models import StaffBiometricPreference

    row = StaffBiometricPreference.objects.filter(staff=staff).first()
    return row.method if row else StaffBiometricPreference.Method.FINGERPRINT


def set_method_preference(staff: User, method: str, *, actor: User | None = None, request=None) -> str:
    from apps.staff_operations.models import StaffBiometricPreference

    value = str(method or "").strip().upper()
    if value not in StaffBiometricPreference.Method.values:
        raise ValidationError({"method": "Choose Fingerprint Scanner or Facial Verification."})
    row, created = StaffBiometricPreference.objects.get_or_create(
        staff=staff, defaults={"method": value}
    )
    if not created and row.method != value:
        row.method = value
        row.save(update_fields=["method", "updated_at"])
    log_action(
        actor=actor or staff,
        action="BIOMETRIC_METHOD_SELECTED",
        instance=row,
        metadata={"staff_id": staff.pk, "method": value},
        request=request,
    )
    return value


def purge_biometric_data(*, now=None, dry_run: bool = False) -> dict:
    """Retention cleanup for descriptors, attempt metadata and challenges."""
    from apps.staff_operations.models import FaceLivenessChallenge

    now = now or timezone.now()
    attempts_cutoff = now - timedelta(days=int(getattr(settings, "FACE_ATTEMPT_RETENTION_DAYS", 365)))
    stale_templates = FaceTemplate.objects.filter(
        status=FaceTemplate.Status.ACTIVE, expires_at__lte=now
    )
    stale_attempts = FaceVerificationAttempt.objects.filter(created_at__lt=attempts_cutoff)
    stale_challenges = FaceLivenessChallenge.objects.filter(
        models.Q(expires_at__lt=now - timedelta(days=1)) | models.Q(consumed_at__lt=now - timedelta(days=1))
    )
    result = {
        "expired_templates": stale_templates.count(),
        "old_attempts": stale_attempts.count(),
        "old_challenges": stale_challenges.count(),
        "dry_run": dry_run,
    }
    if not dry_run:
        for template in stale_templates:
            _clear(template, FaceTemplate.Status.EXPIRED, decided_by=None, note="retention period ended")
        result["deleted_attempts"] = stale_attempts.delete()[0]
        result["deleted_challenges"] = stale_challenges.delete()[0]
    return result
