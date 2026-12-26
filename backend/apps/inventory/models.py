"""Authoritative stock ledger, balance projection, suppliers, and procurement records."""
import secrets
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

from apps.core.models import TimeStampedModel
from apps.core.utils import hotel_today

ZERO = Decimal("0.00")
POSITIVE = MinValueValidator(Decimal("0.0001"))


class StockDepartment(models.TextChoices):
    """Receiving department for an internal stock issue or return.

    The codes mirror the 11 approved ``accounts.Workstation.Department`` codes
    plus the store-facing ``LAUNDRY`` operational service area and ``OTHER``
    so a legitimate unlisted service area can still be recorded with a
    free-text recipient and reason rather than being blocked.
    """

    MANAGEMENT = "MANAGEMENT", "General Manager"
    ACCOUNTS = "ACCOUNTS", "Accountant"
    PROCUREMENT = "PROCUREMENT", "Admin Manager/Procurement"
    KITCHEN = "KITCHEN", "Chefs"
    KITCHEN_ASSISTANT = "KITCHEN_ASSISTANT", "Kitchen Assistant"
    RESTAURANT = "RESTAURANT", "Waiters/Waitresses"
    PORTER = "PORTER", "Porters"
    FRONT_DESK = "FRONT_DESK", "Receptionist"
    HOUSEKEEPING = "HOUSEKEEPING", "Housekeepers"
    INVENTORY = "INVENTORY", "Store Keeper"
    SECURITY = "SECURITY", "Security"
    LAUNDRY = "LAUNDRY", "Laundry"
    OTHER = "OTHER", "Other department"



class StockUnit(TimeStampedModel):
    """A hotel-configured measurement token; conversions are never guessed.

    ``StockItem.base_unit`` stays a token for existing ledger rows to remain
    valid. This catalogue makes the choices configurable (cups, painter,
    portions, pieces, sachets, cans, packs, bottles, cartons, tins, bags,
    loaves, …) without hard-coding a list in the browser. A unit does NOT carry
    a conversion factor: a different counting unit requires an explicitly
    entered base-unit factor at recording time.
    """

    code = models.CharField(max_length=30, unique=True)
    label = models.CharField(max_length=80)
    description = models.CharField(max_length=255, blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["code"]

    def save(self, *args, **kwargs):
        self.code = str(self.code or "").strip().upper()
        if not self.label:
            self.label = self.code
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.code} · {self.label}"


class StockLocation(TimeStampedModel):
    class OperationalRole(models.TextChoices):
        GENERAL = "GENERAL", "General store"
        MAIN = "MAIN", "Main Store"
        KITCHEN = "KITCHEN", "Kitchen Store"
        BAR = "BAR", "Bar Store"

    code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=120, unique=True)
    description = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)
    #: The configured Reception Department shelf. The old ``RECEPTION`` code
    #: remains a migration fallback for existing installations, but the UI and
    #: services use this persisted flag so a location is never hard-coded.
    is_reception = models.BooleanField(default=False, db_index=True)
    # Blank preserves the exact-name/code compatibility for existing sites.
    # Explicit GENERAL lets the hotel disambiguate a legacy name or code.
    operational_role = models.CharField(max_length=10, choices=OperationalRole.choices, blank=True, default="", db_index=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.code} · {self.name}"


