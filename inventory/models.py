from decimal import Decimal

from django.contrib.auth.models import User
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.utils import timezone


class UserProfile(models.Model):
    ROLE_CASHIER = "cashier"
    ROLE_STOCK_CLERK = "stock_clerk"
    ROLE_ADMIN = "admin"
    ROLE_CHOICES = [
        (ROLE_CASHIER, "Cashier (POS Only)"),
        (ROLE_STOCK_CLERK, "Stock Clerk (Receive Stock & Products)"),
        (ROLE_ADMIN, "Admin/Manager (Full Access)"),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default=ROLE_CASHIER)

    def __str__(self):
        return f"{self.user.username} - {self.get_role_display()}"


def get_user_role(user):
    if not user or user.is_anonymous:
        return ""
    if user.is_superuser:
        return UserProfile.ROLE_ADMIN
    try:
        return user.profile.role
    except (UserProfile.DoesNotExist, AttributeError):
        return UserProfile.ROLE_ADMIN if user.is_staff else UserProfile.ROLE_CASHIER


User.role = property(get_user_role)


class Category(models.Model):
    name = models.CharField(max_length=120, unique=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "categories"

    def __str__(self):
        return self.name


class ProductQuerySet(models.QuerySet):
    def with_stock(self):
        return self.annotate(stock=Coalesce(Sum("movements__quantity"), 0))


class Product(models.Model):
    name = models.CharField(max_length=180)
    barcode = models.CharField(max_length=80, unique=True, db_index=True)
    category = models.ForeignKey(Category, on_delete=models.SET_NULL, blank=True, null=True)
    cost_price = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    selling_price = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(0)])
    reorder_level = models.PositiveIntegerField(default=5)
    units_per_pack = models.PositiveIntegerField(null=True, blank=True, validators=[MinValueValidator(2)], help_text="Optional. Number of individual sellable units in one full pack.")
    pack_selling_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)], help_text="Optional. Price for one full pack; defaults to unit price multiplied by units per pack.")
    is_active = models.BooleanField(default=True)
    image = models.ImageField(upload_to="products/", blank=True, null=True)
    variant = models.CharField(max_length=80, blank=True, help_text="e.g. 1L, 1.5L, Pack of 6")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ProductQuerySet.as_manager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.barcode})"

    @property
    def stock_on_hand(self):
        if "stock" in self.__dict__:
            return self.__dict__["stock"]
        total = self.movements.aggregate(total=Sum("quantity"))["total"]
        return total or 0

    @property
    def is_low_stock(self):
        return self.stock_on_hand <= self.reorder_level

    @property
    def effective_pack_selling_price(self):
        if not self.units_per_pack:
            return None
        if self.pack_selling_price is not None:
            return self.pack_selling_price
        return self.selling_price * self.units_per_pack

    @property
    def stock_pack_count(self):
        return self.stock_on_hand // self.units_per_pack if self.units_per_pack else None

    @property
    def stock_loose_units(self):
        return self.stock_on_hand % self.units_per_pack if self.units_per_pack else None

    def valuation_for_quantity(self, quantity):
        qty = int(quantity or 0)
        if qty <= 0:
            return Decimal(qty) * self.selling_price
        if self.units_per_pack and self.pack_selling_price is not None:
            packs, loose = divmod(qty, self.units_per_pack)
            return (Decimal(packs) * self.pack_selling_price) + (Decimal(loose) * self.selling_price)
        return Decimal(qty) * self.selling_price

    @property
    def stock_valuation(self):
        return self.valuation_for_quantity(self.stock_on_hand)


class StockMovement(models.Model):
    RECEIVE = "receive"
    SALE = "sale"
    ADJUSTMENT = "adjustment"
    RETURN = "return"
    MOVEMENT_TYPES = [
        (RECEIVE, "Received stock"),
        (SALE, "Sale"),
        (ADJUSTMENT, "Adjustment"),
        (RETURN, "Return"),
    ]

    product = models.ForeignKey(Product, related_name="movements", on_delete=models.PROTECT)
    actor = models.ForeignKey(User, related_name="stock_movements", on_delete=models.PROTECT, null=True, blank=True)
    movement_type = models.CharField(max_length=20, choices=MOVEMENT_TYPES)
    quantity = models.IntegerField()
    note = models.CharField(max_length=240, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.product} {self.quantity:+d}"


