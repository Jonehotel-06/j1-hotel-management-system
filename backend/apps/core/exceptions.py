# apps/core/exceptions.py
"""Domain exceptions mapped to machine-readable API error codes.

The frontend keys behavior off `code` (see docs/FRONTEND_CONTRACT.md).
"""
from rest_framework import status
from rest_framework.exceptions import APIException


class JOneAPIError(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_detail = "The request could not be completed."
    default_code = "ERROR"


class InvalidDatesError(JOneAPIError):
    default_detail = "The selected dates are invalid."
    default_code = "INVALID_DATES"


class CapacityExceededError(JOneAPIError):
    default_detail = "The guest or room count exceeds allowed capacity."
    default_code = "CAPACITY_EXCEEDED"


class RoomUnavailableError(JOneAPIError):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "No rooms of this type are available for the selected dates."
    default_code = "ROOM_UNAVAILABLE"


class BookingExpiredError(JOneAPIError):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "This booking has expired. Please start a new booking."
    default_code = "BOOKING_EXPIRED"


class BookingStateError(JOneAPIError):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "The booking is not in a state that allows this action."
    default_code = "INVALID_BOOKING_STATE"


class CancellationNotAllowedError(JOneAPIError):
    default_detail = "This booking can no longer be cancelled."
    default_code = "CANCELLATION_NOT_ALLOWED"


class OfferNotApplicableError(JOneAPIError):
    default_detail = "This offer cannot be applied to the selected stay."
    default_code = "OFFER_NOT_APPLICABLE"


# An offer is OPTIONAL: rejecting one must never fail the whole quote. Each
# subclass carries its own code so the booking form can show the guest the
# specific reason on the offer field and re-price the stay without the code.
class OfferCodeInvalidError(OfferNotApplicableError):
    default_detail = "This offer code is not valid."
    default_code = "OFFER_CODE_INVALID"


class OfferExpiredError(OfferNotApplicableError):
    default_detail = "This offer has expired."
    default_code = "OFFER_EXPIRED"


class OfferNotStartedError(OfferNotApplicableError):
    default_detail = "This offer has not started yet."
    default_code = "OFFER_NOT_STARTED"


class OfferDoesNotCoverStayError(OfferNotApplicableError):
    default_detail = "This offer does not cover the whole of your stay."
    default_code = "OFFER_DOES_NOT_COVER_STAY"


class OfferStayTooShortError(OfferNotApplicableError):
    default_detail = "Your stay is shorter than this offer's minimum."
    default_code = "OFFER_STAY_TOO_SHORT"


class OfferStayTooLongError(OfferNotApplicableError):
    default_detail = "Your stay is longer than this offer's maximum."
    default_code = "OFFER_STAY_TOO_LONG"


class OfferRoomTypeNotEligibleError(OfferNotApplicableError):
    default_detail = "This offer does not apply to the selected room type."
    default_code = "OFFER_ROOM_TYPE_NOT_ELIGIBLE"


class OfferGuestRestrictedError(OfferNotApplicableError):
    """The guest has been barred from this specific offer by authorised staff.

    Distinct from the other ``OFFER_*`` codes so the desk (and the guest) is
    told exactly why the promotion did not apply, and can see that removing the
    restriction — not changing the dates or the room — is the way to restore it.
    """

    default_detail = "This guest is restricted from using this offer."
    default_code = "OFFER_GUEST_RESTRICTED"


class PaymentError(JOneAPIError):
    default_detail = "The payment could not be completed."
    default_code = "PAYMENT_FAILED"


class PaymentAlreadyCompletedError(JOneAPIError):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "This booking is already fully paid."
    default_code = "PAYMENT_ALREADY_COMPLETED"


class PaymentAmountMismatchError(JOneAPIError):
    default_detail = "The verified payment amount does not match the expected amount."
    default_code = "PAYMENT_AMOUNT_MISMATCH"


class PaymentNotConfiguredError(JOneAPIError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Online payments are not configured. Please contact the hotel."
    default_code = "PAYMENT_NOT_CONFIGURED"


class PaymentGatewayError(JOneAPIError):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_detail = "The payment gateway could not be reached. Please try again."
    default_code = "PAYMENT_GATEWAY_ERROR"


class OutstandingBalanceError(JOneAPIError):
    default_detail = "The booking has an outstanding balance."
    default_code = "OUTSTANDING_BALANCE"


class RestaurantTableSessionConflictError(JOneAPIError):
    """The table/session state changed or still has work preventing closure."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = "The restaurant table session conflicts with current table/order state."
    default_code = "TABLE_SESSION_CONFLICT"


class PosStockConflictError(JOneAPIError):
    """A POS/room-service order line cannot be fulfilled from its stock source.

    Raised by POS order entry when stock validation finds an item out of stock,
    a requested quantity beyond what its designated store can fulfil, or a
    stock-tracked product whose inventory mapping/location is not configured.
    The refusal carries the affected product, store and quantities in
    ``errors`` (see :attr:`errors_payload`) so the POS page can show the exact
    server-side figures without parsing prose. It deliberately uses HTTP 409 —
    the same family as ``ROOM_UNAVAILABLE`` — because the request was
    well-formed but the stock state conflicts with it.
    """

    status_code = status.HTTP_409_CONFLICT
    default_detail = "The requested quantity is not available from the item's stock location."
    default_code = "POS_STOCK_CONFLICT"

    def __init__(self, detail=None, *, context=None):
        super().__init__(detail)
        self.stock_context = dict(context or {})

    @property
    def errors_payload(self):
        return self.stock_context or None


class ServiceQRExpiredError(JOneAPIError):
    """A printed service QR token has passed its validity window (distinct from invalid/revoked)."""

    status_code = status.HTTP_410_GONE
    default_detail = "This QR code has expired. Please ask the hotel team for a new one."
    default_code = "QR_LINK_EXPIRED"


class StaffSignInRestrictedError(JOneAPIError):
    """Operational staff password was valid, but the request was not made at the Receptionist Desktop.

    The observed client address travels with the refusal (``errors.client_ip``)
    because the person who can fix it is an administrator, and the only thing
    they need is the address to register for that desk. It is the caller's own
    address, revealed only after their credentials have been verified.
    """

    status_code = status.HTTP_403_FORBIDDEN
    default_detail = (
        "Staff sign-in is available only from the Receptionist Desktop. "
        "Ask the front desk to sign you in, or contact an administrator."
    )
    default_code = "STAFF_SIGN_IN_RESTRICTED"
    network_mismatch_detail = (
        "This device is outside the network the Front Desk desktop is pinned to. "
        "Sign in from the front desk, or ask an administrator to update it."
    )

    def __init__(self, detail=None, *, client_ip="", network_mismatch=False,
                 unusable_saved_addresses=(), front_desk_workstation_missing=False):
        if detail is None and network_mismatch:
            detail = self.network_mismatch_detail
        super().__init__(detail)
        self.client_ip = str(client_ip or "")
        self.network_mismatch = bool(network_mismatch)
        self.unusable_saved_addresses = [str(v) for v in (unusable_saved_addresses or []) if str(v).strip()]
        self.front_desk_workstation_missing = bool(front_desk_workstation_missing)

    @property
    def errors_payload(self):
        payload = {}
        if self.client_ip:
            payload["client_ip"] = self.client_ip
            # An address from a private/shared range is the hosting platform's
            # own proxy, not the desk: telling an administrator to register it
            # sends them in a circle, because it changes per request and no
            # browser can ever arrive from it. The UI uses this flag to say so.
            from apps.core.client_ip import is_infrastructure_address

            if is_infrastructure_address(self.client_ip):
                payload["client_ip_is_infrastructure"] = True
        if self.network_mismatch:
            payload["reason"] = "front_desk_ip_mismatch"
        if self.front_desk_workstation_missing:
            # No active FRONT_DESK workstation exists, so NO address or key can
            # authorize this browser yet: registering the address alone (the
            # instruction the refusal otherwise gives) is a dead end until the
            # workstation record exists. The UI uses this to say which step is
            # actually missing instead of repeating the address advice.
            payload["no_active_front_desk_workstation"] = True
        if self.unusable_saved_addresses:
            # The SAVED value (hotel settings and/or a workstation) is a hosting
            # or private address, so no public browser can ever match it.
            # Editing that value is the fix; widening it is not. The value
            # travels back so the person fixing it sees what to replace.
            payload["configured_address_unusable"] = True
            payload["configured_front_desk_address"] = ", ".join(self.unusable_saved_addresses)
        return payload or None



class FaceVerificationFailedError(JOneAPIError):
    """Clock-in/out refused because facial verification did not pass. No attendance is written."""

    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_detail = "Facial verification did not pass, so attendance was not recorded."
    default_code = "FACE_VERIFICATION_FAILED"


class FaceLivenessFailedError(JOneAPIError):
    """The camera challenge was missing, expired, replayed or not answered.

    A liveness failure never creates an enrollment/attendance record. The
    machine-readable reason is returned in ``errors.reason`` so the desk can
    tell the staff member what to do next (retry the blink, reload the camera,
    sign in again) without exposing any biometric value.
    """

    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_detail = "Facial liveness verification did not pass."
    default_code = "FACE_LIVENESS_FAILED"

    def __init__(self, detail=None, *, reason: str = ""):
        super().__init__(detail)
        self.liveness_reason = str(reason or "")[:48]

    @property
    def errors_payload(self):
        return {"reason": self.liveness_reason} if self.liveness_reason else None


class FacePadUnavailableError(JOneAPIError):
    """The server could not run its PAD/face-embedding models.

    This is a deployment/operations fault, not a failed face. It fails closed
    (no attendance or enrollment) and is retryable once the server is fixed.
    """

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = (
        "Facial presentation-attack detection is temporarily unavailable. "
        "No attendance was recorded. Please try again shortly."
    )
    default_code = "FACE_PAD_UNAVAILABLE"