class Supplier(TimeStampedModel):
    class Status(models.TextChoices):
        ACTIVE = "ACTIVE", "Active"
        INACTIVE = "INACTIVE", "Inactive"

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    name = models.CharField(max_length=255, unique=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.ACTIVE, db_index=True)
    contact_name = models.CharField(max_length=160, blank=True, default="")
    email = models.EmailField(blank=True, default="")
    phone = models.CharField(max_length=40, blank=True, default="")
    address = models.TextField(blank=True, default="")
    payment_terms = models.CharField(max_length=160, blank=True, default="")
    tax_reference = models.CharField(max_length=120, blank=True, default="")
    notes = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class StockItem(TimeStampedModel):
    """One stocked thing, classified by HOW the hotel actually uses it.

    The four item types exist so the same physical goods are consumed by the
    right mechanism instead of one blanket rule:

    * ``SELLABLE_PRODUCT`` — a bar bottle, beer crate or packaged water sold
      through POS exactly as it is stocked. Depletion is either an explicit
      direct-sale configuration (one menu unit = N base units from one named
      store) or a real recipe; it is never inferred.
    * ``RECIPE_INGREDIENT`` — rice, seasoning, oil, tomatoes, meat. Depletion
      happens only through a ``StockRecipe`` that states how much of each
      ingredient one menu unit consumes, in the ingredient's own unit.
    * ``CONSUMABLE`` — cleaning products, laundry detergent, toiletries. These
      never appear on a POS menu; they leave the store through an internal
      issue to a department.
    * ``REUSABLE_ASSET`` — towels, bedsheets, glasses, plates, cutlery,
      equipment. Tracked in the same ledger, but an issue is a *custody*
      event, so the receiving department and the named recipient are required
      and must be returned before the item is written off.
    """

    class ItemType(models.TextChoices):
        SELLABLE_PRODUCT = "SELLABLE_PRODUCT", "Directly sellable product"
        RECIPE_INGREDIENT = "RECIPE_INGREDIENT", "Recipe ingredient"
        CONSUMABLE = "CONSUMABLE", "Operational consumable"
        REUSABLE_ASSET = "REUSABLE_ASSET", "Reusable asset"

    class ConsumptionMode(models.TextChoices):
        AUTOMATIC = "AUTOMATIC", "Automatic POS recipe / direct-sale deduction"
        MANUAL = "MANUAL", "Manual Store Keeper ingredient issue"

    sku = models.CharField(max_length=80, unique=True, db_index=True)
    name = models.CharField(max_length=255)
    category = models.CharField(max_length=120, blank=True, default="", db_index=True)
    #: Optional scanner/printed barcode for this stocked item (EAN/UPC or a
    #: Code 128 payload). NULL means "no barcode assigned", and NULLs are
    #: distinct in every supported backend, so any number of items may leave it
    #: unset. It exists so the store can search stock on hand by the number
    #: printed on the carton as well as by SKU, without ever letting two items
    #: claim the same barcode (which would make a scan ambiguous).
    barcode = models.CharField(max_length=64, unique=True, null=True, blank=True, db_index=True)
    #: How the hotel uses the item (see ``ItemType``). Defaults to CONSUMABLE so
    #: every pre-existing row keeps its current, non-POS behaviour until an
    #: authorised user classifies it.
    item_type = models.CharField(
        max_length=24, choices=ItemType.choices, default=ItemType.CONSUMABLE, db_index=True
    )
    #: The ACTIVE stock-consumption route. AUTOMATIC preserves every existing
    #: recipe/direct-sale workflow. MANUAL is an explicit Store Keeper decision:
    #: automatic POS recipe deductions for this ingredient are suppressed so a
    #: dish cannot be deducted twice. Recipes and historical data are retained.
    stock_consumption_mode = models.CharField(
        max_length=12, choices=ConsumptionMode.choices,
        default=ConsumptionMode.AUTOMATIC, db_index=True,
    )
    base_unit = models.CharField(max_length=30, default="UNIT")
    # Optional supplier packaging, recorded so staff can receive stock the way
    # it is actually bought (a pack or bag of loose pieces) while the ledger
    # always counts and costs the item's base unit. ``units_per_pack`` is how
    # many base units one pack/bag contains; ``pack_price`` is the last actual
    # price paid for one pack/bag. Both are references only: the authoritative
    # purchase cost remains the goods-receipt ledger and ``standard_cost`` is
    # always expressed per ONE base unit.
    units_per_pack = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(Decimal("0.01"))])
    pack_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(ZERO)])
    reorder_level = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO, validators=[MinValueValidator(ZERO)])
    standard_cost = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO, validators=[MinValueValidator(ZERO)])
    # Optional explicit NGN selling price per base unit for physical-stock valuation.
    # Null means no reliable price is configured; reports disclose it as missing.
    unit_selling_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(ZERO)])
    currency = models.CharField(max_length=3, default="NGN")
    preferred_supplier = models.ForeignKey(Supplier, null=True, blank=True, on_delete=models.SET_NULL, related_name="preferred_items")
    is_active = models.BooleanField(default=True, db_index=True)
    notes = models.TextField(blank=True, default="")
    # Explicit direct-sale configuration: "this stocked product IS this POS
    # menu item, sold one-for-one (or N base units per menu unit) out of this
    # store". It replaces the old SKU/name guesswork — nothing is deducted, and
    # no recipe is ever created, unless an authorised user configured this
    # here or a real StockRecipe exists. ``direct_sale_quantity`` is the number
    # of BASE units one menu unit consumes (a crate menu item = 24 bottles).
    direct_sale_menu_item = models.ForeignKey(
        "pos.MenuItem", null=True, blank=True, on_delete=models.PROTECT, related_name="direct_sale_stock_items"
    )
    direct_sale_quantity = models.DecimalField(
        max_digits=14, decimal_places=4, default=Decimal("1.0000"), validators=[POSITIVE]
    )
    direct_sale_location = models.ForeignKey(
        StockLocation, null=True, blank=True, on_delete=models.PROTECT, related_name="direct_sale_items"
    )

    class Meta:
        ordering = ["category", "name"]
        indexes = [models.Index(fields=["is_active", "category"])]
        constraints = [
            # One menu item can only be sold out of one stock item. Two stock
            # items claiming the same menu item would deduct the same sale
            # twice; the configuration itself forbids the double-count.
            #
            # Deliberately a PLAIN unique constraint, never a conditional one:
            # MySQL/MariaDB do not support partial (conditional) unique indexes,
            # so the condition would silently create NO constraint on those
            # servers (models.W036) and the double-deduction guard would be
            # missing exactly where the hotel deploys. NULLs count as distinct
            # in every supported backend, so unconfigured items (NULL menu
            # item) remain unconstrained — the behaviour the condition meant.
            models.UniqueConstraint(
                fields=["direct_sale_menu_item"],
                name="one_direct_sale_stock_item_per_menu_item",
            ),
        ]

    def __str__(self):
        return f"{self.sku} · {self.name}"

    def save(self, *args, **kwargs):
        # A blank barcode is "no barcode", never an empty string: an empty
        # string would collide with every other blank barcode on the unique
        # index and make the second item impossible to save.
        if self.barcode is not None:
            self.barcode = str(self.barcode).strip() or None
        return super().save(*args, **kwargs)

    @property
    def is_direct_sale_configured(self) -> bool:
        """True when this product deducts itself from an explicit configuration."""
        return bool(
            self.direct_sale_menu_item_id and self.direct_sale_location_id
            and self.direct_sale_quantity and self.direct_sale_quantity > Decimal("0.0000")
        )

    @property
    def is_reusable_asset(self) -> bool:
        return self.item_type == self.ItemType.REUSABLE_ASSET


class StockBalance(TimeStampedModel):
    """Locked projection; immutable movements remain the source of truth."""
    item = models.ForeignKey(StockItem, on_delete=models.PROTECT, related_name="balances")
    location = models.ForeignKey(StockLocation, on_delete=models.PROTECT, related_name="balances")
    quantity_on_hand = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO)
    last_movement_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["item", "location"], name="one_stock_balance_per_item_location")]
        indexes = [models.Index(fields=["location", "quantity_on_hand"])]

    def __str__(self):
        return f"{self.item.sku} @ {self.location.code}: {self.quantity_on_hand}"


