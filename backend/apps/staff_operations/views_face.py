"""Facial enrollment and review endpoints for staff attendance.

Responses never include descriptors, probes or any other biometric value.
"""
from django.core.exceptions import PermissionDenied, ValidationError as DjangoValidationError
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.views import APIView

from apps.accounts.capabilities import has_capability
from apps.core.exceptions import FaceLivenessFailedError, FacePadUnavailableError
from apps.core.permissions import HasCapability
from apps.core.responses import success_response
from apps.core.pagination import StandardPagination

from .face_models import FaceTemplate
from .services import face_service


def _method_target(request):
    """Resolve the account whose preference is being read/changed.

    The default is the signed-in user. Selecting another staff member is
    deliberately limited to ``attendance.manage`` (the same capability that
    governs supervised enrollment and attendance corrections).
    """
    from apps.accounts.models import User

    raw = request.query_params.get("staff_id")
    if raw in (None, "") and hasattr(request, "data"):
        raw = request.data.get("staff_id")
    if raw in (None, "", 0, "0"):
        return request.user, True
    try:
        staff_id = int(raw)
    except (TypeError, ValueError):
        raise ValidationError({"staff_id": "Invalid staff id."})
    if staff_id == request.user.pk:
        return request.user, True
    if not has_capability(request.user, "attendance.manage"):
        raise PermissionDenied(
            "Changing another staff member's verification method requires attendance management rights."
        )
    return get_object_or_404(User, pk=staff_id), True


def _methods_payload(user, *, can_set_method: bool = True) -> dict:
    """One staff account's enabled methods and persisted choice."""
    from apps.accounts.models import User
    from .attendance_settings_models import AttendanceSettings
    from .services import face_service

    settings_obj = AttendanceSettings.get_settings()
    active_face = FaceTemplate.objects.filter(
        staff=user, status=FaceTemplate.Status.ACTIVE
    ).exists()
    selected = face_service.get_method_preference(user)
    return {
        "selected_method": selected,
        "methods": [
            {
                "code": "FINGERPRINT",
                "label": "Fingerprint Scanner",
                "enabled": bool(settings_obj.enable_fingerprint),
                "description": "DigitalPersona fingerprint reader at the enrolled reception workstation.",
            },
            {
                "code": "FACE",
                "label": "Facial Verification",
                "enabled": bool(settings_obj.enable_face),
                "enrolled": active_face,
                "liveness_required": face_service.liveness_required(),
                "pad_required": face_service.pad_required(),
                "description": (
                    "Camera capture with a liveness challenge, server-side anti-spoofing "
                    "and facial matching."
                ),
            },
        ],
        "verification_required": face_service.face_verification_required(),
        "liveness_required": face_service.liveness_required(),
        "pad_required": face_service.pad_required(),
        "staff_id": user.pk,
        "can_configure": getattr(user, "role", "") == User.Role.ADMIN,
        "can_set_method": bool(can_set_method),
        "can_manage_enrollment": has_capability(user, "attendance.manage"),
        "settings_endpoint": "/api/admin/staff-operations/attendance-settings/",
    }


def _validate_liveness_for(request, *, staff, purpose: str, action: str = "", expected_descriptor=None, require=None):
    """Validate the browser's one-time challenge when one is present/required.

    The server never accepts a client-supplied "liveness passed" boolean. The
    only way to reach ``liveness_verified=True`` is a valid, unconsumed
    challenge bound to this user and this request's auth token.
    """
    payload = request.data.get("face_liveness") if hasattr(request.data, "get") else None
    must = face_service.liveness_required() if require is None else bool(require)
    if payload is None and not must:
        return None
    try:
        liveness = face_service.validate_liveness_response(
            staff=staff,
            request=request,
            data={"liveness": payload},
            expected_purpose=purpose,
            expected_action=action,
        )
        if liveness and expected_descriptor is not None:
            face_service.assert_liveness_identity(liveness, expected_descriptor)
        return liveness
    except face_service.FaceLivenessFailure as exc:
        if getattr(exc, "unavailable", False):
            raise FacePadUnavailableError(exc.message, code=exc.code)
        raise FaceLivenessFailedError(exc.message, reason=exc.code)


