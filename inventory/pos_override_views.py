import json
from datetime import timedelta
from functools import wraps
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from .access_control import has_access
from .audit_signals import log_event
from .models import (
    AuditLog,
    PosStockOverrideRequest,
    Product,
    SaleItem,
    StoreSettings,
    UserProfile,
)

OVERRIDE_TTL_MINUTES = 15
PIN_MAX_ATTEMPTS = 5
PIN_LOCKOUT_SECONDS = 300


def _client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "unknown")


def _can_request_override(user):
    if not user or not user.is_authenticated:
        return False
    return (
        user.is_superuser
        or has_access(user, "create_sale")
        or has_access(user, "sync_offline_sales")
        or has_access(user, "override_insufficient_stock")
    )


def _request_api_required(view_func):
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({"error": "Authentication required."}, status=401)
        if not _can_request_override(request.user):
            return JsonResponse({"error": "You do not have permission for this action."}, status=403)
        return view_func(request, *args, **kwargs)
    return wrapped


def _approver_api_required(view_func):
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({"error": "Authentication required."}, status=401)
        if not has_access(request.user, "override_insufficient_stock"):
            return JsonResponse({"error": "You do not have permission to approve POS stock overrides."}, status=403)
        return view_func(request, *args, **kwargs)
    return wrapped


def _expire_stale_requests():
    PosStockOverrideRequest.objects.filter(
        status=PosStockOverrideRequest.STATUS_PENDING,
        expires_at__lte=timezone.now(),
    ).update(status=PosStockOverrideRequest.STATUS_EXPIRED)


def approvers_with_pin():
    """Return active users who can approve stock overrides and have a saved PIN."""
    profiles = (
        UserProfile.objects.select_related("user")
        .filter(user__is_active=True)
        .exclude(approval_pin_hash="")
        .order_by("user__username")
    )
    return [
        profile.user
        for profile in profiles
        if has_access(profile.user, "override_insufficient_stock")
    ]


def _serialize_request(req):
    return {
        "id": req.pk,
        "token": req.token,
        "cashier": req.cashier.get_full_name() or req.cashier.username,
        "cashier_username": req.cashier.username,
        "items": req.items,
        "status": req.status,
        "approval_method": req.approval_method,
        "decided_by": (req.decided_by.get_full_name() or req.decided_by.username) if req.decided_by else None,
        "decision_note": req.decision_note,
        "created_at": req.created_at.isoformat(),
        "expires_at": req.expires_at.isoformat(),
    }


@_request_api_required
@require_POST
def api_pos_override_request(request):
    settings = StoreSettings.get_solo()
    if settings.pos_stock_override_mode != StoreSettings.OVERRIDE_APPROVAL:
        return JsonResponse(
            {"error": "Manager approval mode is not currently enabled in Store Settings."},
            status=400,
        )

    try:
        data = json.loads(request.body or "{}")
    except (TypeError, ValueError) as exc:
        return JsonResponse({"error": f"Invalid JSON payload: {exc}"}, status=400)

    items_data = data.get("items")
    if not isinstance(items_data, list) or not items_data:
        return JsonResponse({"error": "No items provided."}, status=400)

    requested_base_by_barcode = {}
    barcodes = set()
    for item in items_data:
        barcode = str(item.get("barcode", "")).strip()
        sale_unit = str(item.get("sale_unit", "unit") or "unit").strip().lower()
        if sale_unit not in {SaleItem.SALE_UNIT, SaleItem.SALE_PACK}:
            return JsonResponse({"error": f"Invalid sale unit for barcode '{barcode}'."}, status=400)
        try:
            sale_quantity = int(item.get("sale_quantity", item.get("quantity", 0)))
        except (TypeError, ValueError):
            return JsonResponse({"error": f"Invalid quantity for barcode '{barcode}'."}, status=400)
        if not barcode or sale_quantity < 1:
            return JsonResponse({"error": "Each item needs a barcode and quantity of at least 1."}, status=400)
        barcodes.add(barcode)
        requested_base_by_barcode.setdefault(barcode, []).append((sale_unit, sale_quantity))

    products = {
        product.barcode: product
        for product in Product.objects.filter(barcode__in=barcodes, is_active=True)
    }
    short_items = []
    for barcode, entries in requested_base_by_barcode.items():
        product = products.get(barcode)
        if not product:
            return JsonResponse({"error": f"Product not found or inactive: {barcode}"}, status=400)
        base_requested = 0
        for sale_unit, sale_quantity in entries:
            if sale_unit == SaleItem.SALE_PACK:
                if not product.units_per_pack:
                    return JsonResponse({"error": f"{product.name} is not configured for pack sales."}, status=400)
                base_requested += sale_quantity * product.units_per_pack
            else:
                base_requested += sale_quantity
        available = product.stock_on_hand
        if base_requested > available:
            short_items.append({
                "barcode": product.barcode,
                "name": product.name,
                "variant": product.variant or "",
                "available_stock": available,
                "requested_base": base_requested,
                "shortfall": base_requested - max(0, available),
            })

    if not short_items:
        return JsonResponse({"error": "All requested items have sufficient stock on record."}, status=400)

    _expire_stale_requests()
    req = PosStockOverrideRequest.objects.create(
        token=uuid4().hex,
        cashier=request.user,
        items=short_items,
        expires_at=timezone.now() + timedelta(minutes=OVERRIDE_TTL_MINUTES),
    )
    log_event(
        AuditLog.ACTION_CREATE,
        f"Requested POS stock override for {len(short_items)} item(s)",
        req,
        metadata={"items": short_items, "cashier": request.user.username},
        actor=request.user,
    )
    return JsonResponse(_serialize_request(req), status=201)


