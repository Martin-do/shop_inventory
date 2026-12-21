import json
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from .access_control import has_access
from .audit_signals import log_event
from .models import AuditLog, PosPriceFlagRequest, Product, UserProfile

PRICE_FLAG_TTL_MINUTES = 15
PIN_MAX_ATTEMPTS = 5
PIN_LOCKOUT_SECONDS = 300
MAX_SELLING_PRICE = Decimal("10000000.00")
MAX_UNITS_PER_PACK = 1000


def _parse_units_per_pack(raw, *, allow_blank=True):
    text = str(raw if raw is not None else "").strip()
    if not text:
        if allow_blank:
            return None, None
        return None, "Enter units per pack."
    try:
        value = int(text)
    except (TypeError, ValueError):
        return None, "Units per pack must be a whole number."
    if value < 2:
        return None, "Units per pack must be at least 2."
    if value > MAX_UNITS_PER_PACK:
        return None, "Units per pack cannot exceed 1,000 (that looks like a barcode scan)."
    return value, None


def _client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "unknown")


def _parse_json_or_post(request):
    if request.content_type and "application/json" in request.content_type:
        try:
            return json.loads(request.body or "{}")
        except (TypeError, ValueError):
            return None
    return request.POST


def _parse_price(raw, *, allow_blank=False, allow_zero=True, label="Price"):
    text = str(raw if raw is not None else "").strip().replace(",", "")
    if not text:
        if allow_blank:
            return None, None
        return None, f"Enter a valid {label.lower()}."
    try:
        value = Decimal(text).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None, f"Enter a valid {label.lower()}."
    if not value.is_finite() or value < 0:
        return None, f"{label} cannot be negative."
    if value > MAX_SELLING_PRICE:
        return None, f"{label} is too large (that looks like a barcode scan)."
    if not allow_zero and value <= 0:
        return None, f"{label} must be greater than zero."
    return value, None


def _can_flag_price(user):
    if not user or not user.is_authenticated:
        return False
    return (
        user.is_superuser
        or has_access(user, "create_sale")
        or has_access(user, "sync_offline_sales")
        or has_access(user, "access_pos")
        or has_access(user, "change_selling_price")
    )


def _cashier_api_required(view_func):
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({"error": "Authentication required."}, status=401)
        if not _can_flag_price(request.user):
            return JsonResponse({"error": "You do not have permission for this action."}, status=403)
        return view_func(request, *args, **kwargs)
    return wrapped


def _price_editor_api_required(view_func):
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({"error": "Authentication required."}, status=401)
        if not has_access(request.user, "change_selling_price"):
            return JsonResponse({"error": "You do not have permission to change selling prices."}, status=403)
        return view_func(request, *args, **kwargs)
    return wrapped


def _expire_stale_flags():
    PosPriceFlagRequest.objects.filter(
        status=PosPriceFlagRequest.STATUS_PENDING,
        expires_at__lte=timezone.now(),
    ).update(status=PosPriceFlagRequest.STATUS_EXPIRED)


def price_approvers_with_pin():
    """Return active users allowed to change selling prices who have a saved PIN."""
    profiles = (
        UserProfile.objects.select_related("user")
        .filter(user__is_active=True)
        .exclude(approval_pin_hash="")
        .order_by("user__username")
    )
    return [
        profile.user
        for profile in profiles
        if has_access(profile.user, "change_selling_price")
    ]


def _apply_price_update(
    product,
    new_unit_price,
    new_pack_price,
    *,
    actor,
    source,
    note="",
    update_pack=False,
    new_units_per_pack=None,
    update_units_per_pack=False,
):
    before = {
        "selling_price": str(product.selling_price),
        "pack_selling_price": str(product.pack_selling_price) if product.pack_selling_price is not None else "",
        "units_per_pack": product.units_per_pack,
    }
    product.selling_price = new_unit_price
    update_fields = ["selling_price", "updated_at"]
    if update_units_per_pack:
        product.units_per_pack = new_units_per_pack
        update_fields.append("units_per_pack")
        if new_units_per_pack is None:
            product.pack_selling_price = None
            update_fields.append("pack_selling_price")
    if update_pack and product.units_per_pack:
        product.pack_selling_price = new_pack_price
        if "pack_selling_price" not in update_fields:
            update_fields.append("pack_selling_price")
    product.save(update_fields=update_fields)
    after = {
        "selling_price": str(product.selling_price),
        "pack_selling_price": str(product.pack_selling_price) if product.pack_selling_price is not None else "",
        "units_per_pack": product.units_per_pack,
    }
    log_event(
        AuditLog.ACTION_UPDATE,
        f"Updated price for {product.name} to {product.selling_price} ({source})",
        product,
        before=before,
        after=after,
        metadata={"source": source, "note": note},
        actor=actor,
    )
    return {
        "product_id": product.pk,
        "barcode": product.barcode,
        "selling_price": str(product.selling_price),
        "pack_selling_price": str(product.pack_selling_price) if product.pack_selling_price is not None else "",
        "effective_pack_selling_price": (
            str(product.effective_pack_selling_price)
            if product.effective_pack_selling_price is not None
            else None
        ),
        "units_per_pack": product.units_per_pack,
    }