def _template_summary(template: FaceTemplate | None) -> dict:
    if template is None:
        return {"status": None}
    return {
        "id": template.pk,
        "status": template.status,
        "requested_at": template.requested_at,
        "decided_at": template.decided_at,
        "expires_at": template.expires_at,
        "decision_note": template.decision_note,
    }


def _raise_django(exc):
    if isinstance(exc, DjangoValidationError):
        raise ValidationError(exc.message_dict if hasattr(exc, "error_dict") else {"detail": exc.messages})
    raise exc


class FaceEnrollmentView(APIView):
    """Self-service: check own enrollment status or request enrollment with a descriptor."""
    permission_classes = [HasCapability]; required_capability = "attendance.clock"

    def get(self, request):
        latest = FaceTemplate.objects.filter(staff=request.user).first()
        active = FaceTemplate.objects.filter(staff=request.user, status=FaceTemplate.Status.ACTIVE).first()
        return success_response({
            "enrolled": active is not None,
            "latest": _template_summary(latest),
            "verification_required": face_service.face_verification_required(),
            "liveness_required": face_service.liveness_required(),
            "verification_method": face_service.get_method_preference(request.user),
        })

    def post(self, request):
        descriptor = request.data.get("descriptor")
        if descriptor is None:
            descriptor = request.data.get("embedding")
        try:
            values = face_service.validate_descriptor(descriptor)
            liveness = _validate_liveness_for(
                request, staff=request.user, purpose="ENROLL", expected_descriptor=values,
            )
            sface = liveness.get("sface_descriptor") if liveness else None
            model_version = face_service.SFACE_MODEL_VERSION if sface else face_service.FACE_API_MODEL_VERSION
            face_service.assert_no_conflicting_face(
                staff=request.user, descriptor=values, model_version=model_version,
                sface_descriptor=sface, browser_descriptor=values, request=request,
            )
            template = face_service.request_enrollment(
                staff=request.user, actor=request.user,
                descriptor=values, sface_descriptor=sface, browser_descriptor=values,
                model_version=model_version,
            )
        except DjangoValidationError as exc:
            _raise_django(exc)
        return success_response(_template_summary(template), message="Enrollment submitted for approval.",
                                status=status.HTTP_201_CREATED)


class FaceEnrollmentQueueView(APIView):
    """Reviewers (attendance.manage) list enrollments without descriptors."""
    permission_classes = [HasCapability]; required_capability = "attendance.manage"

    def get(self, request):
        queryset = FaceTemplate.objects.select_related("staff").all()
        if value := request.query_params.get("status"):
            queryset = queryset.filter(status=value.upper())
        if staff_id := request.query_params.get("staff_id"):
            queryset = queryset.filter(staff_id=staff_id)
        paginator = StandardPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        data = [{**_template_summary(t), "staff_id": t.staff_id, "staff_name": t.staff.full_name,
                 "staff_email": t.staff.email, "is_self": t.staff_id == request.user.pk} for t in page]
        return paginator.get_paginated_response(data)