@_request_api_required
@require_GET
def api_pos_override_status(request, token):
    req = PosStockOverrideRequest.objects.select_related("cashier", "decided_by").filter(token=token).first()
    if not req:
        return JsonResponse({"error": "Override request not found."}, status=404)
    if req.cashier_id != request.user.pk and not has_access(request.user, "override_insufficient_stock"):
        return JsonResponse({"error": "Access denied."}, status=403)
    if req.status == PosStockOverrideRequest.STATUS_PENDING and req.expires_at <= timezone.now():
        req.status = PosStockOverrideRequest.STATUS_EXPIRED
        req.save(update_fields=["status"])
    return JsonResponse(_serialize_request(req))


@_request_api_required
@require_POST
@transaction.atomic
def api_pos_override_cancel(request, token):
    req = PosStockOverrideRequest.objects.select_for_update().filter(token=token).first()
    if not req:
        return JsonResponse({"error": "Override request not found."}, status=404)
    if req.cashier_id != request.user.pk and not has_access(request.user, "override_insufficient_stock"):
        return JsonResponse({"error": "Access denied."}, status=403)
    if req.status == PosStockOverrideRequest.STATUS_PENDING:
        req.status = PosStockOverrideRequest.STATUS_CANCELLED
        req.decided_by = request.user
        req.decided_at = timezone.now()
        req.save(update_fields=["status", "decided_by", "decided_at"])
        log_event(
            AuditLog.ACTION_UPDATE,
            f"Cancelled POS stock override request {req.token[:8]}",
            req,
            actor=request.user,
        )
    return JsonResponse({"ok": True, "status": req.status})


