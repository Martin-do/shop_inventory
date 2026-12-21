from django import forms
from django.contrib.auth.models import Group, Permission, User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError

from .access_control import ALL_CODENAMES, PERMISSION_SECTIONS, PRESETS, SENSITIVE_PERMISSIONS, has_access
from .models import UserProfile


PERMISSION_DESCRIPTIONS = {
    "access_pos": "Allows the staff member to open and use the point-of-sale screen.",
    "create_sale": "Allows adding items to the cart and completing a customer sale.",
    "apply_discount": "Allows reducing a sale total by entering a discount during checkout.",
    "view_own_sales": "Allows viewing receipts and transactions completed by this staff account.",
    "view_all_sales": "Allows viewing sales completed by every cashier, not only their own.",
    "reverse_sale": "Allows cancelling a completed sale and restoring its sold quantities to stock. A reason is required.",
    "override_insufficient_stock": "Allows approving or performing POS sales above recorded stock when override mode is enabled.",
    "sync_offline_sales": "Allows transactions recorded offline to be submitted to the server when connectivity returns.",
    "view_products": "Allows opening the product catalogue and searching product records.",
    "create_products": "Allows adding new products to the catalogue outside a stocktake.",
    "edit_products": "Allows changing product names, variants, categories and other catalogue details.",
    "change_selling_price": "Allows changing the price customers are charged for a product.",
    "view_cost_price": "Allows seeing product purchase costs and cost-based values.",
    "change_cost_price": "Allows changing the recorded purchase cost of a product.",
    "toggle_products": "Allows activating or deactivating products so they appear or disappear from normal sales workflows.",
    "delete_products": "Allows permanently deleting unused products that have no sales, stock, stocktake or receipt history.",
    "manage_categories": "Allows creating, renaming and deleting product categories.",
    "view_stock": "Allows seeing current available quantities for products.",
    "receive_stock": "Allows recording newly delivered stock on draft receipts and submitting them for approval.",
    "manage_suppliers": "Allows creating and editing saved supplier records for recurring deliveries.",
    "review_stock_receipts": "Allows reviewing submitted stock receipts, adjusting approved quantities, and approving lines.",
    "bulk_approve_stock_receipts": "Allows approving all priced lines on a submitted stock receipt in a single click.",
    "apply_stock_receipts": "Allows applying approved stock receipts so their quantities are added to live stock.",
    "adjust_stock": "Allows manually increasing or decreasing an existing stock balance with an audit reason.",
    "view_stock_movements": "Allows viewing receipts, sales, returns and adjustments that changed stock.",
    "export_stock": "Allows downloading stock records for use outside the application.",
    "view_assigned_stocktakes": "Allows seeing stocktake sessions and zones assigned to this staff member.",
    "count_assigned_zones": "Allows entering physical product counts in zones assigned to this staff member.",
    "create_products_during_stocktake": "Allows adding a missing product while counting opening inventory.",
    "complete_stocktake_zones": "Allows marking an assigned counting zone as finished.",
    "view_all_stocktake_zones": "Allows seeing every zone and team in a stocktake, including zones not assigned to the staff member.",
    "create_stocktakes": "Allows creating a new opening-inventory or reconciliation session and defining its zones.",
    "assign_stocktake_teams": "Allows assigning staff members to stocktake zones.",
    "start_stocktakes": "Allows moving a draft stocktake into active counting.",
    "review_stocktake_counts": "Allows submitting stocktakes for review, flagging discrepancies for clerks, and requesting recounts (also includes approving counts).",
    "approve_stocktake_counts": "Allows approving individual or bulk stocktake counts without granting full review or apply rights.",
    "resolve_stocktake_issues": "Allows resolving flagged stocktake discrepancy items in the clerk review queue.",
    "merge_stocktake_duplicates": "Allows merging duplicate product counts inside a stocktake session.",
    "apply_stocktakes": "Allows applying final approved stocktake totals (and split-and-apply) into the shop's live sellable stock balances.",
    "cancel_stocktakes": "Allows cancelling an open draft, counting, or review stocktake session with a reason.",
    "view_customers": "Allows opening and searching the customer list.",
    "create_customers": "Allows registering a new customer during or outside a sale.",
    "edit_customers": "Allows changing customer contact details and notes.",
    "view_customer_history": "Allows viewing a customer's previous purchases and receipts.",
    "view_sales_reports": "Allows viewing sales summaries and operational report pages.",
    "view_daily_close": "Allows viewing end-of-day sales summaries, full daily breakdowns, and receiving close-of-business notifications.",
    "perform_daily_close": "Allows closing a business day, recording counted cash, and triggering end-of-day notifications.",
    "view_stock_valuation": "Allows seeing the monetary value of stock currently held by the shop.",
    "view_profit_information": "Allows seeing profit-related figures derived from selling and cost prices.",
    "export_sales": "Allows downloading sales records as a CSV file.",
    "export_products": "Allows downloading the product catalogue as a CSV file.",
    "export_stocktakes": "Allows downloading stocktake counts and approved results.",
    "view_staff": "Allows viewing the list of staff accounts and their access summaries.",
    "create_staff": "Allows creating a new staff login account.",
    "edit_staff": "Allows changing staff identity details, password and account status.",
    "assign_permissions": "Allows selecting the exact permissions granted to other staff accounts. A non-owner cannot grant access they do not possess.",
    "manage_store_settings": "Allows changing store identity, receipt, tax and integration settings.",
    "run_backups": "Allows starting a manual data backup and viewing backup results.",
    "view_audit_history": "Allows viewing who performed audited actions, when they occurred and what changed.",
    "export_audit_history": "Allows downloading the complete staff action history as a CSV file.",
}