class StockMovement(models.Model):
    """Append-only signed quantity movement. No mutable source-of-truth quantity exists."""
    class IssueMethod(models.TextChoices):
        AUTOMATIC = "AUTOMATIC", "Automatic POS consumption"
        MANUAL = "MANUAL", "Manual Store Keeper issue"

    class Type(models.TextChoices):
        OPENING = "OPENING", "Opening balance"
        RECEIPT = "RECEIPT", "Goods receipt"
        ISSUE = "ISSUE", "Operational issue"
        POS_CONSUMPTION = "POS_CONSUMPTION", "POS consumption"
        MAINTENANCE_ISSUE = "MAINTENANCE_ISSUE", "Maintenance part issue"
        MAINTENANCE_RETURN = "MAINTENANCE_RETURN", "Maintenance part return"
        TRANSFER_OUT = "TRANSFER_OUT", "Transfer out"
        TRANSFER_IN = "TRANSFER_IN", "Transfer in"
        ADJUSTMENT = "ADJUSTMENT", "Approved stock adjustment"
        WRITE_OFF = "WRITE_OFF", "Write-off"
        # An untouched, unopened item leaving the guest's bill and coming back
        # into the store (a bar bottle returned by the table). It is its own
        # type so a POS return can never be confused with an operational
        # issue return or a supplier return, and so stock reports can show the
        # returned quantity on its own line instead of netting it into sales.
        POS_RETURN = "POS_RETURN", "POS unopened-item return"

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    source_key = models.CharField(max_length=180, unique=True)
    item = models.ForeignKey(StockItem, on_delete=models.PROTECT, related_name="movements")
    location = models.ForeignKey(StockLocation, on_delete=models.PROTECT, related_name="movements")
    balance = models.ForeignKey(StockBalance, on_delete=models.PROTECT, related_name="movements")
    type = models.CharField(max_length=24, choices=Type.choices, db_index=True)
    quantity_delta = models.DecimalField(max_digits=14, decimal_places=4)
    unit_cost = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(ZERO)])
    currency = models.CharField(max_length=3, default="NGN")
    occurred_at = models.DateTimeField(default=timezone.now, db_index=True)
    source_reference = models.CharField(max_length=120, blank=True, default="", db_index=True)
    notes = models.CharField(max_length=500, blank=True, default="")
    # Internal issuance evidence. A store issue is only auditable if the ledger
    # itself says which department received the goods and which named person
    # took custody of them; the acting (issuing) staff is already ``actor`` and
    # the date is ``occurred_at``. Both are blank for receipts, POS consumption,
    # transfers and adjustments, which are not department hand-overs.
    department = models.CharField(max_length=24, choices=StockDepartment.choices, blank=True, default="", db_index=True)
    recipient = models.CharField(max_length=120, blank=True, default="")
    #: Structured dish / preparation-batch evidence for a manual ingredient
    #: issue. Nullable so every historical movement and every automated POS
    #: movement keeps its original meaning. Free text is never the only link.
    menu_item = models.ForeignKey(
        "pos.MenuItem", null=True, blank=True, on_delete=models.PROTECT,
        related_name="stock_movements",
    )
    preparation_batch = models.ForeignKey(
        "StockIssueBatch", null=True, blank=True, on_delete=models.PROTECT,
        related_name="movements",
    )
    issue_method = models.CharField(
        max_length=12, choices=IssueMethod.choices, blank=True, default="", db_index=True
    )
    metadata = models.JSONField(default=dict, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="stock_movements")

    class Meta:
        ordering = ["-occurred_at", "-pk"]
        indexes = [
            models.Index(fields=["item", "location", "occurred_at"]),
            models.Index(fields=["type", "occurred_at"]),
            # The stock-account / bin-card window reads are
            # ``location = <store> AND occurred_at >= start AND occurred_at < end``.
            # Every existing index leads with ``item`` or ``type``, so MySQL had
            # to walk the whole location (or table) and filter. This composite
            # serves the exact window scan, for every item at once.
            models.Index(
                fields=["location", "occurred_at"],
                name="inv_movement_loc_occurred_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Stock movements are append-only and cannot be updated.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Stock movements are append-only and cannot be deleted.")

    def __str__(self):
        return f"{self.reference} · {self.item.sku} {self.quantity_delta}"


class PurchaseOrder(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        SUBMITTED = "SUBMITTED", "Submitted"
        APPROVED = "APPROVED", "Approved"
        ORDERED = "ORDERED", "Ordered"
        PARTIALLY_RECEIVED = "PARTIALLY_RECEIVED", "Partially received"
        RECEIVED = "RECEIVED", "Received"
        PAID = "PAID", "Paid"
        CANCELLED = "CANCELLED", "Cancelled"

    class PaymentStatus(models.TextChoices):
        UNPAID = "UNPAID", "Unpaid"
        PARTIALLY_PAID = "PARTIALLY_PAID", "Partially paid"
        PAID = "PAID", "Paid"

    class ReceiptStatus(models.TextChoices):
        NOT_RECEIVED = "NOT_RECEIVED", "Not received"
        PARTIALLY_RECEIVED = "PARTIALLY_RECEIVED", "Partially received"
        RECEIVED = "RECEIVED", "Fully received"
        REJECTED = "REJECTED", "Rejected / cancelled"

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    idempotency_key = models.CharField(max_length=160, null=True, blank=True, unique=True)
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="purchase_orders")
    delivery_location = models.ForeignKey(StockLocation, on_delete=models.PROTECT, related_name="purchase_orders")
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.DRAFT, db_index=True)
    #: ``status`` is retained as the legacy workflow label. These two fields are
    #: the independent questions the hotel actually asks: has money been paid,
    #: and has physical stock arrived? A PO paid in advance is NOT fully received.
    payment_status = models.CharField(
        max_length=16, choices=PaymentStatus.choices,
        default=PaymentStatus.UNPAID, db_index=True,
    )
    receipt_status = models.CharField(
        max_length=20, choices=ReceiptStatus.choices,
        default=ReceiptStatus.NOT_RECEIVED, db_index=True,
    )
    currency = models.CharField(max_length=3, default="NGN")
    supplier_reference = models.CharField(max_length=120, blank=True, default="")
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="purchase_orders_requested")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="purchase_orders_approved")
    approved_at = models.DateTimeField(null=True, blank=True)
    ordered_at = models.DateTimeField(null=True, blank=True)
    expected_on = models.DateField(null=True, blank=True, db_index=True)
    notes = models.TextField(blank=True, default="")
    # Payment/approval evidence. The approver can attach the supplier invoice
    # or the payment receipt at the moment the order is approved (and replace
    # or add it later from the order), because approval is when the advance is
    # normally paid. It is optional: an order may be approved before its
    # invoice arrives, and the file field stays empty rather than storing a
    # fake reference.
    payment_reference = models.CharField(max_length=160, blank=True, default="")
    approval_receipt = models.FileField(
        upload_to="purchase_orders/receipts/%Y/%m/", null=True, blank=True,
        help_text="Supplier invoice or payment receipt attached at approval.",
    )
    approval_receipt_uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="purchase_order_receipts_uploaded",
    )
    approval_receipt_uploaded_at = models.DateTimeField(null=True, blank=True)
    # Supplier-payment settlement. ``approval_receipt`` above only proves
    # what was filed when the order was authorised (often an advance); the
    # ``payments`` relation is where every real money-out to the supplier
    # is recorded, with its own receipt/invoice evidence. ``paid_at`` is
    # stamped only when the recorded payments cover the order total.
    paid_at = models.DateTimeField(null=True, blank=True)
    paid_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="purchase_orders_paid",
    )

    @property
    def total_amount(self) -> Decimal:
        total = sum(
            (Decimal(line.quantity_ordered or 0) * Decimal(line.unit_cost or 0)
             for line in self.lines.all()),
            Decimal("0.00"),
        )
        # Lines carry four-decimal quantities; the order total is money.
        return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @property
    def total_paid(self) -> Decimal:
        return sum(
            (Decimal(payment.amount or 0) for payment in self.payments.all()),
            Decimal("0.00"),
        )

    @property
    def outstanding_amount(self) -> Decimal:
        return max(self.total_amount - self.total_paid, Decimal("0.00"))

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["status", "expected_on"]),
            models.Index(fields=["supplier", "status"]),
            # Every procurement list is ordered newest-first; without this the
            # database sorts the whole table just to return page one.
            models.Index(fields=["-created_at"]),
        ]

    def __str__(self):
        return f"{self.reference} · {self.supplier.name}"