class Supplier(models.Model):
    name = models.CharField(max_length=180, unique=True)
    phone = models.CharField(max_length=60, blank=True)
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class StockReceipt(models.Model):
    STATUS_DRAFT = "draft"
    STATUS_SUBMITTED = "submitted"
    STATUS_APPLIED = "applied"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Draft"),
        (STATUS_SUBMITTED, "Awaiting approval"),
        (STATUS_APPLIED, "Applied"),
        (STATUS_CANCELLED, "Cancelled"),
    ]

    reference = models.CharField(max_length=180)
    supplier_record = models.ForeignKey(Supplier, on_delete=models.SET_NULL, null=True, blank=True, related_name="receipts")
    supplier = models.CharField(max_length=180, blank=True)
    invoice_reference = models.CharField(max_length=120, blank=True)
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="created_stock_receipts")
    created_at = models.DateTimeField(auto_now_add=True)
    submitted_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="submitted_stock_receipts", null=True, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    applied_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="applied_stock_receipts", null=True, blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.reference


class StockReceiptLine(models.Model):
    STATUS_PENDING = "pending"
    STATUS_APPROVED = "approved"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_APPROVED, "Approved"),
    ]

    receipt = models.ForeignKey(StockReceipt, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="receipt_lines")
    quantity_received = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    count_entry_mode = models.CharField(max_length=12, choices=[("units", "Total units"), ("packs", "Packs + loose units")], default="units")
    pack_count_entered = models.PositiveIntegerField(null=True, blank=True)
    loose_units_entered = models.PositiveIntegerField(null=True, blank=True)
    units_per_pack_snapshot = models.PositiveIntegerField(null=True, blank=True)
    approved_quantity = models.PositiveIntegerField(null=True, blank=True)
    note = models.CharField(max_length=240, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    entered_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="entered_stock_receipt_lines")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    approved_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="approved_stock_receipt_lines", null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["product__name"]
        constraints = [
            models.UniqueConstraint(fields=["receipt", "product"], name="uniq_product_per_stock_receipt")
        ]

    def __str__(self):
        return f"{self.receipt.reference}: {self.product} x {self.quantity_received}"


class Customer(models.Model):
    name = models.CharField(max_length=150)
    phone = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.phone})" if self.phone else self.name


class StoreSettings(models.Model):
    store_name = models.CharField(max_length=150, default="My Shop")
    default_tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"), help_text="Default tax percentage")
    enable_tax = models.BooleanField(default=False)
    receipt_header = models.TextField(blank=True, help_text="Text shown at top of receipts")
    receipt_footer = models.TextField(blank=True, help_text="Text shown at bottom of receipts")
    store_logo = models.ImageField(upload_to="store/", blank=True, null=True, help_text="Store logo shown on receipts")
    google_drive_folder_id = models.CharField(max_length=128, blank=True, null=True)
    google_service_account_json = models.TextField(blank=True, null=True, help_text="Paste Google Service Account credentials.json contents here")
    auto_backup_enabled = models.BooleanField(default=False)
    auto_backup_interval_hours = models.IntegerField(default=24)

    class Meta:
        verbose_name = "Store Settings"
        verbose_name_plural = "Store Settings"

    def __str__(self):
        return "Store Settings"

    @classmethod
    def get_solo(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class Sale(models.Model):
    created_at = models.DateTimeField(default=timezone.now)
    cashier = models.ForeignKey(User, related_name="sales", on_delete=models.PROTECT, null=True, blank=True)
    cashier_name = models.CharField(max_length=120, blank=True)
    customer = models.ForeignKey(Customer, on_delete=models.SET_NULL, blank=True, null=True, related_name="sales")
    total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    client_reference = models.CharField(max_length=120, unique=True, null=True, blank=True)

    STATUS_COMPLETED = "completed"
    STATUS_REVERTED = "reverted"
    STATUS_CHOICES = [(STATUS_COMPLETED, "Completed"), (STATUS_REVERTED, "Reverted")]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_COMPLETED)
    receipt_number = models.CharField(max_length=50, unique=True, blank=True, null=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Sale {self.receipt_number or self.pk} - {self.total}"

    def save(self, *args, **kwargs):
        creating = self.pk is None
        if creating and not self.cashier_name and self.cashier:
            self.cashier_name = self.cashier.get_full_name() or self.cashier.username
        super().save(*args, **kwargs)
        if not self.receipt_number:
            date_str = self.created_at.strftime("%Y%m%d")
            receipt = f"INV-{date_str}-{self.pk:06d}"
            type(self).objects.filter(pk=self.pk, receipt_number__isnull=True).update(receipt_number=receipt)
            self.receipt_number = receipt

    @property
    def change_due(self):
        return self.amount_paid - self.total


class SaleItem(models.Model):
    SALE_UNIT = "unit"
    SALE_PACK = "pack"
    SALE_UNIT_CHOICES = [(SALE_UNIT, "Unit"), (SALE_PACK, "Pack")]

    sale = models.ForeignKey(Sale, related_name="items", on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    # quantity always stores base inventory units deducted from stock.
    quantity = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    sale_unit = models.CharField(max_length=8, choices=SALE_UNIT_CHOICES, default=SALE_UNIT)
    sale_quantity = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)])
    units_per_pack_snapshot = models.PositiveIntegerField(null=True, blank=True)
    # unit_price is price per sale unit: one loose unit or one full pack.
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)
    line_total = models.DecimalField(max_digits=12, decimal_places=2)

    def __str__(self):
        return f"{self.product} x {self.quantity}"


