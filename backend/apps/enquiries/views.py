# apps/enquiries/views.py
import logging

from drf_spectacular.utils import extend_schema
from rest_framework import generics, status
from rest_framework.exceptions import NotFound
from rest_framework.permissions import AllowAny
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.core.permissions import IsEnquiryStaff, IsManagerOrAdmin
from apps.core.responses import success_response
from apps.payments.schema_compat import attach_refund_summaries_to_enquiries

from .models import Enquiry
from .serializers import (
    CancellationActionSerializer,
    EnquiryAdminSerializer,
    EnquiryCreateSerializer,
    EnquiryReplyHistorySerializer,
    EnquiryReplySerializer,
    PublicCancellationStatusSerializer,
)
from . import services

logger = logging.getLogger("apps")


@extend_schema(tags=["Enquiries"], summary="Submit a contact/enquiry message")
class EnquiryCreateView(APIView):
    permission_classes = [AllowAny]
    serializer_class = EnquiryCreateSerializer
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "enquiry"

    def post(self, request):
        serializer = EnquiryCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if serializer.is_honeypot_filled():
            # Silently "accept" spam: no row, no signal to the bot.
            logger.info("Honeypot enquiry dropped from %s", request.META.get("REMOTE_ADDR"))
            return success_response(
                message="Thank you for your message. The hotel team will respond shortly.",
                status=status.HTTP_201_CREATED,
            )

        enquiry = services.create_enquiry(serializer.validated_data, request=request)
        payload = {}
        message = "Thank you for your message. The hotel team will respond shortly."
        if enquiry.enquiry_type == Enquiry.EnquiryType.CANCELLATION:
            payload = {
                "cancellation_reference": enquiry.cancellation_reference,
                "status_url": services.cancellation_status_link(
                    enquiry, getattr(enquiry, "raw_public_access_token", "")
                ),
                "booking_reference": enquiry.booking_reference,
                "status": enquiry.cancellation_status,
            }
            message = "Cancellation/refund request received. Your booking has not been cancelled until the hotel reviews and approves it."
        return success_response(payload, message=message, status=status.HTTP_201_CREATED)


@extend_schema(tags=["Enquiries"], summary="Safe public cancellation request status")
class CancellationStatusView(APIView):
    permission_classes = [AllowAny]
    serializer_class = PublicCancellationStatusSerializer
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "enquiry"

    def get(self, request, reference):
        token = request.query_params.get("token") or request.headers.get("X-Cancellation-Access-Token", "")
        enquiry = services.get_public_cancellation_status(reference, token)
        return success_response(PublicCancellationStatusSerializer(enquiry).data)


@extend_schema(tags=["Admin · Enquiries"])
class EnquiryAdminListView(generics.ListAPIView):
    permission_classes = [IsEnquiryStaff]
    serializer_class = EnquiryAdminSerializer

    def get_queryset(self):
        qs = (
            Enquiry.objects.select_related(
                "related_booking", "related_booking__guest", "related_booking__room_type",
                "related_payment", "processed_by",
            )
            .order_by("-created_at")
        )
        params = self.request.query_params
        if status_param := params.get("status"):
            qs = qs.filter(status=status_param.upper())
        if enquiry_type := params.get("type") or params.get("enquiry_type"):
            qs = qs.filter(enquiry_type=enquiry_type.upper())
        if cancellation_status := params.get("cancellation_status"):
            qs = qs.filter(cancellation_status=cancellation_status.upper())
        if refund_status := params.get("refund_status"):
            qs = qs.filter(refund_status=refund_status.upper())
        if search := params.get("search"):
            from django.db.models import Q

            qs = qs.filter(
                Q(name__icontains=search)
                | Q(email__icontains=search)
                | Q(phone__icontains=search)
                | Q(subject__icontains=search)
                | Q(message__icontains=search)
                | Q(cancellation_reference__icontains=search)
                | Q(booking_reference__icontains=search)
                | Q(payment_reference__icontains=search)
                | Q(related_booking__booking_reference__icontains=search)
                | Q(related_payment__reference__icontains=search)
                | Q(related_payment__transaction_id__icontains=search)
            ).distinct()
        return qs

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        if page is not None:
            attach_refund_summaries_to_enquiries(page)
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        items = attach_refund_summaries_to_enquiries(queryset)
        serializer = self.get_serializer(items, many=True)
        return success_response(serializer.data)