class PurchaseOrderLine(models.Model):
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT, related_name="lines")
    item = models.ForeignKey(StockItem, on_delete=models.PROTECT, related_name="purchase_order_lines")
    item_sku = models.CharField(max_length=80)
    item_name = models.CharField(max_length=255)
    quantity_ordered = models.DecimalField(max_digits=14, decimal_places=4, validators=[POSITIVE])
    quantity_received = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO, validators=[MinValueValidator(ZERO)])
    quantity_damaged = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO, validators=[MinValueValidator(ZERO)])
    quantity_rejected = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO, validators=[MinValueValidator(ZERO)])
    unit_cost = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(ZERO)])
    notes = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        ordering = ["pk"]
        constraints = [models.UniqueConstraint(fields=["purchase_order", "item"], name="one_item_per_purchase_order")]

    def __str__(self):
        return f"{self.purchase_order.reference} · {self.item_sku}"


class GoodsReceipt(TimeStampedModel):
    reference = models.CharField(max_length=64, unique=True, db_index=True)
    source_key = models.CharField(max_length=180, unique=True)
    purchase_order = models.ForeignKey(PurchaseOrder, null=True, blank=True, on_delete=models.PROTECT, related_name="goods_receipts")
    location = models.ForeignKey(StockLocation, on_delete=models.PROTECT, related_name="goods_receipts")
    supplier = models.ForeignKey(Supplier, null=True, blank=True, on_delete=models.PROTECT, related_name="goods_receipts")
    received_on = models.DateField(default=hotel_today, db_index=True)
    supplier_delivery_reference = models.CharField(max_length=120, blank=True, default="")
    received_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="goods_receipts_received")
    notes = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-received_on", "-created_at"]
        indexes = [models.Index(fields=["purchase_order", "received_on"])]

    def __str__(self):
        return self.reference


class GoodsReceiptLine(models.Model):
    goods_receipt = models.ForeignKey(GoodsReceipt, on_delete=models.PROTECT, related_name="lines")
    purchase_order_line = models.ForeignKey(PurchaseOrderLine, null=True, blank=True, on_delete=models.PROTECT, related_name="receipt_lines")
    item = models.ForeignKey(StockItem, on_delete=models.PROTECT, related_name="goods_receipt_lines")
    quantity_received = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO, validators=[MinValueValidator(ZERO)])
    quantity_damaged = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO, validators=[MinValueValidator(ZERO)])
    quantity_rejected = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO, validators=[MinValueValidator(ZERO)])
    unit_cost = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(ZERO)])
    #: Null only for a line with zero ACCEPTED quantity (all damaged/rejected).
    #: Damaged/rejected goods are evidence against the supplier order but never
    #: enter stock and never create a stock movement.
    stock_movement = models.OneToOneField(
        StockMovement, null=True, blank=True, on_delete=models.PROTECT,
        related_name="goods_receipt_line",
    )

    class Meta:
        ordering = ["pk"]


class PurchaseOrderPayment(TimeStampedModel):
    """One real money-out to a supplier against a purchase order.

    A purchase order can be paid in instalments (an advance at approval,
    the balance on delivery), so payments are append-only rows rather
    than fields on the order: each carries its own amount, method,
    bank/cheque reference and receipt or invoice evidence. When the
    payments cover the order total the order itself moves to ``PAID``.
    """

    class PaymentMethod(models.TextChoices):
        BANK_TRANSFER = "BANK_TRANSFER", "Bank transfer"
        CARD = "CARD", "Card / terminal"
        CHEQUE = "CHEQUE", "Cheque"
        CASH = "CASH", "Cash"

    class AccountingPostingStatus(models.TextChoices):
        NOT_POSTED = "NOT_POSTED", "Not yet handed to Accounting"
        HANDED_TO_ACCOUNTING = "HANDED_TO_ACCOUNTING", "Awaiting Accountant review / approval"
        MIRRORED = "MIRRORED", "Mirrors an executed Accounting settlement"
        POSTED = "POSTED", "Posted in the finance ledger"
        REQUIRES_REVIEW = "REQUIRES_REVIEW", "Accounting review required"

    purchase_order = models.ForeignKey(
        PurchaseOrder, on_delete=models.PROTECT, related_name="payments"
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    method = models.CharField(max_length=16, choices=PaymentMethod.choices, default=PaymentMethod.BANK_TRANSFER)
    #: Bank transfer, card terminal or cheque reference. Required for
    #: everything except cash, which is its own receipt trail.
    reference = models.CharField(max_length=160, blank=True, default="")
    paid_on = models.DateField(default=hotel_today, db_index=True)
    #: The supplier's invoice or the payment receipt itself — the
    #: evidence the money actually left the hotel.
    evidence_file = models.FileField(
        upload_to="purchase_orders/payments/%Y/%m/", null=True, blank=True,
        help_text="Supplier invoice or payment receipt for this payment.",
    )
    #: The authoritative Accounting settlement this record mirrors, when it
    #: mirrors one: the ``SupplierPaymentRequest`` reference whose execution
    #: actually moved this money. Validated at write time (executed request,
    #: same order's payable, same amount, linked at most once) so a
    #: procurement payment record can never contradict the finance ledger.
    #: Blank means the payment was settled outside the Accounting payables
    #: workflow and is not claimed to match any ledger settlement.
    accounting_settlement_reference = models.CharField(
        max_length=64, blank=True, default="", db_index=True,
    )
    #: One controlled Finance handover per procurement payment. These are
    #: traceability references, not a second financial posting. A mirrored
    #: settlement points at the already-executed SupplierPaymentRequest; a
    #: handover points at one DRAFT Expense that must still be approved/posted.
    finance_expense_reference = models.CharField(max_length=64, blank=True, default="", db_index=True)
    finance_transaction_reference = models.CharField(max_length=64, blank=True, default="", db_index=True)
    accounting_posting_status = models.CharField(
        max_length=24, choices=AccountingPostingStatus.choices,
        default=AccountingPostingStatus.NOT_POSTED, db_index=True,
    )
    evidence_uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="purchase_order_payments_uploaded",
    )
    evidence_uploaded_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["paid_on", "pk"]
        indexes = [models.Index(fields=["purchase_order", "paid_on"])]
        verbose_name_plural = "Purchase order payments"

    def __str__(self):
        return f"{self.purchase_order.reference} payment · {self.amount} {self.purchase_order.currency}"

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Supplier payments are append-only and cannot be updated.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Supplier payments are append-only and cannot be deleted.")