class AuditLog(models.Model):
    ACTION_CREATE = "create"
    ACTION_UPDATE = "update"
    ACTION_DELETE = "delete"
    ACTION_LOGIN = "login"
    ACTION_LOGOUT = "logout"
    ACTION_VIEW = "view"
    ACTION_EXPORT = "export"
    ACTION_SYNC = "sync"
    ACTION_REVERT = "revert"
    ACTION_CHOICES = [
        (ACTION_CREATE, "Created"), (ACTION_UPDATE, "Updated"),
        (ACTION_DELETE, "Deleted"), (ACTION_LOGIN, "Logged in"),
        (ACTION_LOGOUT, "Logged out"), (ACTION_VIEW, "Viewed"),
        (ACTION_EXPORT, "Exported"), (ACTION_SYNC, "Synced"),
        (ACTION_REVERT, "Reverted"),
    ]

    actor = models.ForeignKey(User, related_name="audit_logs", on_delete=models.SET_NULL, null=True, blank=True)
    actor_name = models.CharField(max_length=150, blank=True)
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    object_type = models.CharField(max_length=100, blank=True, db_index=True)
    object_id = models.CharField(max_length=100, blank=True, db_index=True)
    object_label = models.CharField(max_length=240, blank=True)
    summary = models.CharField(max_length=240)
    before = models.JSONField(default=dict, blank=True)
    after = models.JSONField(default=dict, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    request_method = models.CharField(max_length=10, blank=True)
    request_path = models.CharField(max_length=255, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["object_type", "object_id", "-created_at"])]

    def __str__(self):
        return f"{self.actor_name or 'System'} {self.action}: {self.summary}"


class BackupLog(models.Model):
    timestamp = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=10, choices=[('success', 'Success'), ('failed', 'Failed')])
    file_name = models.CharField(max_length=255)
    file_size_bytes = models.BigIntegerField(null=True, blank=True)
    error_message = models.TextField(blank=True, null=True)

    class Meta:
        ordering = ["-timestamp"]

    def __str__(self):
        return f"Backup {self.file_name} - {self.status} at {self.timestamp}"


class PriceEntryClaim(models.Model):
    """Temporary hold so two phones pricing at once are handed different products.

    Held per browser session (not per account), so the same account on two
    phones still gets separate batches. Expired holds are ignored.
    """
    product = models.OneToOneField(Product, on_delete=models.CASCADE, related_name="price_claim")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="price_claims")
    session_key = models.CharField(max_length=64, db_index=True)
    expires_at = models.DateTimeField(db_index=True)
