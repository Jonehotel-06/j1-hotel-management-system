"""Retail configuration and links; inventory, POS and finance remain authoritative."""
from decimal import Decimal
from django.db import models
from django.db.models import Q
from apps.core.models import TimeStampedModel


class MiniMartCategory(TimeStampedModel):
    """A hotel-configured retail category; names are deduplicated in the API."""

    name = models.CharField(max_length=120, unique=True)
    description = models.CharField(max_length=255, blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["name"]

    def save(self, *args, **kwargs):
        self.name = str(self.name or "").strip()
        return super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class MiniMartProduct(TimeStampedModel):
    item = models.OneToOneField("inventory.StockItem", on_delete=models.PROTECT, related_name="minimart_product")
    location = models.ForeignKey("inventory.StockLocation", on_delete=models.PROTECT, related_name="minimart_products")
    category = models.ForeignKey(
        MiniMartCategory, null=True, blank=True, on_delete=models.PROTECT,
        related_name="minimart_products",
    )
    description = models.TextField(blank=True, default="")
    selling_price = models.DecimalField(max_digits=12, decimal_places=2)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(selling_price__gt=Decimal("0")), name="minimart_positive_price")]

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.item_id and self.item.item_type != "SELLABLE_PRODUCT":
            raise ValidationError({"item": "Classify the inventory item as a sellable product first."})
        if self.item_id and self.item.currency.upper() != "NGN":
            raise ValidationError({"item": "Mini Mart currently supports NGN only."})

    def __str__(self):
        return str(self.item)


class MiniMartSale(TimeStampedModel):
    order = models.OneToOneField("pos.PosOrder", on_delete=models.PROTECT, related_name="minimart_sale")
    guest = models.ForeignKey("bookings.Guest", null=True, blank=True, on_delete=models.PROTECT, related_name="minimart_sales")
    booking = models.ForeignKey("bookings.Booking", null=True, blank=True, on_delete=models.PROTECT, related_name="minimart_sales")
    room_number = models.CharField(max_length=200, blank=True, default="")
    source_key = models.CharField(max_length=96, unique=True)
    payload_fingerprint = models.CharField(max_length=64)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["created_at"], name="minimart_sale_created_idx")]
        constraints = [models.CheckConstraint(condition=Q(booking__isnull=True) | Q(guest__isnull=False), name="minimart_booking_requires_guest")]

    def save(self, *args, **kwargs):
        if self.pk:
            from django.core.exceptions import ValidationError
            raise ValidationError("Mini Mart sales evidence is append-only.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Mini Mart sales evidence cannot be deleted.")


class MiniMartSaleLine(models.Model):
    sale = models.ForeignKey(MiniMartSale, on_delete=models.PROTECT, related_name="lines")
    product = models.ForeignKey(MiniMartProduct, on_delete=models.PROTECT, related_name="sale_lines")
    order_line = models.OneToOneField("pos.PosOrderLine", on_delete=models.PROTECT, related_name="minimart_line")
    movement = models.OneToOneField("inventory.StockMovement", on_delete=models.PROTECT, related_name="minimart_line")

    def save(self, *args, **kwargs):
        if self.pk:
            from django.core.exceptions import ValidationError
            raise ValidationError("Mini Mart sales evidence is append-only.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Mini Mart sales evidence cannot be deleted.")


def _minimart_return_reference():
    from django.utils import timezone
    import secrets
    return f"MRT-{timezone.now():%Y%m%d}-{secrets.token_hex(8).upper()}"


def _minimart_receipt_reference():
    from django.utils import timezone
    import secrets
    return f"MRC-{timezone.now():%Y%m%d}-{secrets.token_hex(8).upper()}"