class StockRecipe(TimeStampedModel):
    """Versioned BOM mapping from a POS menu item to inventory components.

    A new recipe is created instead of editing a prior version so a delivered
    order can retain the recipe snapshot that was in force at hand-off.
    """
    class TrackingMode(models.TextChoices):
        COMPONENTS = "COMPONENTS", "Consume component stock"
        NO_STOCK = "NO_STOCK", "Explicitly non-stock tracked"

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    idempotency_key = models.CharField(max_length=180, null=True, blank=True, unique=True)
    menu_item = models.ForeignKey("pos.MenuItem", on_delete=models.PROTECT, related_name="stock_recipes")
    location = models.ForeignKey(StockLocation, on_delete=models.PROTECT, related_name="stock_recipes")
    version = models.PositiveIntegerField()
    tracking_mode = models.CharField(max_length=16, choices=TrackingMode.choices, default=TrackingMode.COMPONENTS)
    is_active = models.BooleanField(default=True, db_index=True)
    notes = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="stock_recipes_created")
    retired_at = models.DateTimeField(null=True, blank=True)
    retired_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="stock_recipes_retired")

    class Meta:
        ordering = ["menu_item_id", "-version"]
        constraints = [models.UniqueConstraint(fields=["menu_item", "version"], name="one_recipe_version_per_menu_item")]
        indexes = [models.Index(fields=["menu_item", "is_active", "-version"])]

    def __str__(self):
        return f"{self.menu_item} · recipe v{self.version}"


class StockRecipeLine(models.Model):
    recipe = models.ForeignKey(StockRecipe, on_delete=models.PROTECT, related_name="lines")
    item = models.ForeignKey(StockItem, on_delete=models.PROTECT, related_name="recipe_lines")
    #: The authoritative deduction quantity, always in the component item's own
    #: base unit, so a plate of rice deducts the configured grams of rice and
    #: never a whole bag.
    quantity_per_menu_unit = models.DecimalField(max_digits=14, decimal_places=4, validators=[POSITIVE])
    # What the person actually typed ("250" + "g") before conversion. Evidence
    # only — it never deducts anything — so an auditor can reconcile a BOM line
    # against the unit the kitchen wrote down without re-deriving the maths.
    entered_quantity = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    entered_unit = models.CharField(max_length=30, blank=True, default="")

    class Meta:
        ordering = ["pk"]
        constraints = [models.UniqueConstraint(fields=["recipe", "item"], name="one_stock_item_per_recipe")]


class StockConsumptionRequest(TimeStampedModel):
    """Durable hand-off from delivered POS to inventory-owned recipe depletion.

    POS never edits a stock balance directly. Inventory can later resolve the
    snapshotted lines against recipes and create its own immutable movements.
    """
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending recipe consumption"
        PROCESSED = "PROCESSED", "Stock consumption posted"
        SKIPPED = "SKIPPED", "No controlled recipe"
        FAILED = "FAILED", "Needs inventory review"

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    source_key = models.CharField(max_length=180, unique=True)
    pos_order = models.OneToOneField("pos.PosOrder", on_delete=models.PROTECT, related_name="stock_consumption_request")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    payload = models.JSONField(default=dict)
    requested_at = models.DateTimeField(default=timezone.now, db_index=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    processed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="stock_consumption_requests_processed",
    )
    resolution_note = models.TextField(blank=True, default="")
    resolution_payload = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-requested_at", "-pk"]
        indexes = [models.Index(fields=["status", "requested_at"])]

    def __str__(self):
        return f"{self.reference} · {self.pos_order.reference} · {self.status}"


class StockConsumptionRequestEvent(models.Model):
    """Append-only audit evidence for inventory's handling of a POS hand-off."""
    class Type(models.TextChoices):
        CREATED = "CREATED", "Created"
        PROCESSED = "PROCESSED", "Consumption posted"
        SKIPPED = "SKIPPED", "Explicitly non-stock"
        FAILED = "FAILED", "Recipe processing failed"

    request = models.ForeignKey(StockConsumptionRequest, on_delete=models.PROTECT, related_name="events")
    type = models.CharField(max_length=16, choices=Type.choices, db_index=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="stock_consumption_events")
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["created_at", "pk"]
        indexes = [models.Index(fields=["request", "created_at"])]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Stock-consumption events are append-only and cannot be updated.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Stock-consumption events are append-only and cannot be deleted.")


class StockCount(TimeStampedModel):
    """A counted inventory snapshot; variance never mutates stock without approval."""
    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        PENDING_APPROVAL = "PENDING_APPROVAL", "Pending variance approval"
        POSTED = "POSTED", "Posted"
        CANCELLED = "CANCELLED", "Cancelled"

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    location = models.ForeignKey(StockLocation, on_delete=models.PROTECT, related_name="stock_counts")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT, db_index=True)
    initiated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="stock_counts_initiated")
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="stock_counts_submitted")
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="stock_counts_approved")
    approved_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["location", "status"])]

    def __str__(self):
        return self.reference


