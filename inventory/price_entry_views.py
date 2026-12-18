"""Dedicated price-entry flow: one product at a time, saved as each one is finished.

Products created during stocktake/receiving often have no selling price yet. This
page walks through them like a quiz: show the product, take a unit price (and an
optional pack price), save, move to the next. Every save goes through
``Product.save()`` so the audit trail records it as an edit by the signed-in user.
"""
from decimal import Decimal, InvalidOperation

from datetime import timedelta

from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from functools import wraps

from .access_control import has_access, permission_required
from .models import AuditLog, PriceEntryClaim, Product, StockReceipt, StockReceiptLine
from .stocktake_models import StocktakeCount, StocktakeSession
from .pricing_gate import OPEN_RECEIPT_STATUSES, OPEN_STOCKTAKE_STATUSES, pending_unpriced_products, unpriced

BATCH_SIZE = 10
CLAIM_MINUTES = 20
HISTORY_LIMIT = 15
PRICE_FIELDS = {"selling_price", "pack_selling_price", "units_per_pack"}
MAX_PRICE = Decimal("9999999999.99")


def api_permission_required(codename):
    """Like permission_required, but answers JSON errors instead of redirecting."""
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return JsonResponse({"error": "Please log in again."}, status=401)
            if not has_access(request.user, codename):
                return JsonResponse({"error": "Your account cannot change prices."}, status=403)
            return view(request, *args, **kwargs)
        return wrapped
    return decorator


def _recorded_pack_size(product):
    """Pack size on the product, else the latest one recorded during stocktake or receiving."""
    if product.units_per_pack:
        return product.units_per_pack
    count = (StocktakeCount.objects.filter(product=product, units_per_pack_snapshot__gte=2)
             .order_by("-id").values_list("units_per_pack_snapshot", flat=True).first())
    if count:
        return count
    return (StockReceiptLine.objects.filter(product=product, units_per_pack_snapshot__gte=2)
            .order_by("-id").values_list("units_per_pack_snapshot", flat=True).first())


def _serialize(product, user):
    data = {
        "id": product.pk,
        "name": product.name,
        "variant": product.variant,
        "barcode": "" if product.barcode.startswith("MANUAL-") else product.barcode,
        "category": product.category.name if product.category_id else "",
        "selling_price": str(product.selling_price) if product.selling_price else "",
        "units_per_pack": _recorded_pack_size(product) or "",
        "pack_selling_price": str(product.pack_selling_price) if product.pack_selling_price is not None else "",
        "priced": bool(product.selling_price),
    }
    if has_access(user, "view_stock"):
        data["stock"] = product.stock_on_hand
    if has_access(user, "view_cost_price") or has_access(user, "change_cost_price"):
        data["cost_price"] = str(product.cost_price)
    return data


def _history(limit=HISTORY_LIMIT):
    rows = []
    logs = AuditLog.objects.filter(object_type="inventory.product", action=AuditLog.ACTION_UPDATE).order_by("-id")[:300]
    for log in logs:
        changes = (log.metadata or {}).get("changes", {})
        if not PRICE_FIELDS & set(changes):
            continue
        after = log.after or {}
        rows.append({
            "product_id": int(log.object_id) if log.object_id.isdigit() else None,
            "label": log.object_label.rsplit(" (", 1)[0],
            "selling_price": after.get("selling_price"),
            "pack_selling_price": after.get("pack_selling_price"),
            "units_per_pack": after.get("units_per_pack"),
            "by": log.actor_name or "System",
            "at": timezone.localtime(log.created_at).strftime("%d %b %H:%M"),
        })
        if len(rows) >= limit:
            break
    return rows


def _session_key(request):
    if not request.session.session_key:
        request.session.save()
    return request.session.session_key


def _missing_queryset(scope):
    base = Product.objects.filter(is_active=True)
    if scope == "all":
        return unpriced(base)
    return base.filter(pk__in=pending_unpriced_products().values("pk"), selling_price=0)