@extend_schema(tags=["Admin · Enquiries"])
class EnquiryAdminDetailView(generics.RetrieveUpdateAPIView):
    permission_classes = [IsEnquiryStaff]
    http_method_names = ["get", "patch", "head", "options"]
    serializer_class = EnquiryAdminSerializer

    def get_queryset(self):
        return Enquiry.objects.select_related(
            "related_booking", "related_booking__guest", "related_booking__room_type",
            "related_payment", "processed_by",
        )

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        attach_refund_summaries_to_enquiries([instance])
        return success_response(self.get_serializer(instance).data)

    def partial_update(self, request, *args, **kwargs):
        instance = self.get_object()
        before = {"status": instance.status, "internal_notes": instance.internal_notes}
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()
        if before["status"] != instance.status:
            from apps.audit.services import log_action

            log_action(actor=request.user, action="ENQUIRY_STATUS_CHANGED", instance=instance,
                       changes={"status": [before["status"], instance.status]}, request=request)
        attach_refund_summaries_to_enquiries([instance])
        return success_response(self.get_serializer(instance).data, message="Enquiry updated.")


@extend_schema(tags=["Admin · Enquiries"], summary="Reply to the guest by email")
class EnquiryReplyView(APIView):
    """Send a staff-written reply to the guest who submitted this enquiry.

    Authorisation is the enquiry-queue permission the rest of the page already
    uses (``IsEnquiryStaff``), so a role that cannot read the queue cannot mail
    a guest either. The recipient is taken from the stored enquiry — never from
    the request body — and the response only reports "sent" when the email
    provider actually accepted the message; a delivery failure is answered as a
    failure with a safe reason so the desk can retry deliberately.
    """

    permission_classes = [IsEnquiryStaff]
    serializer_class = EnquiryReplySerializer

    def get(self, request, pk):
        """Reply history for this enquiry (who answered, when, and outcome)."""
        enquiry = Enquiry.objects.filter(pk=pk).first()
        if enquiry is None:
            raise NotFound("This enquiry no longer exists.")
        rows = services.enquiry_reply_history(enquiry)
        return success_response(EnquiryReplyHistorySerializer(rows, many=True).data)

    def post(self, request, pk):
        serializer = EnquiryReplySerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        idempotency_key = (
            data.get("idempotency_key")
            or request.headers.get("Idempotency-Key", "")
        )
        outcome = services.reply_to_enquiry(
            enquiry_id=pk,
            staff_user=request.user,
            subject=data.get("subject", ""),
            message=data["message"],
            request=request,
            idempotency_key=idempotency_key,
        )
        payload = {
            "sent": outcome["sent"],
            "idempotent": outcome["idempotent"],
            "recipient": outcome["recipient"],
            "subject": outcome["subject"],
            "email_log_id": outcome["email_log_id"],
            "delivery_status": outcome["status"],
        }
        if not outcome["sent"]:
            # Never report success for an email the provider did not accept.
            # A 200 with an explicit ``sent: false`` (and the logged reason) is
            # used deliberately instead of a 5xx: the compose window must stay
            # usable so the desk can retry, and the shared API client treats a
            # 5xx as an unknown outcome. `sent` is the authority, and it is
            # never true unless the provider accepted the message.
            payload["error"] = outcome["error"]
            return success_response(
                payload,
                message=(
                    "The reply was NOT sent: the email provider rejected or could not "
                    "deliver it. The failure was recorded against this enquiry; retry "
                    "when the provider is reachable."
                ),
                status=status.HTTP_200_OK,
            )
        enquiry = Enquiry.objects.select_related(
            "related_booking", "related_booking__guest", "related_booking__room_type",
            "related_payment", "processed_by",
        ).get(pk=pk)
        payload["enquiry"] = EnquiryAdminSerializer(
            enquiry, context={"request": request}
        ).data
        payload["history"] = EnquiryReplyHistorySerializer(
            services.enquiry_reply_history(enquiry), many=True
        ).data
        return success_response(
            payload,
            message=f"Reply sent to {outcome['recipient']}.",
            status=status.HTTP_200_OK,
        )