def _serialize_flag(flag):
    product = flag.product
    return {
        "id": flag.pk,
        "token": flag.token,
        "status": flag.status,
        "cashier": flag.cashier.get_full_name() or flag.cashier.username,
        "cashier_username": flag.cashier.username,
        "product_id": product.pk,
        "barcode": product.barcode,
        "product_name": product.name,
        "variant": product.variant or "",
        "units_per_pack": product.units_per_pack,
        "current_selling_price": str(flag.current_selling_price),
        "current_pack_selling_price": (
            str(flag.current_pack_selling_price) if flag.current_pack_selling_price is not None else ""
        ),
        "suggested_selling_price": (
            str(flag.suggested_selling_price) if flag.suggested_selling_price is not None else ""
        ),
        "suggested_pack_selling_price": (
            str(flag.suggested_pack_selling_price) if flag.suggested_pack_selling_price is not None else ""
        ),
        "suggested_units_per_pack": flag.suggested_units_per_pack,
        "cashier_note": flag.cashier_note,
        "approved_selling_price": (
            str(flag.approved_selling_price) if flag.approved_selling_price is not None else ""
        ),
        "approved_pack_selling_price": (
            str(flag.approved_pack_selling_price) if flag.approved_pack_selling_price is not None else ""
        ),
        "approved_units_per_pack": flag.approved_units_per_pack,
        "selling_price": str(product.selling_price),
        "pack_selling_price": str(product.pack_selling_price) if product.pack_selling_price is not None else "",
        "effective_pack_selling_price": (
            str(product.effective_pack_selling_price)
            if product.effective_pack_selling_price is not None
            else None
        ),
        "approval_method": flag.approval_method,
        "decided_by": (flag.decided_by.get_full_name() or flag.decided_by.username) if flag.decided_by else None,
        "decision_note": flag.decision_note,
        "created_at": flag.created_at.isoformat(),
        "expires_at": flag.expires_at.isoformat(),
    }