class StaffAccessForm(forms.ModelForm):
    password = forms.CharField(widget=forms.PasswordInput(), required=False, help_text="Leave blank to keep the current password.")
    approval_pin = forms.CharField(
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password", "inputmode": "numeric", "placeholder": "4–8 characters"}),
        required=False,
        max_length=8,
        help_text="Optional 4–8 character PIN for fast on-till stock override approval. Leave blank to keep the current PIN.",
    )
    clear_approval_pin = forms.BooleanField(
        required=False,
        label="Remove saved approval PIN",
    )
    preset = forms.ChoiceField(
        choices=[(key, data["label"]) for key, data in PRESETS.items()],
        required=False,
        initial="custom",
        help_text="Choose a starting permission bundle, then customise individual access below.",
    )
    permissions = forms.ModelMultipleChoiceField(
        queryset=Permission.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    class Meta:
        model = User
        fields = ["username", "first_name", "last_name", "email", "is_active"]

    @property
    def can_assign_permissions(self):
        """Editing identity details and choosing access are separate rights."""
        return self.actor is None or has_access(self.actor, "assign_permissions")

    def __init__(self, *args, actor=None, **kwargs):
        self.actor = actor
        super().__init__(*args, **kwargs)
        permission_qs = Permission.objects.filter(
            content_type__app_label="inventory",
            codename__in=ALL_CODENAMES,
        ).select_related("content_type").order_by("name")
        self.fields["permissions"].queryset = permission_qs

        selected_codes = set()
        if self.is_bound:
            if hasattr(self.data, "getlist"):
                raw_selected = self.data.getlist("permissions")
            else:
                raw_selected = self.data.get("permissions", [])
                if not isinstance(raw_selected, (list, tuple, set)):
                    raw_selected = [raw_selected] if raw_selected not in (None, "") else []
            selected_ids = {str(value) for value in raw_selected}
            selected_codes = set(permission_qs.filter(pk__in=selected_ids).values_list("codename", flat=True))
        elif self.instance.pk:
            direct_codes = set(
                self.instance.user_permissions.filter(
                    content_type__app_label="inventory", codename__in=ALL_CODENAMES
                ).values_list("codename", flat=True)
            )
            has_custom_marker = self.instance.groups.filter(name=PRESETS["custom"]["label"]).exists()
            if direct_codes or has_custom_marker:
                selected_codes = direct_codes
            else:
                selected_codes = {
                    value.split(".", 1)[1]
                    for value in self.instance.get_all_permissions()
                    if value.startswith("inventory.")
                }
            selected_permission_ids = permission_qs.filter(
                codename__in=selected_codes
            ).values_list("pk", flat=True)
            # The custom template compares submitted checkbox values as strings.
            # Store initial values in the same representation so saved access
            # renders as checked when the staff editor is reopened.
            self.fields["permissions"].initial = [
                str(permission_id) for permission_id in selected_permission_ids
            ]

            matching_group = self.instance.groups.filter(name__in=[data["label"] for data in PRESETS.values()]).first()
            if matching_group:
                for key, data in PRESETS.items():
                    if data["label"] == matching_group.name:
                        self.fields["preset"].initial = key
                        break
            elif selected_codes:
                self.fields["preset"].initial = "custom"
        else:
            self.fields["password"].required = True
            self.fields["password"].help_text = "Required for a new staff account."

        if not self.can_assign_permissions:
            self.fields["permissions"].disabled = True
            self.fields["preset"].disabled = True

        self.permission_sections = []
        by_code = {p.codename: p for p in permission_qs}
        for section, rows in PERMISSION_SECTIONS.items():
            entries = []
            for codename, label in rows:
                permission = by_code.get(codename)
                if permission:
                    entries.append({
                        "permission": permission,
                        "codename": codename,
                        "label": label,
                        "description": PERMISSION_DESCRIPTIONS.get(codename, permission.name),
                        "sensitive": codename in SENSITIVE_PERMISSIONS,
                        "checked": codename in selected_codes,
                    })
            self.permission_sections.append((section, entries))

    def clean_is_active(self):
        active = self.cleaned_data.get("is_active")
        if not active and self.actor and self.instance.pk and self.instance.pk == self.actor.pk:
            raise forms.ValidationError("You cannot deactivate your own account.")
        return active

    def clean_password(self):
        """Apply the project's password rules to staff-set passwords."""
        password = self.cleaned_data.get("password")
        if not password:
            return password
        candidate = User(
            username=self.data.get("username", ""),
            first_name=self.data.get("first_name", ""),
            last_name=self.data.get("last_name", ""),
            email=self.data.get("email", ""),
        )
        try:
            validate_password(password, candidate)
        except DjangoValidationError as error:
            raise forms.ValidationError(list(error.messages))
        return password

    def clean_permissions(self):
        selected = self.cleaned_data.get("permissions")
        if self.actor and not self.actor.is_superuser:
            actor_codes = set(self.actor.get_all_permissions())
            forbidden = [p for p in selected if f"inventory.{p.codename}" not in actor_codes]
            if forbidden:
                raise forms.ValidationError("You cannot grant permissions that your own account does not possess.")
        return selected

    def clean_approval_pin(self):
        pin = (self.cleaned_data.get("approval_pin") or "").strip()
        if pin and len(pin) < 4:
            raise forms.ValidationError("Approval PIN must be between 4 and 8 characters.")
        return pin

    def save(self, commit=True):
        creating = self.instance.pk is None
        user = super().save(commit=False)
        password = self.cleaned_data.get("password")
        if password:
            user.set_password(password)
        # Access comes from the granular permissions below. is_staff would also
        # open the Django admin site, so only real superusers keep it.
        user.is_staff = user.is_superuser
        if commit:
            user.save()
            profile, _ = UserProfile.objects.get_or_create(user=user)
            if self.cleaned_data.get("clear_approval_pin"):
                profile.set_approval_pin("")
                profile.save(update_fields=["approval_pin_hash"])
            elif self.cleaned_data.get("approval_pin"):
                profile.set_approval_pin(self.cleaned_data["approval_pin"])
                profile.save(update_fields=["approval_pin_hash"])

            if not self.can_assign_permissions:
                if creating:
                    # A brand-new account must never fall back to the legacy
                    # role defaults, which grant cashier access. Mark it
                    # configured with an empty permission set instead.
                    group, _ = Group.objects.get_or_create(name=PRESETS["custom"]["label"])
                    group.permissions.clear()
                    user.groups.add(group)
                return user

            preset = self.cleaned_data.get("preset") or "custom"
            selected = self.cleaned_data.get("permissions")
            selected_codes = {permission.codename for permission in selected}
            user.groups.clear()

            if preset == "custom":
                group, _ = Group.objects.get_or_create(name=PRESETS["custom"]["label"])
                group.permissions.clear()
                user.groups.add(group)
            elif selected_codes == set(PRESETS[preset]["permissions"]):
                group = Group.objects.filter(name=PRESETS[preset]["label"]).first()
                if group:
                    user.groups.add(group)
            else:
                group, _ = Group.objects.get_or_create(name=PRESETS["custom"]["label"])
                group.permissions.clear()
                user.groups.add(group)

            user.user_permissions.set(selected)
        return user
