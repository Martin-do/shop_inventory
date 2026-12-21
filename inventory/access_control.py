from functools import wraps

from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.shortcuts import redirect


PERMISSION_SECTIONS = {
    "Point of sale": [
        ("access_pos", "Access POS"),
        ("create_sale", "Create sales"),
        ("apply_discount", "Apply discounts"),
        ("view_own_sales", "View own sales"),
        ("view_all_sales", "View all sales"),
        ("reverse_sale", "Reverse completed sales"),
        ("override_insufficient_stock", "Approve POS insufficient-stock overrides"),
        ("sync_offline_sales", "Synchronise offline sales"),
    ],
    "Products": [
        ("view_products", "View products"),
        ("create_products", "Create products"),
        ("edit_products", "Edit product details"),
        ("change_selling_price", "Change selling prices"),
        ("view_cost_price", "View cost prices"),
        ("change_cost_price", "Change cost prices"),
        ("toggle_products", "Activate or deactivate products"),
        ("delete_products", "Permanently delete unused products"),
        ("manage_categories", "Manage categories"),
    ],
    "Inventory": [
        ("view_stock", "View stock quantities"),
        ("receive_stock", "Create and enter stock receipts"),
        ("manage_suppliers", "Create and edit saved suppliers"),
        ("review_stock_receipts", "Review & approve stock receipt lines"),
        ("bulk_approve_stock_receipts", "Bulk-approve stock receipt lines"),
        ("apply_stock_receipts", "Apply approved stock receipts"),
        ("adjust_stock", "Adjust stock balances"),
        ("view_stock_movements", "View stock movements"),
        ("export_stock", "Export stock records"),
    ],
    "Stocktake": [
        ("view_assigned_stocktakes", "View assigned stocktakes"),
        ("count_assigned_zones", "Count assigned zones"),
        ("create_products_during_stocktake", "Create products during stocktake"),
        ("complete_stocktake_zones", "Complete assigned zones"),
        ("view_all_stocktake_zones", "View all stocktake zones"),
        ("create_stocktakes", "Create stocktake sessions"),
        ("assign_stocktake_teams", "Assign counting teams"),
        ("start_stocktakes", "Start stocktake sessions"),
        ("review_stocktake_counts", "Review counts, flag issues & request recounts"),
        ("approve_stocktake_counts", "Approve stocktake counts (single & bulk)"),
        ("resolve_stocktake_issues", "Resolve flagged stocktake issues"),
        ("merge_stocktake_duplicates", "Merge duplicate stocktake counts"),
        ("apply_stocktakes", "Apply approved stocktake totals"),
        ("cancel_stocktakes", "Cancel open stocktake sessions"),
    ],
    "Customers": [
        ("view_customers", "View customers"),
        ("create_customers", "Create customers"),
        ("edit_customers", "Edit customers"),
        ("view_customer_history", "View customer purchase history"),
    ],
    "Reports": [
        ("view_sales_reports", "View sales reports"),
        ("view_daily_close", "View & receive end-of-day sales summaries"),
        ("perform_daily_close", "Close business day & reconcile cash"),
        ("view_stock_valuation", "View stock valuation"),
        ("view_profit_information", "View profit information"),
        ("export_sales", "Export sales"),
        ("export_products", "Export products"),
        ("export_stocktakes", "Export stocktake results"),
    ],
    "Administration": [
        ("view_staff", "View staff accounts"),
        ("create_staff", "Create staff accounts"),
        ("edit_staff", "Edit staff accounts"),
        ("assign_permissions", "Assign staff permissions"),
        ("manage_store_settings", "Manage store settings"),
        ("run_backups", "Run backups"),
        ("view_audit_history", "View audit history"),
        ("export_audit_history", "Export audit history"),
    ],
}

ALL_CODENAMES = [code for rows in PERMISSION_SECTIONS.values() for code, _ in rows]