class StaffFaceEnrollmentManageView(APIView):
    """Supervisor/Admin view to inspect or enrol facial verification for a specific staff member."""
    permission_classes = [HasCapability]; required_capability = "attendance.manage"

    def get(self, request, staff_id: int):
        from apps.accounts.models import User
        target = get_object_or_404(User, pk=staff_id)
        latest = FaceTemplate.objects.filter(staff=target).first()
        active = FaceTemplate.objects.filter(staff=target, status=FaceTemplate.Status.ACTIVE).first()
        return success_response({
            "staff_id": target.pk,
            "staff_name": target.full_name,
            "staff_email": target.email,
            "enrolled": active is not None,
            "latest": _template_summary(latest),
            "verification_required": face_service.face_verification_required(),
        })

    def post(self, request, staff_id: int):
        from apps.accounts.models import User
        target = get_object_or_404(User, pk=staff_id)
        action = str(request.data.get("action") or "enroll").lower()
        if action == "revoke":
            template = (
                FaceTemplate.objects.filter(
                    staff=target,
                    status__in=[FaceTemplate.Status.ACTIVE, FaceTemplate.Status.PENDING],
                )
                .order_by("-requested_at")
                .first()
            )
            if template is None:
                raise ValidationError({"detail": "No active or pending facial enrollment to revoke."})
            try:
                template = face_service.reject_or_revoke(
                    template=template,
                    actor=request.user,
                    revoke=template.status == FaceTemplate.Status.ACTIVE,
                    note=str(request.data.get("note", ""))[:200],
                )
            except DjangoValidationError as exc:
                _raise_django(exc)
            return success_response(_template_summary(template), message="Facial template revoked.")

        descriptor = request.data.get("descriptor")
        if descriptor is None:
            descriptor = request.data.get("embedding")
        try:
            values = face_service.validate_descriptor(descriptor)
            liveness = _validate_liveness_for(
                request, staff=target, purpose="ENROLL", expected_descriptor=values,
            )
            sface = liveness.get("sface_descriptor") if liveness else None
            model_version = face_service.SFACE_MODEL_VERSION if sface else face_service.FACE_API_MODEL_VERSION
            face_service.assert_no_conflicting_face(
                staff=target, descriptor=values, model_version=model_version,
                sface_descriptor=sface, browser_descriptor=values, request=request,
            )
            template = face_service.request_supervised_enrollment(
                staff=target,
                actor=request.user,
                descriptor=values,
                sface_descriptor=sface,
                browser_descriptor=values,
                model_version=model_version,
            )
        except DjangoValidationError as exc:
            _raise_django(exc)
        return success_response(
            _template_summary(template),
            message="Supervised facial enrollment captured and queued for approval.",
            status=status.HTTP_201_CREATED,
        )


class FaceEnrollmentActionView(APIView):
    permission_classes = [HasCapability]; required_capability = "attendance.manage"
    ACTIONS = {"approve", "reject", "revoke"}

    def post(self, request, pk: int, action: str):
        if action not in self.ACTIONS:
            raise ValidationError({"action": "Unknown enrollment action."})
        template = get_object_or_404(FaceTemplate.objects.select_related("staff"), pk=pk)
        if not has_capability(request.user, "attendance.manage"):
            raise PermissionDenied("Managing facial enrollment requires attendance management rights.")
        try:
            if action == "approve":
                template = face_service.approve_enrollment(template=template, approver=request.user)
            else:
                template = face_service.reject_or_revoke(template=template, actor=request.user,
                                                         revoke=action == "revoke",
                                                         note=str(request.data.get("note", ""))[:200])
        except DjangoValidationError as exc:
            _raise_django(exc)
        return success_response(_template_summary(template), message=f"Enrollment {action}d.")


class BiometricMethodPreferenceView(APIView):
    """Read or persist the caller's attendance verification method.

    The choice is a per-account preference only. It never enables a method
    that an administrator has switched off, and it never bypasses enrollment,
    liveness, workstation or attendance permissions. Global method switches
    remain on the administrator-only Attendance settings endpoint.
    """

    permission_classes = [HasCapability]
    required_capability = "attendance.clock"

    def get(self, request):
        target, can_set = _method_target(request)
        return success_response(_methods_payload(target, can_set_method=can_set))

    def patch(self, request):
        target, can_set = _method_target(request)
        if not can_set:
            raise PermissionDenied("You cannot change this staff member's verification method.")
        method = str(request.data.get("method") or "").strip().upper()
        payload = _methods_payload(target, can_set_method=can_set)
        enabled = {
            row["code"]: row["enabled"] for row in payload["methods"]
        }
        if method not in enabled:
            raise ValidationError({"method": "Choose Fingerprint Scanner or Facial Verification."})
        if not enabled[method]:
            raise ValidationError(
                {"method": "That verification method is disabled by an administrator."}
            )
        selected = face_service.set_method_preference(
            target, method, actor=request.user, request=request
        )
        payload = _methods_payload(target, can_set_method=can_set)
        payload["selected_method"] = selected
        return success_response(payload, message="Attendance verification method saved.")

    def post(self, request):
        return self.patch(request)