def claim_batch(request, scope, exclude_ids=(), size=BATCH_SIZE):
    """Hand this browser session the next unpriced products nobody else is working on."""
    key = _session_key(request)
    now = timezone.now()
    expires = now + timedelta(minutes=CLAIM_MINUTES)
    PriceEntryClaim.objects.filter(expires_at__lt=now).delete()
    others = PriceEntryClaim.objects.exclude(session_key=key).values("product_id")
    candidates = _missing_queryset(scope).exclude(pk__in=others).exclude(pk__in=list(exclude_ids)).order_by("id")
    # Products this session already holds come first so a reload resumes the same ones.
    mine = list(PriceEntryClaim.objects.filter(session_key=key).values_list("product_id", flat=True))
    held = list(candidates.filter(pk__in=mine)[:size])
    chosen = held + list(candidates.exclude(pk__in=mine)[: max(0, size - len(held))])
    claimed = []
    for product in chosen:
        try:
            with transaction.atomic():
                if product.pk in mine:
                    PriceEntryClaim.objects.filter(product=product).update(expires_at=expires, user=request.user)
                else:
                    PriceEntryClaim.objects.create(product=product, user=request.user, session_key=key, expires_at=expires)
            claimed.append(product.pk)
        except IntegrityError:
            continue  # another phone claimed it a moment ago
    if not claimed:
        return []
    products = Product.objects.filter(pk__in=claimed).select_related("category").with_stock().order_by("id")
    return [_serialize(p, request.user) for p in products]


def _pending_return_target(user):
    can_view_all_stocktakes = any(
        has_access(user, codename)
        for codename in (
            "view_all_stocktake_zones",
            "create_stocktakes",
            "assign_stocktake_teams",
            "start_stocktakes",
            "review_stocktake_counts",
            "apply_stocktakes",
        )
    )
    sessions = (
        StocktakeSession.objects.filter(status__in=OPEN_STOCKTAKE_STATUSES, counts__isnull=False)
        .distinct()
        .order_by("-created_at")
    )
    if not can_view_all_stocktakes:
        if has_access(user, "view_assigned_stocktakes"):
            sessions = sessions.filter(zones__assigned_users__pk=user.pk)
        else:
            sessions = StocktakeSession.objects.none()
    session = sessions.first()
    if session:
        return reverse("stocktake_detail", args=[session.pk]), f"Back to stocktake: {session.name}"

    if has_access(user, "receive_stock"):
        receipt = (
            StockReceipt.objects.filter(status__in=OPEN_RECEIPT_STATUSES, lines__isnull=False)
            .distinct()
            .order_by("-created_at")
            .first()
        )
        if receipt:
            return reverse("stock_receipt_detail", args=[receipt.pk]), f"Back to receipt: {receipt.reference}"
    return "", ""


@permission_required("change_selling_price")
def price_entry(request):
    base = Product.objects.filter(is_active=True)
    scope = "all" if request.GET.get("scope") == "all" else "pending"
    pending = pending_unpriced_products()
    return_url, return_label = _pending_return_target(request.user)
    # Default: only stock waiting for approval. ?scope=all adds every other unpriced product.
    return render(request, "inventory/price_entry.html", {
        "queue": claim_batch(request, scope),
        "history": _history(),
        "total_missing": _missing_queryset(scope).count(),
        "scope": scope,
        "other_unpriced": unpriced(base).exclude(pk__in=pending.values("pk")).count(),
        "return_url": return_url,
        "return_label": return_label,
    })


@api_permission_required("change_selling_price")
@require_GET
def price_entry_next(request):
    scope = "all" if request.GET.get("scope") == "all" else "pending"
    exclude = [int(x) for x in request.GET.get("exclude", "").split(",") if x.isdigit()]
    return JsonResponse({"items": claim_batch(request, scope, exclude), "remaining": _missing_queryset(scope).count()})


def _last_price_change(product_id):
    for row in _history(limit=300):
        if row["product_id"] == product_id:
            return row
    return None


@api_permission_required("change_selling_price")
@require_GET
def price_entry_search(request):
    query = request.GET.get("q", "").strip()
    if len(query) < 2:
        return JsonResponse({"results": []})
    products = (
        Product.objects.filter(is_active=True).select_related("category")
        .filter(Q(name__icontains=query) | Q(barcode__icontains=query) | Q(variant__icontains=query))
        .with_stock().order_by("name")[:15]
    )
    return JsonResponse({"results": [_serialize(p, request.user) for p in products]})


def _parse_price(raw, label):
    raw = str(raw or "").strip()
    if not raw:
        return None, None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None, f"{label} must be a number."
    if not value.is_finite() or value < 0 or value > MAX_PRICE:
        return None, f"{label} is out of range."
    return value.quantize(Decimal("0.01")), None