class MiniMartReturn(TimeStampedModel):
    """An append-only Mini Mart return with a controlled refund lifecycle.

    The sale, its order, the original stock issue and the posted charge are
    never edited.  A return records what came back, creates source-keyed
    inbound stock movements and one compensating finance entry, and only then
    exposes a refund obligation.  Only the refund workflow fields may advance
    after the return has been posted.
    """

    class RefundStatus(models.TextChoices):
        NOT_DUE = "NOT_DUE", "Nothing to refund"
        PENDING = "PENDING", "Refund outstanding"
        AWAITING_APPROVAL = "AWAITING_APPROVAL", "Awaiting manager approval"
        PROCESSING = "PROCESSING", "Awaiting provider confirmation"
        COMPLETED = "COMPLETED", "Refund completed"
        FAILED = "FAILED", "Refund failed"

    class RefundMethod(models.TextChoices):
        CASH = "CASH", "Cash from the drawer"
        CARD = "CARD", "Card / POS terminal"
        BANK_TRANSFER = "BANK_TRANSFER", "Bank transfer"
        NONE = "NONE", "No cash refund (bill reduced)"

    reference = models.CharField(max_length=64, unique=True, db_index=True, default=_minimart_return_reference)
    idempotency_key = models.CharField(max_length=120, null=True, blank=True, unique=True)
    sale = models.ForeignKey(MiniMartSale, on_delete=models.PROTECT, related_name="returns")
    order = models.ForeignKey("pos.PosOrder", on_delete=models.PROTECT, related_name="minimart_returns")
    reason = models.CharField(max_length=255, blank=True, default="")
    notes = models.TextField(blank=True, default="")
    received_by = models.CharField(max_length=120, blank=True, default="")

    original_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    returned_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    final_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    refund_due = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))

    refund_method = models.CharField(
        max_length=20, choices=RefundMethod.choices, default=RefundMethod.NONE, db_index=True
    )
    refund_status = models.CharField(
        max_length=20, choices=RefundStatus.choices, default=RefundStatus.NOT_DUE, db_index=True
    )
    refund_reference = models.CharField(max_length=120, blank=True, default="", db_index=True)
    refund_recorded_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="minimart_refunds_recorded",
    )
    refund_recorded_at = models.DateTimeField(null=True, blank=True)
    refund_failure_reason = models.CharField(max_length=500, blank=True, default="")
    refund_cash_session = models.ForeignKey(
        "finance.CashSession", null=True, blank=True, on_delete=models.PROTECT,
        related_name="minimart_refund_returns",
    )
    approval = models.ForeignKey(
        "finance.ApprovalRequest", null=True, blank=True, on_delete=models.PROTECT,
        related_name="minimart_returns",
    )
    credit_transaction = models.OneToOneField(
        "finance.FinancialTransaction", null=True, blank=True, on_delete=models.PROTECT,
        related_name="minimart_return_credit",
    )
    refund_transaction = models.OneToOneField(
        "finance.FinancialTransaction", null=True, blank=True, on_delete=models.PROTECT,
        related_name="minimart_return_refund",
    )
    recorded_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="minimart_returns_recorded",
    )
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["order", "-created_at"], name="mm_return_order_idx"),
            models.Index(fields=["refund_status", "-created_at"], name="mm_return_refund_idx"),
        ]

    _MUTABLE_AFTER_POST = frozenset({
        "refund_status", "refund_method", "refund_reference", "refund_recorded_by",
        "refund_recorded_at", "refund_failure_reason", "refund_cash_session",
        "refund_transaction", "approval", "credit_transaction", "metadata", "updated_at",
    })

    def save(self, *args, **kwargs):
        if self.pk:
            update_fields = set(kwargs.get("update_fields") or ())
            if not update_fields:
                from django.core.exceptions import ValidationError
                raise ValidationError(
                    "A posted Mini Mart return is immutable; update its refund state explicitly."
                )
            if not update_fields.issubset(self._MUTABLE_AFTER_POST):
                from django.core.exceptions import ValidationError
                raise ValidationError(
                    "A posted Mini Mart return is immutable; only its refund state may advance."
                )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Mini Mart return evidence cannot be deleted.")

    def __str__(self):
        return f"{self.reference} · {self.sale.order.reference} · {self.returned_amount}"


class MiniMartReturnLine(models.Model):
    """Immutable item/quantity/value evidence for one Mini Mart return."""

    return_record = models.ForeignKey(MiniMartReturn, on_delete=models.PROTECT, related_name="lines")
    sale_line = models.ForeignKey(MiniMartSaleLine, on_delete=models.PROTECT, related_name="return_lines")
    order_line = models.ForeignKey("pos.PosOrderLine", on_delete=models.PROTECT, related_name="minimart_return_lines")
    quantity_returned = models.PositiveIntegerField()
    item_name = models.CharField(max_length=180, blank=True, default="")
    item_sku = models.CharField(max_length=64, blank=True, default="")
    unit_net_price = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    line_net_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    restock_quantity = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal("0.0000"))
    restock_movement = models.OneToOneField(
        "inventory.StockMovement", null=True, blank=True, on_delete=models.PROTECT,
        related_name="minimart_return_line",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pk"]
        indexes = [
            models.Index(fields=["order_line", "return_record"], name="mm_return_line_order_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["return_record", "sale_line"], name="mm_return_one_line_per_sale_line"
            ),
            models.CheckConstraint(
                condition=Q(quantity_returned__gte=1), name="mm_return_positive_quantity"
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            from django.core.exceptions import ValidationError
            raise ValidationError("Mini Mart return lines are append-only.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Mini Mart return lines cannot be deleted.")


class MiniMartReceipt(TimeStampedModel):
    """Append-only snapshot of a receipt issued from Mini Mart evidence.

    Printing is an auditable event, but the payload is always rebuilt from the
    authoritative sale, tenders, returns and folio state before it is stored.
    The snapshot proves what the guest was handed without ever making paper
    the source of truth.
    """

    reference = models.CharField(max_length=64, unique=True, db_index=True, default=_minimart_receipt_reference)
    sale = models.ForeignKey(MiniMartSale, on_delete=models.PROTECT, related_name="receipts")
    order = models.ForeignKey("pos.PosOrder", on_delete=models.PROTECT, related_name="minimart_receipts")
    issued_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="minimart_receipts_issued",
    )
    width = models.CharField(max_length=2, default="80")
    payment_basis = models.CharField(max_length=20, blank=True, default="")
    total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["sale", "-created_at"], name="mm_receipt_sale_idx")]

    def save(self, *args, **kwargs):
        if self.pk:
            from django.core.exceptions import ValidationError
            raise ValidationError("Mini Mart receipt snapshots are append-only.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("Mini Mart receipt snapshots cannot be deleted.")

    def __str__(self):
        return f"{self.reference} · {self.sale.order.reference}"