class StockCountLine(models.Model):
    stock_count = models.ForeignKey(StockCount, on_delete=models.PROTECT, related_name="lines")
    item = models.ForeignKey(StockItem, on_delete=models.PROTECT, related_name="stock_count_lines")
    expected_quantity = models.DecimalField(max_digits=14, decimal_places=4)
    counted_quantity = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    variance = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    adjustment_movement = models.OneToOneField(StockMovement, null=True, blank=True, on_delete=models.PROTECT, related_name="stock_count_line")

    class Meta:
        ordering = ["pk"]
        constraints = [models.UniqueConstraint(fields=["stock_count", "item"], name="one_item_per_stock_count")]


class StockCountEvent(models.Model):
    class Type(models.TextChoices):
        CREATED = "CREATED", "Created"
        SUBMITTED = "SUBMITTED", "Submitted"
        APPROVED = "APPROVED", "Approved"
        POSTED = "POSTED", "Posted"
        CANCELLED = "CANCELLED", "Cancelled"

    stock_count = models.ForeignKey(StockCount, on_delete=models.PROTECT, related_name="events")
    type = models.CharField(max_length=20, choices=Type.choices, db_index=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="stock_count_events")
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["created_at", "pk"]
        indexes = [models.Index(fields=["stock_count", "created_at"])]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Stock-count events are append-only and cannot be updated.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Stock-count events are append-only and cannot be deleted.")


class StockBalanceAdjustment(models.Model):
    """Append-only evidence of one authorised correction of stock at hand.

    The immutable :class:`StockMovement` (type ``ADJUSTMENT``) remains the
    ledger entry that changes the projection. This row is the human-readable
    audit record beside it: WHO corrected the balance, the previous and the
    new quantity in the item's own base unit, WHEN, and WHY. It is written in
    the same transaction as the movement, so a correction can never exist in
    the ledger without its reason — or the other way round.
    """

    balance = models.ForeignKey(StockBalance, on_delete=models.PROTECT, related_name="adjustments")
    item = models.ForeignKey(StockItem, on_delete=models.PROTECT, related_name="balance_adjustments")
    location = models.ForeignKey(StockLocation, on_delete=models.PROTECT, related_name="balance_adjustments")
    #: Quantity on hand in the item's base unit BEFORE and AFTER the correction,
    #: copied from the locked projection at the moment of the change so a later
    #: recalculation can never rewrite what was recorded.
    previous_quantity = models.DecimalField(max_digits=14, decimal_places=4)
    new_quantity = models.DecimalField(max_digits=14, decimal_places=4)
    quantity_delta = models.DecimalField(max_digits=14, decimal_places=4)
    #: The item's base unit at the time of the correction (never reinterpreted
    #: later if the item is reclassified).
    base_unit = models.CharField(max_length=30, default="", blank=True)
    reason = models.CharField(max_length=500)
    notes = models.TextField(blank=True, default="")
    movement = models.OneToOneField(StockMovement, on_delete=models.PROTECT, related_name="balance_adjustment")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="stock_balance_adjustments")
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["item", "location", "created_at"]),
            models.Index(fields=["actor", "created_at"]),
        ]

    def __str__(self):
        return f"{self.item.sku} @ {self.location.code}: {self.previous_quantity} → {self.new_quantity}"

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Stock balance adjustments are append-only and cannot be updated.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Stock balance adjustments are append-only and cannot be deleted.")

class StockIssueBatch(TimeStampedModel):
    """One Store Keeper preparation batch: one dish, many ingredients, one issue.

    A batch groups every ingredient used to prepare one existing POS dish on a
    preparation date. Each line becomes its own immutable StockMovement from the
    selected location, carrying the dish, batch, employee, department, unit and
    conversion evidence. This is deliberately independent of StockRecipe: the
    current operation is a manual physical issue, not an automatic recipe BOM.
    """

    class ConsumptionMethod(models.TextChoices):
        MANUAL = "MANUAL", "Manual Store Keeper ingredient issue"

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    source_key = models.CharField(max_length=180, unique=True)
    menu_item = models.ForeignKey(
        "pos.MenuItem", on_delete=models.PROTECT, related_name="manual_issue_batches"
    )
    preparation_on = models.DateField(default=hotel_today, db_index=True)
    batch_reference = models.CharField(max_length=64, blank=True, default="", db_index=True)
    location = models.ForeignKey(
        StockLocation, on_delete=models.PROTECT, related_name="manual_issue_batches"
    )
    department = models.CharField(max_length=24, choices=StockDepartment.choices, db_index=True)
    recipient = models.CharField(max_length=120)
    consumption_method = models.CharField(
        max_length=12, choices=ConsumptionMethod.choices,
        default=ConsumptionMethod.MANUAL, db_index=True,
    )
    notes = models.TextField(blank=True, default="")
    payload_fingerprint = models.CharField(max_length=64)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="manual_issue_batches_created",
    )

    class Meta:
        ordering = ["-preparation_on", "-created_at", "-pk"]
        indexes = [
            models.Index(fields=["menu_item", "-preparation_on"]),
            models.Index(fields=["batch_reference", "-preparation_on"]),
        ]

    def __str__(self):
        return f"{self.reference} · {self.menu_item} · {self.batch_reference or self.preparation_on}"

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Manual ingredient-issue batches are append-only; record a new batch instead.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Manual ingredient-issue batches are append-only and cannot be deleted.")


# ===========================================================================
# Bar Store daily stock account (bin card)
#
# The Bar Store runs a traditional stock bin card: one manually opened and
# manually closed stock session per stock day, with opening stocks, stock
# received from the Main Store, quantity sold through the bar POS,
# complimentary items, damages, and the closing stock that becomes the next
# session's opening balance.
#
# Nothing here duplicates the authoritative ledger: every quantity-affecting
# event posts an immutable ``StockMovement`` through
# ``inventory_service.record_stock_movement`` and the rows below are the
# human-readable evidence and frozen snapshots beside it. The bin-card
# figures are DERIVED from the ledger inside each session's time window, so
# there is still exactly one source of truth for stock.
# ===========================================================================


def _bar_reference(prefix):
    return f"{prefix}-{timezone.now():%Y%m%d}-{secrets.token_hex(4).upper()}"