@api_permission_required("change_selling_price")
@require_POST
def price_entry_save(request):
    unit, error = _parse_price(request.POST.get("selling_price"), "Unit price")
    if not error and (unit is None or unit <= 0):
        error = "Enter a unit price greater than zero."
    pack = None
    if not error:
        pack, error = _parse_price(request.POST.get("pack_selling_price"), "Pack price")
    units_per_pack = None
    if not error:
        raw_units = str(request.POST.get("units_per_pack", "")).strip()
        if raw_units:
            if not raw_units.isdigit() or int(raw_units) < 2 or int(raw_units) > 100000:
                error = "Units per pack must be a whole number of 2 or more."
            else:
                units_per_pack = int(raw_units)
    if not error and pack is not None and pack > 0 and not units_per_pack:
        # Allow it only if the product already has a pack size recorded.
        existing = Product.objects.filter(pk=request.POST.get("product_id") or 0).values_list("units_per_pack", flat=True).first()
        if not existing:
            error = "Enter how many units are in a pack to set a pack price."
    if error:
        return JsonResponse({"error": error}, status=400)
    if pack is not None and pack == 0:
        pack = None

    with transaction.atomic():
        product = Product.objects.select_for_update().filter(pk=request.POST.get("product_id") or 0).first()
        if product is None:
            return JsonResponse({"error": "That product no longer exists."}, status=404)
        seen = request.POST.get("seen_price")
        if seen is not None and request.POST.get("confirm") != "1":
            try:
                seen_value = Decimal(seen or "0").quantize(Decimal("0.01"))
            except InvalidOperation:
                seen_value = Decimal("0.00")
            if product.selling_price != seen_value:
                last = _last_price_change(product.pk) or {}
                fresh = Product.objects.select_related("category").with_stock().get(pk=product.pk)
                return JsonResponse({
                    "conflict": True,
                    "product": _serialize(fresh, request.user),
                    "by": last.get("by", "someone else"),
                    "at": last.get("at", ""),
                }, status=409)
        product.selling_price = unit
        if units_per_pack:
            product.units_per_pack = units_per_pack
        product.pack_selling_price = pack if product.units_per_pack else None
        product.save()
        PriceEntryClaim.objects.filter(product=product).delete()

    product = Product.objects.select_related("category").with_stock().get(pk=product.pk)
    history = _history(limit=1)
    return JsonResponse({
        "product": _serialize(product, request.user),
        "history": history[0] if history else None,
        "remaining": _missing_queryset("all" if request.POST.get("scope") == "all" else "pending").count(),
    })


def _price_flags(product):
    flags = []
    if product.selling_price == 0:
        flags.append(("danger", "Needs unit price"))
    upp = product.units_per_pack
    if upp and upp >= 2:
        if product.pack_selling_price is not None:
            if product.pack_selling_price < product.selling_price or product.pack_selling_price < (
                product.selling_price * Decimal(upp) * Decimal("0.70")
            ):
                flags.append(("danger", "Pack price too low"))
        elif product.selling_price > 0 and (product.selling_price * Decimal(upp)) >= Decimal("15000"):
            flags.append(("warn", "Verify unit vs pack price"))
    return flags


@permission_required("change_selling_price")
def price_review(request):
    filter_name = request.GET.get("filter", "check").strip().lower()
    if filter_name not in {"check", "packs", "recent", "all"}:
        filter_name = "check"
    q = request.GET.get("q", "").strip()

    base = Product.objects.filter(is_active=True).select_related("category").with_stock()
    if q:
        base = base.filter(Q(name__icontains=q) | Q(barcode__icontains=q) | Q(variant__icontains=q))

    flagged_q = (
        Q(selling_price=0)
        | (
            Q(units_per_pack__gte=2, pack_selling_price__isnull=False)
            & (
                Q(pack_selling_price__lt=F("selling_price"))
                | Q(pack_selling_price__lt=F("selling_price") * F("units_per_pack") * Decimal("0.70"))
            )
        )
        | Q(
            units_per_pack__gte=2,
            pack_selling_price__isnull=True,
            selling_price__gt=0,
        ) & Q(selling_price__gte=Decimal("15000") / F("units_per_pack"))
    )

    counts = {
        "check": base.filter(flagged_q).count(),
        "packs": base.filter(units_per_pack__gte=2).count(),
        "recent": base.count(),
        "all": base.count(),
    }

    if filter_name == "check":
        qs = base.filter(flagged_q).order_by("selling_price", "name")
    elif filter_name == "packs":
        qs = base.filter(units_per_pack__gte=2).order_by("name")
    elif filter_name == "recent":
        qs = base.order_by("-updated_at", "name")
    else:
        qs = base.order_by("name")

    page_obj = Paginator(qs, 50).get_page(request.GET.get("page"))
    rows = []
    for p in page_obj:
        rows.append({
            "product": p,
            "flags": _price_flags(p),
            "default_pack_price": (p.selling_price * p.units_per_pack) if (p.units_per_pack and p.selling_price > 0) else None,
        })

    return render(request, "inventory/price_review.html", {
        "page_obj": page_obj,
        "rows": rows,
        "filter_name": filter_name,
        "q": q,
        "counts": counts,
    })