@_price_editor_api_required
@require_POST
@transaction.atomic
def api_product_quick_price(request, pk):
    data = _parse_json_or_post(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    product = get_object_or_404(Product.objects.select_for_update(), pk=pk)
    new_unit_price, err = _parse_price(
        data.get("selling_price"), allow_blank=False, allow_zero=False, label="Selling price"
    )
    if err:
        return JsonResponse({"error": err}, status=400)

    update_units_per_pack = False
    new_units_per_pack = product.units_per_pack
    if "units_per_pack" in data:
        parsed_upp, upp_err = _parse_units_per_pack(data.get("units_per_pack"), allow_blank=True)
        if upp_err:
            return JsonResponse({"error": upp_err}, status=400)
        if parsed_upp != product.units_per_pack:
            if not has_access(request.user, "edit_products"):
                return JsonResponse(
                    {"error": "You need 'Edit product details' permission to change units per pack."},
                    status=403,
                )
            update_units_per_pack = True
            new_units_per_pack = parsed_upp

    update_pack = "pack_selling_price" in data
    new_pack_price = None
    if update_pack:
        new_pack_price, pack_err = _parse_price(
            data.get("pack_selling_price"), allow_blank=True, allow_zero=False, label="Pack selling price"
        )
        if pack_err:
            return JsonResponse({"error": pack_err}, status=400)

    note = str(data.get("note", "") or "").strip()[:240]
    updated = _apply_price_update(
        product,
        new_unit_price,
        new_pack_price,
        actor=request.user,
        source="inline_quick_price",
        note=note,
        update_pack=update_pack,
        new_units_per_pack=new_units_per_pack,
        update_units_per_pack=update_units_per_pack,
    )
    return JsonResponse({"ok": True, **updated})


@_cashier_api_required
@require_POST
def api_pos_price_flag_create(request):
    data = _parse_json_or_post(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    barcode = str(data.get("barcode", "") or "").strip()
    if not barcode:
        return JsonResponse({"error": "Product barcode is required."}, status=400)
    product = Product.objects.filter(barcode=barcode, is_active=True).first()
    if not product:
        return JsonResponse({"error": f"Active product not found for barcode '{barcode}'."}, status=404)

    suggested_unit, err = _parse_price(
        data.get("suggested_selling_price"), allow_blank=True, allow_zero=False, label="Suggested price"
    )
    if err:
        return JsonResponse({"error": err}, status=400)

    suggested_pack, pack_err = _parse_price(
        data.get("suggested_pack_selling_price"), allow_blank=True, allow_zero=False, label="Suggested pack price"
    )
    if pack_err:
        return JsonResponse({"error": pack_err}, status=400)

    suggested_upp, upp_err = _parse_units_per_pack(data.get("suggested_units_per_pack"), allow_blank=True)
    if upp_err:
        return JsonResponse({"error": upp_err}, status=400)

    note = str(data.get("note", "") or "").strip()[:240]
    _expire_stale_flags()
    flag = PosPriceFlagRequest.objects.create(
        token=uuid4().hex,
        cashier=request.user,
        product=product,
        current_selling_price=product.selling_price,
        current_pack_selling_price=product.pack_selling_price,
        suggested_selling_price=suggested_unit,
        suggested_pack_selling_price=suggested_pack,
        suggested_units_per_pack=suggested_upp,
        cashier_note=note,
        expires_at=timezone.now() + timedelta(minutes=PRICE_FLAG_TTL_MINUTES),
    )
    log_event(
        AuditLog.ACTION_CREATE,
        f"Flagged price for {product.name} on POS",
        flag,
        metadata={
            "barcode": product.barcode,
            "current_selling_price": str(product.selling_price),
            "suggested_selling_price": str(suggested_unit) if suggested_unit is not None else "",
            "note": note,
            "cashier": request.user.username,
        },
        actor=request.user,
    )
    return JsonResponse(_serialize_flag(flag), status=201)


@_cashier_api_required
@require_GET
def api_pos_price_flag_status(request, token):
    flag = (
        PosPriceFlagRequest.objects.select_related("product", "cashier", "decided_by")
        .filter(token=token)
        .first()
    )
    if not flag:
        return JsonResponse({"error": "Price flag request not found."}, status=404)
    if flag.cashier_id != request.user.pk and not has_access(request.user, "change_selling_price"):
        return JsonResponse({"error": "Access denied."}, status=403)
    if flag.status == PosPriceFlagRequest.STATUS_PENDING and flag.expires_at <= timezone.now():
        flag.status = PosPriceFlagRequest.STATUS_EXPIRED
        flag.save(update_fields=["status"])
    return JsonResponse(_serialize_flag(flag))


@_cashier_api_required
@require_POST
@transaction.atomic
def api_pos_price_flag_cancel(request, token):
    flag = PosPriceFlagRequest.objects.select_for_update().filter(token=token).first()
    if not flag:
        return JsonResponse({"error": "Price flag request not found."}, status=404)
    if flag.cashier_id != request.user.pk and not has_access(request.user, "change_selling_price"):
        return JsonResponse({"error": "Access denied."}, status=403)
    if flag.status == PosPriceFlagRequest.STATUS_PENDING:
        flag.status = PosPriceFlagRequest.STATUS_CANCELLED
        flag.decided_by = request.user
        flag.decided_at = timezone.now()
        flag.save(update_fields=["status", "decided_by", "decided_at"])
        log_event(
            AuditLog.ACTION_UPDATE,
            f"Cancelled POS price flag {flag.token[:8]}",
            flag,
            actor=request.user,
        )
    return JsonResponse({"ok": True, "status": flag.status})


@_cashier_api_required
@require_POST
@transaction.atomic
def api_pos_price_flag_pin(request, token):
    flag = (
        PosPriceFlagRequest.objects.select_for_update()
        .select_related("product", "cashier")
        .filter(token=token)
        .first()
    )
    if not flag:
        return JsonResponse({"error": "Price flag request not found."}, status=404)
    if flag.cashier_id != request.user.pk and not has_access(request.user, "change_selling_price"):
        return JsonResponse({"error": "Access denied."}, status=403)
    if flag.status != PosPriceFlagRequest.STATUS_PENDING:
        return JsonResponse({"error": f"This request is already {flag.status}."}, status=409)
    if flag.expires_at <= timezone.now():
        flag.status = PosPriceFlagRequest.STATUS_EXPIRED
        flag.save(update_fields=["status"])
        return JsonResponse({"error": "This price flag request has expired."}, status=409)

    data = _parse_json_or_post(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    raw_pin = str(data.get("pin", "") or "").strip()
    raw_approver_id = data.get("approver_id")
    if not raw_pin:
        return JsonResponse({"error": "Enter the manager approval PIN."}, status=400)

    if raw_approver_id not in (None, ""):
        try:
            approver = User.objects.select_related("profile").filter(pk=int(raw_approver_id), is_active=True).first()
        except (TypeError, ValueError):
            return JsonResponse({"error": "Select a valid manager."}, status=400)
    else:
        candidates = price_approvers_with_pin()
        if len(candidates) == 1:
            approver = candidates[0]
        else:
            return JsonResponse({"error": "Select the approving manager."}, status=400)

    if not approver or not has_access(approver, "change_selling_price"):
        return JsonResponse({"error": "Selected account cannot change selling prices."}, status=403)

    profile, _ = UserProfile.objects.get_or_create(user=approver)
    if not profile.has_approval_pin:
        return JsonResponse({"error": "Selected manager has not set an approval PIN yet."}, status=400)

    fail_key = f"pos_price_pin_fail:{_client_ip(request)}:{approver.pk}"
    attempts = int(cache.get(fail_key, 0) or 0)
    if attempts >= PIN_MAX_ATTEMPTS:
        return JsonResponse(
            {"error": "Too many incorrect PIN attempts. Wait 5 minutes or update from the manager's device."},
            status=429,
        )

    if not profile.check_approval_pin(raw_pin):
        cache.set(fail_key, attempts + 1, timeout=PIN_LOCKOUT_SECONDS)
        remaining = max(0, PIN_MAX_ATTEMPTS - (attempts + 1))
        log_event(
            AuditLog.ACTION_UPDATE,
            f"Failed PIN attempt for POS price flag {flag.token[:8]}",
            flag,
            metadata={"approver": approver.username, "cashier": flag.cashier.username, "remaining": remaining},
            actor=request.user,
        )
        msg = (
            f"Incorrect PIN. {remaining} attempt(s) remaining."
            if remaining
            else "Too many incorrect PIN attempts. Locked for 5 minutes."
        )
        return JsonResponse({"error": msg}, status=403 if remaining else 429)

    new_unit_price, err = _parse_price(
        data.get("selling_price"), allow_blank=False, allow_zero=False, label="Selling price"
    )
    if err:
        return JsonResponse({"error": err}, status=400)

    product = Product.objects.select_for_update().get(pk=flag.product_id)
    update_units_per_pack = False
    new_units_per_pack = product.units_per_pack
    if "units_per_pack" in data:
        parsed_upp, upp_err = _parse_units_per_pack(data.get("units_per_pack"), allow_blank=True)
        if upp_err:
            return JsonResponse({"error": upp_err}, status=400)
        if parsed_upp != product.units_per_pack:
            if not has_access(approver, "edit_products"):
                return JsonResponse(
                    {"error": "Selected manager needs 'Edit product details' permission to change units per pack."},
                    status=403,
                )
            update_units_per_pack = True
            new_units_per_pack = parsed_upp

    update_pack = "pack_selling_price" in data
    new_pack_price = None
    if update_pack:
        new_pack_price, pack_err = _parse_price(
            data.get("pack_selling_price"), allow_blank=True, allow_zero=False, label="Pack selling price"
        )
        if pack_err:
            return JsonResponse({"error": pack_err}, status=400)

    cache.delete(fail_key)
    _apply_price_update(
        product,
        new_unit_price,
        new_pack_price,
        actor=approver,
        source="pos_price_flag_pin",
        note=flag.cashier_note,
        update_pack=update_pack,
        new_units_per_pack=new_units_per_pack,
        update_units_per_pack=update_units_per_pack,
    )
    flag.status = PosPriceFlagRequest.STATUS_APPROVED
    flag.approved_selling_price = product.selling_price
    flag.approved_pack_selling_price = product.pack_selling_price
    flag.approved_units_per_pack = product.units_per_pack
    flag.approval_method = "pin"
    flag.decided_by = approver
    flag.decided_at = timezone.now()
    flag.decision_note = "Updated on till with manager PIN"
    flag.save(update_fields=[
        "status", "approved_selling_price", "approved_pack_selling_price",
        "approved_units_per_pack", "approval_method", "decided_by", "decided_at", "decision_note",
    ])
    flag.product = product
    return JsonResponse({"ok": True, **_serialize_flag(flag)})


@_price_editor_api_required
@require_GET
def api_pos_price_flag_pending(request):
    _expire_stale_flags()
    pending = (
        PosPriceFlagRequest.objects.select_related("product", "cashier", "decided_by")
        .filter(status=PosPriceFlagRequest.STATUS_PENDING)
        .order_by("created_at")[:10]
    )
    return JsonResponse({"requests": [_serialize_flag(flag) for flag in pending]})


@_price_editor_api_required
@require_POST
@transaction.atomic
def api_pos_price_flag_decide(request, token):
    flag = (
        PosPriceFlagRequest.objects.select_for_update()
        .select_related("product", "cashier")
        .filter(token=token)
        .first()
    )
    if not flag:
        return JsonResponse({"error": "Price flag request not found."}, status=404)
    if flag.status != PosPriceFlagRequest.STATUS_PENDING:
        return JsonResponse({"error": f"This request is already {flag.status}."}, status=409)
    if flag.expires_at <= timezone.now():
        flag.status = PosPriceFlagRequest.STATUS_EXPIRED
        flag.save(update_fields=["status"])
        return JsonResponse({"error": "This price flag request has expired."}, status=409)

    data = _parse_json_or_post(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    decision = str(data.get("decision", "") or "").strip().lower()
    note = str(data.get("note", "") or "").strip()[:240]
    if decision not in {"approve", "reject"}:
        return JsonResponse({"error": "Decision must be 'approve' or 'reject'."}, status=400)

    if decision == "reject":
        flag.status = PosPriceFlagRequest.STATUS_REJECTED
        flag.approval_method = "remote"
        flag.decided_by = request.user
        flag.decided_at = timezone.now()
        flag.decision_note = note
        flag.save(update_fields=["status", "approval_method", "decided_by", "decided_at", "decision_note"])
        log_event(
            AuditLog.ACTION_UPDATE,
            f"Rejected POS price flag {flag.token[:8]} for {flag.product.name}",
            flag,
            metadata={"method": "remote", "cashier": flag.cashier.username, "note": note},
            actor=request.user,
        )
        return JsonResponse({"ok": True, **_serialize_flag(flag)})

    new_unit_price, err = _parse_price(
        data.get("selling_price"), allow_blank=False, allow_zero=False, label="Selling price"
    )
    if err:
        return JsonResponse({"error": err}, status=400)

    product = Product.objects.select_for_update().get(pk=flag.product_id)
    update_units_per_pack = False
    new_units_per_pack = product.units_per_pack
    if "units_per_pack" in data:
        parsed_upp, upp_err = _parse_units_per_pack(data.get("units_per_pack"), allow_blank=True)
        if upp_err:
            return JsonResponse({"error": upp_err}, status=400)
        if parsed_upp != product.units_per_pack:
            if not has_access(request.user, "edit_products"):
                return JsonResponse(
                    {"error": "You need 'Edit product details' permission to change units per pack."},
                    status=403,
                )
            update_units_per_pack = True
            new_units_per_pack = parsed_upp

    update_pack = "pack_selling_price" in data
    new_pack_price = None
    if update_pack:
        new_pack_price, pack_err = _parse_price(
            data.get("pack_selling_price"), allow_blank=True, allow_zero=False, label="Pack selling price"
        )
        if pack_err:
            return JsonResponse({"error": pack_err}, status=400)

    _apply_price_update(
        product,
        new_unit_price,
        new_pack_price,
        actor=request.user,
        source="pos_price_flag_remote",
        note=note or flag.cashier_note,
        update_pack=update_pack,
        new_units_per_pack=new_units_per_pack,
        update_units_per_pack=update_units_per_pack,
    )
    flag.status = PosPriceFlagRequest.STATUS_APPROVED
    flag.approved_selling_price = product.selling_price
    flag.approved_pack_selling_price = product.pack_selling_price
    flag.approved_units_per_pack = product.units_per_pack
    flag.approval_method = "remote"
    flag.decided_by = request.user
    flag.decided_at = timezone.now()
    flag.decision_note = note
    flag.save(update_fields=[
        "status", "approved_selling_price", "approved_pack_selling_price",
        "approved_units_per_pack", "approval_method", "decided_by", "decided_at", "decision_note",
    ])
    flag.product = product
    return JsonResponse({"ok": True, **_serialize_flag(flag)})