class BarStoreSession(TimeStampedModel):
    """One daily Bar Store stock account — opened and closed BY HAND.

    A session is the bin-card page for one stock day. It never closes itself:
    not at midnight, not at shift end, not when another staff member signs in.
    The responsible staff member clicks Close Stock, and only then is the
    account finalised and its closing balance frozen for the next hand-over.

    ``window_start`` is the exact moment the session's accounting begins: the
    previous session's ``closed_at`` (so stock movements that happen between
    one close and the next open — a late POS sync, a night transfer — are
    still accounted on this page instead of silently disappearing between
    pages), or ``opened_at`` for the hotel's very first session.
    """

    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        CLOSED = "CLOSED", "Closed"

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    location = models.ForeignKey(
        StockLocation, on_delete=models.PROTECT, related_name="bar_store_sessions"
    )
    #: The stock day this account covers (hotel-local date, shown on the page).
    session_date = models.DateField(db_index=True)
    status = models.CharField(
        max_length=8, choices=Status.choices, default=Status.OPEN, db_index=True
    )
    #: Accounting window start = previous session's close (or this open).
    window_start = models.DateTimeField()
    opened_at = models.DateTimeField()
    opened_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="bar_store_sessions_opened",
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="bar_store_sessions_closed",
    )
    notes = models.CharField(max_length=500, blank=True, default="")
    closing_notes = models.CharField(max_length=500, blank=True, default="")
    #: Frozen totals + reconciliation evidence captured at close time.
    closing_evidence = models.JSONField(default=dict, blank=True)
    #: Concurrency sentinel: equals ``location_id`` while the session is OPEN
    #: and NULL once closed. The unique constraint below is the database-level
    #: guarantee that two staff members can never hold the Bar Store open
    #: twice at once (a partial unique index is not portable to MySQL, and
    #: NULLs are distinct in every supported backend, so any number of CLOSED
    #: sessions coexist while only one row can carry the sentinel).
    open_guard = models.IntegerField(null=True, blank=True)

    class Meta:
        ordering = ["-session_date", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["location", "session_date"],
                name="one_bar_store_session_per_location_per_day",
            ),
            models.UniqueConstraint(
                fields=["location", "open_guard"],
                name="one_open_bar_store_session_per_location",
            ),
        ]
        indexes = [
            models.Index(fields=["location", "status", "session_date"]),
            models.Index(fields=["opened_by", "session_date"]),
        ]

    def __str__(self):
        return f"{self.reference} · {self.session_date} · {self.status}"

    @property
    def is_open(self) -> bool:
        return self.status == self.Status.OPEN


class BarStoreOpeningLine(models.Model):
    """Frozen opening quantity of one item on one session's bin-card page.

    Copied at open time from the previous session's closing balance (or, for
    the hotel's first session, from the verified starting stock at hand) so a
    later change of price, name or stock can never rewrite what the page
    originally showed.
    """

    session = models.ForeignKey(
        BarStoreSession, on_delete=models.PROTECT, related_name="opening_lines"
    )
    item = models.ForeignKey(
        StockItem, on_delete=models.PROTECT, related_name="bar_store_opening_lines"
    )
    #: Snapshots at freeze time — history never changes with the catalogue.
    item_name = models.CharField(max_length=255)
    item_sku = models.CharField(max_length=80, blank=True, default="")
    base_unit = models.CharField(max_length=30, blank=True, default="")
    opening_quantity = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO)
    #: PREVIOUS_CLOSING (hand-over) or OPENING_STOCK (first verified balance).
    source = models.CharField(max_length=20, default="PREVIOUS_CLOSING")
    #: The session the opening balance was inherited from, for display.
    source_reference = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["item__name", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["session", "item"], name="one_bar_opening_line_per_session_item"),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Bar Store opening lines are frozen and cannot be updated.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Bar Store opening lines are frozen and cannot be deleted.")


class BarStoreClosingLine(models.Model):
    """Frozen bin-card figures of one item, captured when the session closes.

    Once the stock account is closed these numbers are permanent: the History
    column reads them, the next session's opening balance comes from them, and
    neither a price change nor a catalogue edit can alter them.
    """

    session = models.ForeignKey(
        BarStoreSession, on_delete=models.PROTECT, related_name="closing_lines"
    )
    item = models.ForeignKey(
        StockItem, on_delete=models.PROTECT, related_name="bar_store_closing_lines"
    )
    item_name = models.CharField(max_length=255)
    item_sku = models.CharField(max_length=80, blank=True, default="")
    base_unit = models.CharField(max_length=30, blank=True, default="")
    #: Applicable selling price per base unit at close time (snapshot).
    unit_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    opening_quantity = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO)
    new_stock = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO)
    quantity_sold = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO)
    #: Actual sales revenue from the individual POS transaction lines.
    sales_amount = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    complementary = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO)
    damage = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO)
    #: Net of every other legitimate ledger movement in the session window
    #: (POS unopened-item returns, approved adjustments, reconciliations,
    #: write-offs not recorded as damage). Disclosed, never hidden.
    adjustments_net = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO)
    closing_quantity = models.DecimalField(max_digits=14, decimal_places=4, default=ZERO)
    #: Physical count entered at close (null when the expected balance was
    #: accepted without a separate physical count).
    physical_count = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    discrepancy = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["item__name", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["session", "item"], name="one_bar_closing_line_per_session_item"),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Bar Store closing lines are frozen and cannot be updated.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Bar Store closing lines are frozen and cannot be deleted.")


class BarStoreComplementary(models.Model):
    """Append-only evidence of stock given out without customer payment.

    Complimentary drinks are charged to the CEO, management or another
    authorised complimentary account — they are NOT sales and must never
    inflate sales revenue. Stock leaves the Bar Store exactly once, through
    the linked ``StockMovement`` (type ``ISSUE``) posted in the same
    transaction as this row.
    """

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    session = models.ForeignKey(
        BarStoreSession, on_delete=models.PROTECT, related_name="complementary_records"
    )
    item = models.ForeignKey(
        StockItem, on_delete=models.PROTECT, related_name="bar_store_complementary_records"
    )
    item_name = models.CharField(max_length=255)
    item_sku = models.CharField(max_length=80, blank=True, default="")
    base_unit = models.CharField(max_length=30, blank=True, default="")
    quantity = models.DecimalField(max_digits=14, decimal_places=4, validators=[POSITIVE])
    occurred_at = models.DateTimeField(default=timezone.now, db_index=True)
    #: Who or what the stock was given to ("CEO", "Management", "Accountant", …).
    recipient = models.CharField(max_length=120)
    reason = models.CharField(max_length=500)
    #: The staff member who authorised the give-away.
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="bar_store_complementary_approvals",
    )
    approver_name = models.CharField(max_length=120, blank=True, default="")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="bar_store_complementary_records",
    )
    movement = models.OneToOneField(
        StockMovement, on_delete=models.PROTECT, related_name="bar_store_complementary"
    )
    notes = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        ordering = ["-occurred_at", "-pk"]
        indexes = [models.Index(fields=["session", "occurred_at"])]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Complementary records are append-only; record a correction instead.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Complementary records are append-only and cannot be deleted.")