PRESETS = {
    "cashier": {
        "label": "Cashier",
        # sync_offline_sales is required for checkout itself: the POS submits every
        # sale through the sync endpoint so it works the same on- and offline.
        "permissions": {"access_pos", "create_sale", "sync_offline_sales", "view_own_sales", "view_customers", "create_customers"},
    },
    "senior_cashier": {
        "label": "Senior cashier",
        "permissions": {"access_pos", "create_sale", "sync_offline_sales", "apply_discount", "view_own_sales", "view_all_sales", "reverse_sale", "view_customers", "create_customers", "edit_customers"},
    },
    "inventory_counter": {
        "label": "Inventory counter",
        "permissions": {"view_products", "view_stock", "view_assigned_stocktakes", "count_assigned_zones", "create_products_during_stocktake", "complete_stocktake_zones"},
    },
    "storekeeper": {
        "label": "Storekeeper",
        "permissions": {"view_products", "create_products", "edit_products", "view_stock", "receive_stock", "manage_suppliers", "adjust_stock", "view_stock_movements", "manage_categories", "view_assigned_stocktakes", "count_assigned_zones", "create_products_during_stocktake", "complete_stocktake_zones"},
    },
    "inventory_supervisor": {
        "label": "Inventory supervisor",
        "permissions": {"view_products", "create_products", "edit_products", "change_selling_price", "view_cost_price", "change_cost_price", "view_stock", "receive_stock", "manage_suppliers", "review_stock_receipts", "bulk_approve_stock_receipts", "apply_stock_receipts", "adjust_stock", "view_stock_movements", "manage_categories", "view_assigned_stocktakes", "count_assigned_zones", "create_products_during_stocktake", "complete_stocktake_zones", "view_all_stocktake_zones", "create_stocktakes", "assign_stocktake_teams", "start_stocktakes", "review_stocktake_counts", "approve_stocktake_counts", "resolve_stocktake_issues", "merge_stocktake_duplicates"},
    },
    "manager": {"label": "Manager", "permissions": set(ALL_CODENAMES) - {"assign_permissions"}},
    "owner": {"label": "Owner / system administrator", "permissions": set(ALL_CODENAMES)},
    "custom": {"label": "Custom", "permissions": set()},
}

# Used only for accounts that have never been configured through the granular editor.
# This preserves the application's historical behaviour during migration and in old tests.
LEGACY_ROLE_PERMISSIONS = {
    "cashier": {
        "access_pos", "create_sale", "apply_discount", "view_own_sales", "view_all_sales",
        "view_products", "view_customers", "create_customers", "edit_customers",
        "sync_offline_sales",
    },
    "stock_clerk": {
        "view_products", "create_products", "edit_products", "change_selling_price",
        "view_cost_price", "change_cost_price", "toggle_products", "manage_categories",
        "view_stock", "receive_stock", "adjust_stock", "view_stock_movements", "export_stock",
        "view_assigned_stocktakes", "count_assigned_zones", "create_products_during_stocktake",
        "complete_stocktake_zones", "view_all_stocktake_zones",
    },
    "admin": set(ALL_CODENAMES),
}

SENSITIVE_PERMISSIONS = {
    "reverse_sale", "adjust_stock", "change_selling_price", "change_cost_price",
    "delete_products", "bulk_approve_stock_receipts", "apply_stock_receipts",
    "view_profit_information", "approve_stocktake_counts", "merge_stocktake_duplicates",
    "apply_stocktakes", "cancel_stocktakes", "assign_permissions", "view_audit_history",
    "override_insufficient_stock", "perform_daily_close",
}