class FaceLivenessChallengeView(APIView):
    """Issue one short-lived motion challenge for facial capture.

    Staff may request a challenge for themselves. A supervisor holding
    ``attendance.manage`` may request one for a staff member they are enrolling;
    the requester is bound to the challenge and checked again on submission.
    """

    permission_classes = [HasCapability]
    required_capability = "attendance.clock"

    def post(self, request):
        from apps.accounts.models import User

        purpose = str(request.data.get("purpose") or "").strip().upper()
        action = str(request.data.get("action") or "").strip().upper()[:24]
        target = request.user
        staff_id = request.data.get("staff_id")
        identifier = str(request.data.get("identifier") or request.data.get("staff_identifier") or "").strip()
        employee_code = str(request.data.get("employee_code") or request.data.get("staff_employee_code") or "").strip()
        email = str(request.data.get("email") or request.data.get("staff_email") or "").strip()
        staff_id_presented = staff_id not in (None, "", 0, "0")

        def desk_route_allowed():
            try:
                from rest_framework.exceptions import PermissionDenied as RestPermissionDenied

                from .views_biometrics import _resolve_reception_terminal

                _resolve_reception_terminal(request)
                return True
            except RestPermissionDenied:
                return False

        def other_staff_allowed(for_purpose):
            # A management-enrolled Receptionist Desktop may issue a face-clock
            # challenge for the staff member standing at the desk. The desk
            # route is authenticated, pinned to the front-desk workstation and
            # audited; it grants nothing beyond running the liveness capture
            # the colleague personally performs at the desk.
            if has_capability(request.user, "attendance.manage"):
                return True
            if for_purpose == "TERMINAL":
                return desk_route_allowed()
            return False

        if staff_id_presented:
            try:
                staff_id = int(staff_id)
            except (TypeError, ValueError):
                raise ValidationError({"staff_id": "Invalid staff id."})
            if staff_id != request.user.pk:
                if not other_staff_allowed(purpose):
                    raise PermissionDenied(
                        "Requesting a facial challenge for another staff member requires attendance management rights."
                    )
                target = get_object_or_404(User, pk=staff_id)
        elif purpose == "TERMINAL" and (identifier or employee_code or email):
            # The desk identifies the person by identifier rather than a
            # database id: the server resolves it exactly once, here, and the
            # challenge binds that person to this desk's sign-in session.
            if not other_staff_allowed(purpose):
                raise PermissionDenied(
                    "Requesting a facial challenge for another staff member requires attendance management rights."
                )
            from .services import fingerprint_service

            resolved = fingerprint_service.lookup_staff_by_identifier(
                identifier=identifier, email=email, employee_code=employee_code,
            )
            if resolved is None:
                presented = (identifier or employee_code or email)[:80]
                raise ValidationError(
                    {"staff": (
                        f"No staff account matches '{presented}'. Select the staff member from "
                        "the staff search, or use their account email, STF employee code, or numeric staff id."
                    )}
                )
            target = resolved
        elif (identifier or employee_code or email) and purpose != "TERMINAL":
            # Personal challenges bind to the signed-in account. Silently
            # ignoring a presented identifier would issue the challenge for
            # the wrong person, so it is refused loudly instead. The
            # Reception Terminal challenge is the only desk-identified path.
            raise ValidationError(
                {"staff": "Identifiers may only name another staff member for the Reception Terminal face capture. Personal facial checks always bind to the signed-in account."}
            )
        if purpose not in {"ENROLL", "CLOCK", "TERMINAL"}:
            raise ValidationError({"purpose": "Choose ENROLL, CLOCK or TERMINAL."})
        if purpose == "CLOCK" and not face_service.face_verification_required():
            raise ValidationError(
                {"detail": "Facial verification is not enabled. Ask an administrator to enable it in Attendance settings."}
            )
        if purpose == "CLOCK" and action not in {"CLOCK_IN", "CLOCK_OUT", "BREAK_STARTED", "BREAK_ENDED"}:
            raise ValidationError({"action": "Choose a valid attendance action."})
        if purpose == "ENROLL":
            action = ""
        try:
            challenge = face_service.issue_liveness_challenge(
                staff=target,
                requested_by=request.user,
                purpose=purpose,
                action=action,
                request=request,
            )
        except DjangoValidationError as exc:
            _raise_django(exc)
        if face_service.pad_required():
            from .services import face_pad_service

            challenge["pad_required"] = True
            challenge["pad_min_frames"] = face_pad_service._setting_int("FACE_PAD_MIN_FRAMES", 3)
            challenge["pad_max_frames"] = face_pad_service._setting_int("FACE_PAD_MAX_FRAMES", 8)
        else:
            challenge["pad_required"] = False
        return success_response(challenge)