class BarStoreDamage(models.Model):
    """Append-only evidence of broken, spoiled or lost stock.

    Approved damage deducts stock through the linked ``StockMovement`` (type
    ``WRITE_OFF``) in the same transaction. Damaged items are never sales and
    never inflate revenue.
    """

    class Category(models.TextChoices):
        BROKEN = "BROKEN", "Broken"
        SPOILED = "SPOILED", "Spoiled / expired"
        LOST = "LOST", "Lost"
        OTHER = "OTHER", "Other"

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    session = models.ForeignKey(
        BarStoreSession, on_delete=models.PROTECT, related_name="damage_records"
    )
    item = models.ForeignKey(
        StockItem, on_delete=models.PROTECT, related_name="bar_store_damage_records"
    )
    item_name = models.CharField(max_length=255)
    item_sku = models.CharField(max_length=80, blank=True, default="")
    base_unit = models.CharField(max_length=30, blank=True, default="")
    quantity = models.DecimalField(max_digits=14, decimal_places=4, validators=[POSITIVE])
    category = models.CharField(max_length=12, choices=Category.choices, default=Category.BROKEN)
    occurred_at = models.DateTimeField(default=timezone.now, db_index=True)
    reason = models.CharField(max_length=500)
    #: The staff member on duty / responsible when the damage happened.
    responsible_staff = models.CharField(max_length=120, blank=True, default="")
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="bar_store_damage_approvals",
    )
    approver_name = models.CharField(max_length=120, blank=True, default="")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="bar_store_damage_records",
    )
    movement = models.OneToOneField(
        StockMovement, on_delete=models.PROTECT, related_name="bar_store_damage"
    )
    notes = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        ordering = ["-occurred_at", "-pk"]
        indexes = [models.Index(fields=["session", "occurred_at"])]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Damage records are append-only; record a correction instead.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Damage records are append-only and cannot be deleted.")


class BarStoreReconciliation(models.Model):
    """Append-only evidence of a physical-stock reconciliation difference.

    When physical stock does not match the calculated closing stock, the
    difference is NEVER silently forced onto the balance: it is counted here
    with its reason, category and authorising staff member, and the linked
    ``StockMovement`` (an approved ``ADJUSTMENT``) moves the ledger to the
    truth. Both numbers stay on record forever.
    """

    class Category(models.TextChoices):
        SHRINKAGE = "SHRINKAGE", "Unexplained shrinkage"
        DAMAGE = "DAMAGE", "Found broken / spoiled"
        DATA_CORRECTION = "DATA_CORRECTION", "Correction of a recorded entry"
        OTHER = "OTHER", "Other approved reason"

    reference = models.CharField(max_length=64, unique=True, db_index=True)
    session = models.ForeignKey(
        BarStoreSession, on_delete=models.PROTECT, related_name="reconciliation_records"
    )
    item = models.ForeignKey(
        StockItem, on_delete=models.PROTECT, related_name="bar_store_reconciliation_records"
    )
    item_name = models.CharField(max_length=255)
    item_sku = models.CharField(max_length=80, blank=True, default="")
    base_unit = models.CharField(max_length=30, blank=True, default="")
    expected_quantity = models.DecimalField(max_digits=14, decimal_places=4)
    physical_quantity = models.DecimalField(max_digits=14, decimal_places=4)
    difference = models.DecimalField(max_digits=14, decimal_places=4)
    category = models.CharField(max_length=16, choices=Category.choices, default=Category.SHRINKAGE)
    reason = models.CharField(max_length=500)
    occurred_at = models.DateTimeField(default=timezone.now, db_index=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="bar_store_reconciliation_approvals",
    )
    approver_name = models.CharField(max_length=120, blank=True, default="")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="bar_store_reconciliation_records",
    )
    movement = models.OneToOneField(
        StockMovement, on_delete=models.PROTECT, related_name="bar_store_reconciliation"
    )

    class Meta:
        ordering = ["-occurred_at", "-pk"]
        indexes = [models.Index(fields=["session", "occurred_at"])]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Reconciliation records are append-only; record a new correction instead.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Reconciliation records are append-only and cannot be deleted.")


class StockCategory(TimeStampedModel):
    """Configurable display ordering for free-text StockItem categories.

    Keeping ``StockItem.category`` as a string preserves full backward
    compatibility with existing stock items, imports, filters, and API payloads
    while letting admins and storekeepers manage category display order in the
    database instead of hard-coding it.
    """

    class ServiceArea(models.TextChoices):
        BAR = "BAR", "Bar Store"
        GENERAL = "GENERAL", "General Inventory"
        KITCHEN = "KITCHEN", "Kitchen"
        MINIMART = "MINIMART", "Mini Mart"

    name = models.CharField(max_length=120)
    normalized_name = models.CharField(max_length=120, unique=True, db_index=True, editable=False)
    service_area = models.CharField(
        max_length=24, choices=ServiceArea.choices, default=ServiceArea.BAR, db_index=True,
    )
    sort_order = models.PositiveIntegerField(default=100, db_index=True)
    description = models.CharField(max_length=255, blank=True, default="")
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["sort_order", "name", "pk"]
        verbose_name_plural = "Stock categories"
        indexes = [models.Index(fields=["is_active", "sort_order"])]

    def __str__(self):
        return f"{self.sort_order}. {self.name}"

    def clean(self):
        clean_name = " ".join(str(self.name or "").strip().split())
        if not clean_name:
            raise ValidationError({"name": "Category name is required."})
        self.name = clean_name
        self.normalized_name = clean_name.lower()

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)