class _CancellationActionView(APIView):
    permission_classes = [IsEnquiryStaff]
    serializer_class = CancellationActionSerializer

    def post(self, request, pk):
        serializer = CancellationActionSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        enquiry = self.perform(pk, request, serializer.validated_data)
        enquiry = Enquiry.objects.select_related(
            "related_booking", "related_booking__guest", "related_booking__room_type",
            "related_payment", "processed_by",
        ).get(pk=enquiry.pk)
        attach_refund_summaries_to_enquiries([enquiry])
        return success_response(EnquiryAdminSerializer(enquiry, context={"request": request}).data, message=self.success_message)


@extend_schema(tags=["Admin · Enquiries"], summary="Mark a cancellation request under review")
class CancellationReviewView(_CancellationActionView):
    success_message = "Cancellation request marked under review."

    def perform(self, pk, request, data):
        try:
            return services.mark_under_review(pk, staff_user=request.user, notes=data.get("notes", ""), request=request)
        except Enquiry.DoesNotExist:
            raise NotFound()


@extend_schema(tags=["Admin · Enquiries"], summary="Approve a cancellation request and cancel its booking")
class CancellationApproveView(_CancellationActionView):
    permission_classes = [IsManagerOrAdmin]
    success_message = "Cancellation approved and booking cancelled. Refund is not complete until provider confirmation."

    def perform(self, pk, request, data):
        try:
            return services.approve_cancellation(
                pk,
                staff_user=request.user,
                notes=data.get("notes", ""),
                resolution=data.get("resolution", ""),
                request=request,
            )
        except Enquiry.DoesNotExist:
            raise NotFound()


@extend_schema(tags=["Admin · Enquiries"], summary="Reject a cancellation request")
class CancellationRejectView(_CancellationActionView):
    permission_classes = [IsManagerOrAdmin]
    success_message = "Cancellation request rejected."

    def perform(self, pk, request, data):
        try:
            return services.reject_cancellation(
                pk,
                staff_user=request.user,
                notes=data.get("notes", ""),
                resolution=data.get("resolution", ""),
                request=request,
            )
        except Enquiry.DoesNotExist:
            raise NotFound()


@extend_schema(tags=["Admin · Enquiries"], summary="Close a cancellation request")
class CancellationCloseView(_CancellationActionView):
    success_message = "Cancellation request closed."

    def perform(self, pk, request, data):
        try:
            return services.close_request(pk, staff_user=request.user, notes=data.get("notes", ""), request=request)
        except Enquiry.DoesNotExist:
            raise NotFound()


@extend_schema(tags=["Admin · Enquiries"], summary="Initiate an approved Paystack refund")
class CancellationProcessRefundView(APIView):
    permission_classes = [IsManagerOrAdmin]
    serializer_class = CancellationActionSerializer

    def post(self, request, pk):
        serializer = CancellationActionSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        from apps.payments.services import payment_service

        try:
            enquiry = Enquiry.objects.get(pk=pk)
        except Enquiry.DoesNotExist:
            raise NotFound()
        refund = payment_service.initiate_cancellation_refund(
            enquiry=enquiry,
            staff_user=request.user,
            customer_note=serializer.validated_data.get("customer_note", ""),
            merchant_note=serializer.validated_data.get("merchant_note", ""),
            request=request,
        )
        enquiry = Enquiry.objects.select_related(
            "related_booking", "related_booking__guest", "related_booking__room_type",
            "related_payment", "processed_by",
        ).get(pk=enquiry.pk)
        attach_refund_summaries_to_enquiries([enquiry])
        return success_response(
            {
                "refund": {
                    "id": refund.pk,
                    "status": refund.status,
                    "amount": str(refund.amount),
                    "paystack_refund_reference": refund.paystack_refund_reference,
                    "paystack_transaction_reference": refund.paystack_transaction_reference,
                },
                "cancellation_request": EnquiryAdminSerializer(enquiry, context={"request": request}).data,
            },
            message="Refund request submitted. Awaiting Paystack confirmation.",
            status=status.HTTP_202_ACCEPTED,
        )