URL_PERMISSION_MAP = {
    "dashboard": "view_sales_reports",
    "pos": "access_pos", "pos_add": "create_sale", "pos_remove": "create_sale", "pos_clear": "create_sale", "pos_checkout": "create_sale",
    "product_list": "view_products", "product_create": "create_products", "product_update": "edit_products", "product_toggle_active": "toggle_products", "product_delete": "delete_products",
    "price_entry": "change_selling_price", "price_entry_save": "change_selling_price", "price_entry_next": "change_selling_price", "price_entry_search": "change_selling_price", "price_review": "change_selling_price",
    "receive_stock": "receive_stock",
    "stock_supplier_create": "manage_suppliers", "stock_supplier_detail": "receive_stock", "stock_supplier_receive": "receive_stock",
    "stock_receipt_create": "receive_stock", "stock_receipt_detail": "receive_stock", "stock_receipt_add_line": "receive_stock", "stock_receipt_remove_line": "receive_stock", "stock_receipt_submit": "receive_stock",
    "stock_receipt_review_line": "review_stock_receipts", "stock_receipt_approve_all": "bulk_approve_stock_receipts", "stock_receipt_apply": "apply_stock_receipts", "stock_receipt_quick_apply": "apply_stock_receipts", "stock_receipt_discard": "receive_stock",
    "stocktake_list": "view_assigned_stocktakes", "stocktake_detail": "view_assigned_stocktakes", "stocktake_create": "create_stocktakes",
    "stocktake_assign_zone": "assign_stocktake_teams", "stocktake_start": "start_stocktakes", "stocktake_count_zone": "count_assigned_zones",
    "stocktake_save_count": "count_assigned_zones", "stocktake_edit_record": "count_assigned_zones", "stocktake_remove_count": "count_assigned_zones", "stocktake_restore_count": "count_assigned_zones", "stocktake_quick_product": "create_products_during_stocktake", "stocktake_complete_zone": "complete_stocktake_zones",
    "stocktake_submit_review": "review_stocktake_counts", "stocktake_review_count": "approve_stocktake_counts", "stocktake_approve_all": "approve_stocktake_counts", "stocktake_cancel": "cancel_stocktakes", "stocktake_apply": "apply_stocktakes", "stocktake_quick_apply": "apply_stocktakes", "stocktake_split_and_apply": "apply_stocktakes",
    "stocktake_issues": "view_assigned_stocktakes", "stocktake_flag_issue": "review_stocktake_counts", "stocktake_merge_duplicate": "merge_stocktake_duplicates", "stocktake_resolve_issue": "resolve_stocktake_issues",
    "sale_list": "view_own_sales", "sale_detail": "view_own_sales", "sale_receipt": "view_own_sales", "sale_revert": "reverse_sale",
    "customer_list": "view_customers", "customer_create": "create_customers", "customer_update": "edit_customers",
    "reports": "view_sales_reports", "export_sales_csv": "export_sales", "export_products_csv": "export_products",
    "daily_close_list": "view_daily_close",
    "daily_close_detail": "view_daily_close",
    "daily_close_export_csv": "view_daily_close",
    "daily_close_submit": "perform_daily_close",
    "notification_list": "view_daily_close",
    "notification_mark_read": "view_daily_close",
    "notification_mark_all_read": "view_daily_close",
    "api_notifications_summary": "view_daily_close",
    "api_push_subscribe": "view_daily_close",
    "api_push_unsubscribe": "view_daily_close",
    "audit_history": "view_audit_history", "audit_detail": "view_audit_history", "audit_export_csv": "export_audit_history",
    "settings_dashboard": "manage_store_settings", "trigger_manual_backup": "run_backups",
    "settings_staff_list": "view_staff", "settings_staff_create": "create_staff", "settings_staff_update": "edit_staff",
    "settings_category_list": "manage_categories", "settings_category_update": "manage_categories", "settings_category_delete": "manage_categories",
    "api_product_search": "view_products", "api_active_catalog": "view_products", "api_sync_offline": "sync_offline_sales",
    "api_pos_override_request": "create_sale",
    "api_pos_override_status": "create_sale",
    "api_pos_override_cancel": "create_sale",
    "api_pos_override_pin": "create_sale",
    "api_pos_override_pending": "override_insufficient_stock",
    "api_pos_override_decide": "override_insufficient_stock",
    "api_product_quick_price": "change_selling_price",
    "api_pos_price_flag_create": "create_sale",
    "api_pos_price_flag_status": "create_sale",
    "api_pos_price_flag_cancel": "create_sale",
    "api_pos_price_flag_pin": "create_sale",
    "api_pos_price_flag_pending": "change_selling_price",
    "api_pos_price_flag_decide": "change_selling_price",
}


def permission_name(codename):
    return f"inventory.{codename}"


def permission_for_request(request):
    match = getattr(request, "resolver_match", None)
    return URL_PERMISSION_MAP.get(getattr(match, "url_name", ""))


def is_granularly_configured(user):
    """Return True once a user has an explicit permission selection or preset marker."""
    if not user or not user.is_authenticated:
        return False
    preset_names = [data["label"] for data in PRESETS.values()]
    if user.groups.filter(name__in=preset_names).exists():
        return True
    return user.user_permissions.filter(
        content_type__app_label="inventory", codename__in=ALL_CODENAMES
    ).exists()


def has_access(user, codename):
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if user.has_perm(permission_name(codename)):
        return True
    if is_granularly_configured(user):
        return False
    role = getattr(user, "role", "cashier")
    return codename in LEGACY_ROLE_PERMISSIONS.get(role, set())


def can_view_sale(user, sale):
    """Cashiers see their own receipts; 'view all sales' or 'reverse_sale' widens that to everyone's."""
    if has_access(user, "view_all_sales") or has_access(user, "reverse_sale"):
        return True
    if not (has_access(user, "view_own_sales") or has_access(user, "create_sale")):
        return False
    if sale.cashier_id and sale.cashier_id == getattr(user, "pk", None):
        return True
    # Older sales recorded only the typed cashier name.
    if not sale.cashier_id and sale.cashier_name:
        return sale.cashier_name in {user.get_full_name(), user.username}
    return False


def permission_required(codename):
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path())
            if has_access(request.user, codename):
                return view_func(request, *args, **kwargs)
            messages.error(request, "Access denied. This staff account does not have the required permission.")
            return redirect("dashboard")
        return wrapped
    return decorator
