"""Scoped Mini Mart return/receipt request contracts."""
from decimal import Decimal

from rest_framework import serializers

from .models import MiniMartReturn


class MiniMartReturnLineInputSerializer(serializers.Serializer):
    sale_line_id = serializers.IntegerField(min_value=1)
    quantity = serializers.IntegerField(min_value=1, max_value=999)


class MiniMartReturnCreateSerializer(serializers.Serializer):
    lines = MiniMartReturnLineInputSerializer(many=True, allow_empty=False, max_length=100)
    reason = serializers.CharField(required=False, allow_blank=True, max_length=255, default="")
    notes = serializers.CharField(required=False, allow_blank=True, max_length=2000, default="")
    received_by = serializers.CharField(required=False, allow_blank=True, max_length=120, default="")
    refund_method = serializers.ChoiceField(
        choices=MiniMartReturn.RefundMethod.choices, required=False,
        default=MiniMartReturn.RefundMethod.NONE,
    )
    cash_session_reference = serializers.CharField(
        required=False, allow_blank=True, max_length=64, default=""
    )
    idempotency_key = serializers.CharField(max_length=120)

    def to_internal_value(self, data):
        unknown = set(data) - set(self.fields)
        if unknown:
            raise serializers.ValidationError({key: "This field is not accepted." for key in unknown})
        return super().to_internal_value(data)

    def validate_lines(self, value):
        ids = [line["sale_line_id"] for line in value]
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError("Combine duplicate sale lines into one return line.")
        return sorted(value, key=lambda line: line["sale_line_id"])

    def validate(self, attrs):
        method = attrs.get("refund_method") or MiniMartReturn.RefundMethod.NONE
        reference = str(attrs.get("cash_session_reference") or "").strip()
        if method == MiniMartReturn.RefundMethod.CASH and not reference:
            raise serializers.ValidationError({
                "cash_session_reference": "A cash refund requires your own open cash session."
            })
        if method != MiniMartReturn.RefundMethod.CASH and reference:
            raise serializers.ValidationError({
                "cash_session_reference": "Only a cash refund uses a cash session."
            })
        return attrs


class MiniMartRefundConfirmSerializer(serializers.Serializer):
    refund_method = serializers.ChoiceField(
        choices=[
            MiniMartReturn.RefundMethod.CASH,
            MiniMartReturn.RefundMethod.CARD,
            MiniMartReturn.RefundMethod.BANK_TRANSFER,
        ],
        required=False,
    )
    provider_reference = serializers.CharField(
        required=False, allow_blank=True, max_length=120, default=""
    )
    cash_session_reference = serializers.CharField(
        required=False, allow_blank=True, max_length=64, default=""
    )
    succeeded = serializers.BooleanField(required=False, default=True)
    failure_reason = serializers.CharField(
        required=False, allow_blank=True, max_length=500, default=""
    )


class MiniMartReceiptIssueSerializer(serializers.Serializer):
    width = serializers.ChoiceField(choices=["58", "80"], required=False, default="80")


class MiniMartReceiptQuerySerializer(serializers.Serializer):
    """Validated GET query for the authoritative receipt payload."""

    width = serializers.ChoiceField(choices=["58", "80"], required=False, default="80")
