from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import Resolver404, resolve

from .access_control import URL_PERMISSION_MAP, has_access


STOCKTAKE_ENTRY_PERMISSIONS = (
    "view_assigned_stocktakes",
    "count_assigned_zones",
    "create_products_during_stocktake",
    "complete_stocktake_zones",
    "view_all_stocktake_zones",
    "assign_stocktake_teams",
    "start_stocktakes",
    "review_stocktake_counts",
    "approve_stocktake_counts",
    "resolve_stocktake_issues",
    "merge_stocktake_duplicates",
    "apply_stocktakes",
    "cancel_stocktakes",
)


POS_LOOKUP_ENDPOINTS = {"api_product_search", "api_active_catalog"}
POS_LOOKUP_PERMISSIONS = ("access_pos", "view_products", "receive_stock")
RECEIPT_ENTRY_PERMISSIONS = (
    "receive_stock",
    "manage_suppliers",
    "review_stock_receipts",
    "bulk_approve_stock_receipts",
    "apply_stock_receipts",
)
SALES_VIEW_PERMISSIONS = ("view_own_sales", "view_all_sales", "reverse_sale", "create_sale")


class GranularPermissionMiddleware:
    """Enforce mapped permissions while preserving legacy-role compatibility."""

    def __init__(self, get_response):
        self.get_response = get_response

    def _can_enter_stocktake(self, user):
        return any(has_access(user, codename) for codename in STOCKTAKE_ENTRY_PERMISSIONS)

    def _can_enter_receipts(self, user):
        return any(has_access(user, codename) for codename in RECEIPT_ENTRY_PERMISSIONS)

    def _has_required_access(self, user, url_name, codename):
        if url_name in {"stocktake_list", "stocktake_detail", "stocktake_issues"}:
            return self._can_enter_stocktake(user)
        if url_name == "stocktake_resolve_issue":
            return (
                has_access(user, "count_assigned_zones")
                or has_access(user, "review_stocktake_counts")
                or has_access(user, "resolve_stocktake_issues")
            )
        if url_name in {"stocktake_review_count", "stocktake_approve_all"}:
            return has_access(user, "review_stocktake_counts") or has_access(user, "approve_stocktake_counts")
        if url_name == "stocktake_merge_duplicate":
            return has_access(user, "review_stocktake_counts") or has_access(user, "merge_stocktake_duplicates")
        if url_name == "stocktake_cancel":
            return has_access(user, "apply_stocktakes") or has_access(user, "cancel_stocktakes")
        if url_name == "stock_supplier_create":
            return has_access(user, "receive_stock") or has_access(user, "manage_suppliers")
        if url_name == "stock_receipt_approve_all":
            return has_access(user, "review_stock_receipts") or has_access(user, "bulk_approve_stock_receipts")
        if url_name in {"receive_stock", "stock_receipt_detail", "stock_supplier_detail"}:
            return self._can_enter_receipts(user)
        if url_name == "api_sync_offline":
            return has_access(user, "create_sale") or has_access(user, "sync_offline_sales")
        if url_name in {"api_pos_override_request", "api_pos_override_status", "api_pos_override_cancel", "api_pos_override_pin"}:
            return (
                has_access(user, "create_sale")
                or has_access(user, "sync_offline_sales")
                or has_access(user, "override_insufficient_stock")
            )
        if url_name in {"api_pos_price_flag_create", "api_pos_price_flag_status", "api_pos_price_flag_cancel", "api_pos_price_flag_pin"}:
            return (
                has_access(user, "create_sale")
                or has_access(user, "sync_offline_sales")
                or has_access(user, "access_pos")
                or has_access(user, "change_selling_price")
            )
        if url_name in POS_LOOKUP_ENDPOINTS:
            # The checkout and receipt screens cannot work without looking products up, so
            # anyone allowed to sell or receive stock may read the catalogue.
            return any(has_access(user, code) for code in POS_LOOKUP_PERMISSIONS)
        if url_name in {"sale_list", "sale_detail", "sale_receipt"}:
            # The view itself limits which sales are visible.
            return any(has_access(user, code) for code in SALES_VIEW_PERMISSIONS)
        if url_name in {"daily_close_list", "daily_close_detail"}:
            return has_access(user, "view_daily_close") or has_access(user, "perform_daily_close")
        return has_access(user, codename)

    def _landing_page(self, user):
        if has_access(user, "access_pos"):
            return "pos"
        if self._can_enter_receipts(user):
            return "receive_stock"
        if self._can_enter_stocktake(user):
            return "stocktake_list"
        for codename, route in (
            ("view_products", "product_list"),
            ("change_selling_price", "price_entry"),
            ("view_all_sales", "sale_list"),
            ("reverse_sale", "sale_list"),
            ("view_own_sales", "sale_list"),
            ("view_customers", "customer_list"),
            ("manage_categories", "settings_category_list"),
        ):
            if has_access(user, codename):
                return route
        return "login"

    def __call__(self, request):
        if request.user.is_authenticated:
            try:
                match = resolve(request.path_info)
            except Resolver404:
                match = None
            url_name = getattr(match, "url_name", "")
            codename = URL_PERMISSION_MAP.get(url_name)
            if url_name == "stocktake_product_search":
                codename = "count_assigned_zones"
            if codename and not self._has_required_access(request.user, url_name, codename):
                if request.path_info.startswith("/api/") or request.path_info.startswith("/stocktakes/api/"):
                    return JsonResponse(
                        {"error": "Your account does not have permission for this action."},
                        status=403,
                    )
                if url_name != "dashboard":
                    # Everyone lands on the dashboard after login. Staff without
                    # reporting access are simply sent to their own home page,
                    # without an "access denied" error on every sign-in.
                    messages.error(request, "Access denied. Your account does not have permission for that action.")
                return redirect(self._landing_page(request.user))
        return self.get_response(request)