@_request_api_required
@require_POST
@transaction.atomic
def api_pos_override_pin(request, token):
    req = PosStockOverrideRequest.objects.select_for_update().select_related("cashier").filter(token=token).first()
    if not req:
        return JsonResponse({"error": "Override request not found."}, status=404)
    if req.cashier_id != request.user.pk and not has_access(request.user, "override_insufficient_stock"):
        return JsonResponse({"error": "Access denied."}, status=403)
    if req.status != PosStockOverrideRequest.STATUS_PENDING:
        return JsonResponse({"error": f"This request is already {req.status}."}, status=409)
    if req.expires_at <= timezone.now():
        req.status = PosStockOverrideRequest.STATUS_EXPIRED
        req.save(update_fields=["status"])
        return JsonResponse({"error": "This override request has expired."}, status=409)

    try:
        data = json.loads(request.body or "{}")
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    raw_pin = str(data.get("pin", "") or "").strip()
    raw_approver_id = data.get("approver_id")
    if not raw_pin:
        return JsonResponse({"error": "Enter the manager approval PIN."}, status=400)

    approver = None
    if raw_approver_id not in (None, ""):
        try:
            approver = User.objects.select_related("profile").filter(pk=int(raw_approver_id), is_active=True).first()
        except (TypeError, ValueError):
            return JsonResponse({"error": "Select a valid manager."}, status=400)
    else:
        candidates = approvers_with_pin()
        if len(candidates) == 1:
            approver = candidates[0]
        else:
            return JsonResponse({"error": "Select the approving manager."}, status=400)

    if not approver or not has_access(approver, "override_insufficient_stock"):
        return JsonResponse({"error": "Selected account cannot approve POS stock overrides."}, status=403)

    profile, _ = UserProfile.objects.get_or_create(user=approver)
    if not profile.has_approval_pin:
        return JsonResponse({"error": "Selected manager has not set an approval PIN yet."}, status=400)

    fail_key = f"pos_override_pin_fail:{_client_ip(request)}:{approver.pk}"
    attempts = int(cache.get(fail_key, 0) or 0)
    if attempts >= PIN_MAX_ATTEMPTS:
        return JsonResponse(
            {"error": "Too many incorrect PIN attempts. Wait 5 minutes or approve from the manager's device."},
            status=429,
        )

    if not profile.check_approval_pin(raw_pin):
        cache.set(fail_key, attempts + 1, timeout=PIN_LOCKOUT_SECONDS)
        remaining = max(0, PIN_MAX_ATTEMPTS - (attempts + 1))
        log_event(
            AuditLog.ACTION_UPDATE,
            f"Failed PIN attempt for POS stock override {req.token[:8]}",
            req,
            metadata={"approver": approver.username, "cashier": req.cashier.username, "remaining": remaining},
            actor=request.user,
        )
        msg = (
            f"Incorrect PIN. {remaining} attempt(s) remaining."
            if remaining
            else "Too many incorrect PIN attempts. Locked for 5 minutes."
        )
        return JsonResponse({"error": msg}, status=403 if remaining else 429)

    cache.delete(fail_key)
    req.status = PosStockOverrideRequest.STATUS_APPROVED
    req.approval_method = "pin"
    req.decided_by = approver
    req.decided_at = timezone.now()
    req.decision_note = "Approved on till with manager PIN"
    req.save(update_fields=["status", "approval_method", "decided_by", "decided_at", "decision_note"])
    log_event(
        AuditLog.ACTION_UPDATE,
        f"Approved POS stock override {req.token[:8]} via PIN",
        req,
        metadata={"method": "pin", "cashier": req.cashier.username, "approver": approver.username, "items": req.items},
        actor=approver,
    )
    return JsonResponse({"ok": True, **_serialize_request(req)})


@_approver_api_required
@require_GET
def api_pos_override_pending(request):
    _expire_stale_requests()
    pending = (
        PosStockOverrideRequest.objects.select_related("cashier", "decided_by")
        .filter(status=PosStockOverrideRequest.STATUS_PENDING)
        .order_by("created_at")[:10]
    )
    return JsonResponse({"requests": [_serialize_request(req) for req in pending]})


@_approver_api_required
@require_POST
@transaction.atomic
def api_pos_override_decide(request, token):
    req = PosStockOverrideRequest.objects.select_for_update().select_related("cashier").filter(token=token).first()
    if not req:
        return JsonResponse({"error": "Override request not found."}, status=404)
    if req.status != PosStockOverrideRequest.STATUS_PENDING:
        return JsonResponse({"error": f"This request is already {req.status}."}, status=409)
    if req.expires_at <= timezone.now():
        req.status = PosStockOverrideRequest.STATUS_EXPIRED
        req.save(update_fields=["status"])
        return JsonResponse({"error": "This override request has expired."}, status=409)

    try:
        data = json.loads(request.body or "{}")
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    decision = str(data.get("decision", "") or "").strip().lower()
    note = str(data.get("note", "") or "").strip()[:240]
    if decision not in {"approve", "reject"}:
        return JsonResponse({"error": "Decision must be 'approve' or 'reject'."}, status=400)

    req.status = (
        PosStockOverrideRequest.STATUS_APPROVED
        if decision == "approve"
        else PosStockOverrideRequest.STATUS_REJECTED
    )
    req.approval_method = "remote"
    req.decided_by = request.user
    req.decided_at = timezone.now()
    req.decision_note = note
    req.save(update_fields=["status", "approval_method", "decided_by", "decided_at", "decision_note"])
    log_event(
        AuditLog.ACTION_UPDATE,
        f"{'Approved' if decision == 'approve' else 'Rejected'} POS stock override {req.token[:8]} remotely",
        req,
        metadata={"method": "remote", "cashier": req.cashier.username, "approver": request.user.username, "items": req.items, "note": note},
        actor=request.user,
    )
    return JsonResponse({"ok": True, **_serialize_request(req)})
