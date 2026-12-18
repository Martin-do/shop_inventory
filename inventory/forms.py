from decimal import Decimal

from django import forms
from django.contrib.auth.models import User

from .models import Category, Product, Customer, StoreSettings, UserProfile, StockMovement


class ProductForm(forms.ModelForm):
    opening_stock = forms.IntegerField(min_value=0, initial=0, required=False)
    total_stock = forms.IntegerField(min_value=0, required=False, label="Total Available Stock")
    adjustment_note = forms.CharField(
        max_length=240,
        required=False,
        help_text="Optional reason if adjusting total stock.",
        widget=forms.TextInput(attrs={"placeholder": "e.g. Audit correction, spoiled goods"}),
    )
    new_category = forms.CharField(
        max_length=120,
        required=False,
        help_text="Type a name here to create a new category (used if set).",
        widget=forms.TextInput(attrs={"placeholder": "Or type a new category", "autocomplete": "off"}),
    )

    class Meta:
        model = Product
        fields = ["name", "variant", "barcode", "category", "cost_price", "selling_price", "units_per_pack", "pack_selling_price", "reorder_level", "image", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"autofocus": True}),
            "barcode": forms.TextInput(attrs={"autocomplete": "off"}),
            "variant": forms.TextInput(attrs={"placeholder": "e.g. 1L, 1.5L, Pack of 6"}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.fields["category"].required = False
        self.fields["category"].empty_label = "— Select a category —"
        self.fields["cost_price"].required = False
        self.fields["cost_price"].label = "Cost Price (₦)"
        self.fields["selling_price"].label = "Selling Price (₦)"
        self.fields["units_per_pack"].required = False
        self.fields["units_per_pack"].label = "Units per pack (optional)"
        self.fields["units_per_pack"].widget.attrs.update({"min": 2, "max": 1000, "placeholder": "e.g. 10, 12, 24"})
        self.fields["pack_selling_price"].required = False
        self.fields["pack_selling_price"].label = "Pack Selling Price (₦, optional)"
        self.fields["pack_selling_price"].widget.attrs.update({"min": 0, "step": "0.01", "placeholder": "Leave blank to use unit price × pack size"})
        if self.instance.pk:
            # Editing an existing product: opening stock only applies on create.
            self.fields.pop("opening_stock")
            self.fields["total_stock"].initial = self.instance.stock_on_hand
            self.order_fields(["name", "variant", "barcode", "category", "new_category", "cost_price", "selling_price", "units_per_pack", "pack_selling_price", "total_stock", "adjustment_note", "reorder_level", "image", "is_active"])
        else:
            # Creating: new products are active by default; no toggle needed yet.
            self.fields.pop("is_active")
            self.fields.pop("total_stock")
            self.fields.pop("adjustment_note")
            self.order_fields(["name", "variant", "barcode", "category", "new_category", "cost_price", "selling_price", "units_per_pack", "pack_selling_price", "reorder_level", "image", "opening_stock"])
        self._apply_field_permissions()

    def _apply_field_permissions(self):
        """Hide or lock price and stock fields the signed-in account may not use.

        A locked field is submitted back as its current value, so a hand-crafted
        POST cannot change it. With no user (internal use) nothing is restricted.
        """
        if self.user is None:
            return
        from .access_control import has_access

        editing = bool(self.instance.pk)

        # Selling price is needed to create a product, but changing it later is a pricing decision.
        if editing and not has_access(self.user, "change_selling_price"):
            self.fields["selling_price"].disabled = True
            self.fields["pack_selling_price"].disabled = True

        can_change_cost = has_access(self.user, "change_cost_price")
        can_see_cost = can_change_cost or has_access(self.user, "view_cost_price")
        if not can_see_cost or (not editing and not can_change_cost):
            self.fields.pop("cost_price", None)
        elif not can_change_cost:
            self.fields["cost_price"].disabled = True

        if not has_access(self.user, "adjust_stock"):
            self.fields.pop("total_stock", None)
            self.fields.pop("adjustment_note", None)
            if not editing and not has_access(self.user, "receive_stock"):
                self.fields.pop("opening_stock", None)

    def clean_new_category(self):
        return self.cleaned_data.get("new_category", "").strip()

    def save(self, commit=True):
        new_category = self.cleaned_data.get("new_category")
        if new_category:
            category, _ = Category.objects.get_or_create(name=new_category)
            self.instance.category = category
        
        is_edit = bool(self.instance.pk)
        old_stock = self.instance.stock_on_hand if is_edit else 0
        
        product = super().save(commit=commit)
        
        if is_edit and commit and "total_stock" in self.cleaned_data:
            new_stock = self.cleaned_data.get("total_stock")
            if new_stock is not None and new_stock != old_stock:
                delta = new_stock - old_stock
                adj_note = self.cleaned_data.get("adjustment_note", "").strip()
                note = f"Manual adjustment: {old_stock} → {new_stock}"
                if adj_note:
                    note += f" ({adj_note})"
                StockMovement.objects.create(
                    product=product,
                    movement_type=StockMovement.ADJUSTMENT,
                    quantity=delta,
                    note=note,
                )
        return product

    def clean_units_per_pack(self):
        value = self.cleaned_data.get("units_per_pack")
        if value is not None and value < 2:
            raise forms.ValidationError("Units per pack must be at least 2.")
        if value is not None and value > 1000:
            raise forms.ValidationError("Units per pack cannot exceed 1,000 (that looks like a barcode scan).")
        return value

    def clean(self):
        cleaned_data = super().clean()
        units_per_pack = cleaned_data.get("units_per_pack")
        pack_price = cleaned_data.get("pack_selling_price")
        if pack_price is not None and not units_per_pack:
            self.add_error("pack_selling_price", "Set Units per pack before setting a pack selling price.")
        return cleaned_data

    def clean_barcode(self):
        return self.cleaned_data["barcode"].strip()

    def clean_name(self):
        return self.cleaned_data["name"].strip()

    def clean_cost_price(self):
        return self.cleaned_data.get("cost_price") or Decimal("0.00")


class ReceiveStockForm(forms.Form):
    barcode = forms.CharField(
        max_length=80,
        widget=forms.TextInput(attrs={"autofocus": True, "autocomplete": "off", "inputmode": "numeric"}),
    )
    quantity = forms.IntegerField(min_value=1, widget=forms.NumberInput(attrs={"min": 1}))
    note = forms.CharField(
        max_length=240,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Supplier, invoice, or reason"}),
    )
    # Fields for creating a new product on-the-fly if barcode doesn't exist
    is_new_product = forms.BooleanField(required=False, widget=forms.HiddenInput())
    name = forms.CharField(max_length=180, required=False)
    variant = forms.CharField(max_length=80, required=False, widget=forms.TextInput(attrs={"placeholder": "e.g. 1L, 500ml"}))
    category = forms.ModelChoiceField(queryset=Category.objects.all(), required=False, empty_label="— Select a category —")
    new_category = forms.CharField(max_length=120, required=False, widget=forms.TextInput(attrs={"placeholder": "Or new category"}))
    cost_price = forms.DecimalField(min_value=Decimal("0.00"), decimal_places=2, max_digits=12, required=False, initial=Decimal("0.00"))
    selling_price = forms.DecimalField(min_value=Decimal("0.00"), decimal_places=2, max_digits=12, required=False)
    reorder_level = forms.IntegerField(min_value=0, initial=5, required=False)

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None:
            from .access_control import has_access
            if not has_access(user, "change_cost_price"):
                self.fields.pop("cost_price", None)

    def clean_barcode(self):
        return self.cleaned_data["barcode"].strip()

    def clean(self):
        cleaned_data = super().clean()
        barcode = cleaned_data.get("barcode")
        if not barcode:
            return cleaned_data

        product_exists = Product.objects.filter(barcode=barcode, is_active=True).exists()
        if not product_exists:
            cleaned_data["is_new_product"] = True
            name = cleaned_data.get("name", "").strip()
            selling_price = cleaned_data.get("selling_price")

            if not name or selling_price is None:
                raise forms.ValidationError(
                    f"Barcode '{barcode}' is not in database. Fill in the product details below to create and receive it."
                )
        return cleaned_data

    def clean_note(self):
        return self.cleaned_data.get("note", "").strip()


class AddToCartForm(forms.Form):
    barcode = forms.CharField(max_length=80)
    sale_unit = forms.ChoiceField(choices=[("unit", "Unit"), ("pack", "Pack")], required=False, initial="unit")
    quantity = forms.IntegerField(min_value=1, initial=1)

    def clean_barcode(self):
        barcode = self.cleaned_data["barcode"].strip()
        if not Product.objects.filter(barcode=barcode, is_active=True).exists():
            raise forms.ValidationError("No active product was found for this barcode.")
        return barcode

    def clean(self):
        cleaned_data = super().clean()
        barcode = cleaned_data.get("barcode")
        sale_unit = cleaned_data.get("sale_unit") or "unit"
        if barcode and sale_unit == "pack":
            product = Product.objects.filter(barcode=barcode, is_active=True).first()
            if product and not product.units_per_pack:
                self.add_error("sale_unit", "This product is not configured for pack sales.")
        return cleaned_data


class CheckoutForm(forms.Form):
    cashier_name = forms.CharField(max_length=120, required=False)
    customer = forms.ModelChoiceField(queryset=Customer.objects.all(), required=False)
    discount_amount = forms.DecimalField(min_value=Decimal("0.00"), decimal_places=2, max_digits=12, required=False, initial=Decimal("0.00"))
    tax_rate = forms.DecimalField(min_value=Decimal("0.00"), decimal_places=2, max_digits=5, required=False, initial=Decimal("0.00"))
    amount_paid = forms.DecimalField(min_value=Decimal("0.00"), decimal_places=2, max_digits=12)

    def clean_cashier_name(self):
        return self.cleaned_data.get("cashier_name", "").strip()


class StoreSettingsForm(forms.ModelForm):
    class Meta:
        model = StoreSettings
        fields = [
            "store_name",
            "store_logo",
            "default_tax_rate",
            "enable_tax",
            "receipt_header",
            "receipt_footer",
            "google_drive_folder_id",
            "google_service_account_json",
            "auto_backup_enabled",
            "auto_backup_interval_hours"
        ]
        widgets = {
            "receipt_header": forms.Textarea(attrs={"rows": 3}),
            "receipt_footer": forms.Textarea(attrs={"rows": 3}),
            "google_service_account_json": forms.Textarea(attrs={"rows": 6, "placeholder": '{"type": "service_account", ...}'}),
        }

    def clean_google_service_account_json(self):
        val = self.cleaned_data.get("google_service_account_json", "")
        if val:
            val = val.strip()
            if not val:
                return ""
            try:
                import json
                json.loads(val)
            except ValueError:
                raise forms.ValidationError("Must be a valid Service Account Credentials JSON.")
        return val


class CustomerForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = ["name", "phone", "email", "notes"]
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 3}),
        }

    def clean_name(self):
        return self.cleaned_data["name"].strip()

    def clean_phone(self):
        return self.cleaned_data.get("phone", "").strip()

    def clean_email(self):
        return self.cleaned_data.get("email", "").strip()


class CategoryForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ["name"]

    def clean_name(self):
        return self.cleaned_data["name"].strip()


class StaffForm(forms.ModelForm):
    password = forms.CharField(widget=forms.PasswordInput(), required=False, help_text="Leave blank to keep current password.")
    role = forms.ChoiceField(
        choices=UserProfile.ROLE_CHOICES,
        initial=UserProfile.ROLE_CASHIER,
        help_text="Role determines access permissions in the app.",
    )

    class Meta:
        model = User
        fields = ["username", "first_name", "last_name", "is_active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            try:
                self.fields["role"].initial = self.instance.profile.role
            except Exception:
                self.fields["role"].initial = UserProfile.ROLE_ADMIN if self.instance.is_staff else UserProfile.ROLE_CASHIER
        else:
            self.fields["password"].required = True
            self.fields["password"].help_text = "Required for new staff."

    def save(self, commit=True):
        user = super().save(commit=False)
        password = self.cleaned_data.get("password")
        role = self.cleaned_data.get("role", UserProfile.ROLE_CASHIER)
        
        # Admin or Stock Clerk users get is_staff = True for access to management routes
        user.is_staff = (role in [UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
        
        if password:
            user.set_password(password)
        if commit:
            user.save()
            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.role = role
            profile.save()
        return user

