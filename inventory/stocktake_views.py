from collections import defaultdict
from .pricing_gate import price_block_message, unpriced_in_session
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .access_control import has_access
from .audit_signals import log_event
from .models import AuditLog, Category, Product, StockMovement, UserProfile
from .stocktake_models import StocktakeCount, StocktakeEvent, StocktakeSession, StocktakeZone
from .views import role_required


def _event(session, actor, event, message, metadata=None):
    StocktakeEvent.objects.create(
        session=session,
        actor=actor,
        event=event,
        message=message,
        metadata=metadata or {},
    )
    log_event(
        AuditLog.ACTION_UPDATE,
        message,
        instance=session,
        metadata={"stocktake_event": event, **(metadata or {})},
        actor=actor,
    )


def _can_access_zone(user, zone):
    return user.role == UserProfile.ROLE_ADMIN or zone.assigned_users.filter(pk=user.pk).exists()


MAX_STOCKTAKE_QUANTITY = 9999
MAX_UNITS_PER_PACK = 1000
STOCKTAKE_QUANTITY_FIELDS = (
    "good_quantity",
    "damaged_quantity",
    "expired_quantity",
    "reserved_quantity",
)


def _parse_stocktake_quantities(post_data):
    values = {}
    for key in STOCKTAKE_QUANTITY_FIELDS:
        raw = str(post_data.get(key, 0) or 0).strip()
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None, "Stock quantities must be whole numbers."

        if value < 0:
            return None, "Stock quantities cannot be negative."

        if value > MAX_STOCKTAKE_QUANTITY:
            return None, (
                f"Quantity {value} is too large for a stocktake count and looks like a barcode scan. "
                f"Nothing was saved. Keep quantities at {MAX_STOCKTAKE_QUANTITY:,} or below and scan the next product in the barcode field."
            )
        values[key] = value

    return values, None


def _resolve_units_per_pack(post_data, current_value=None):
    raw = str(post_data.get("units_per_pack", "") or "").strip()
    mode = (post_data.get("count_entry_mode") or "units").strip().lower()
    clear_requested = str(post_data.get("clear_units_per_pack", "") or "").strip() == "1"
    if clear_requested or (not raw and mode == "units" and "units_per_pack" in post_data):
        return None, current_value is not None, None
    if not raw:
        if current_value is not None and current_value > MAX_UNITS_PER_PACK and mode == "packs":
            return None, False, (
                f"Saved pack size ({current_value}) looks like a barcode scan. "
                f"Enter a pack size between 2 and {MAX_UNITS_PER_PACK:,}, or switch to Single units."
            )
        return current_value, False, None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, False, "Units per pack must be a whole number."
    if value < 2:
        return None, False, "Units per pack must be at least 2."
    if value > MAX_UNITS_PER_PACK:
        return None, False, (
            f"Units per pack ({value}) is too large and looks like a barcode scan. "
            f"Enter a pack size between 2 and {MAX_UNITS_PER_PACK:,}, or switch to Single units."
        )
    return value, value != current_value, None


def _parse_stocktake_entry(post_data, units_per_pack=None):
    values, error = _parse_stocktake_quantities(post_data)
    if error:
        return None, None, error

    mode = (post_data.get("count_entry_mode") or "units").strip().lower()
    if mode not in {"units", "packs"}:
        return None, None, "Choose either Total units or Packs + loose units."

    entry = {
        "count_entry_mode": mode,
        "pack_count_entered": None,
        "loose_units_entered": None,
        "units_per_pack_snapshot": None,
    }
    if mode == "units":
        # Default stocktake form has no dropdown: when a product has no pack size,
        # its loose-unit input is the entire sellable count.
        if "loose_units" in post_data:
            try:
                pack_count = int(str(post_data.get("pack_count", 0) or 0).strip())
                loose_units = int(str(post_data.get("loose_units", 0) or 0).strip())
            except (TypeError, ValueError):
                return None, None, "Full packs and loose units must be whole numbers."
            if pack_count != 0:
                return None, None, "Enter units in one full pack before counting any full packs."
            if loose_units < 0 or loose_units > MAX_STOCKTAKE_QUANTITY:
                return None, None, "Loose units must be between 0 and 9,999."
            values["good_quantity"] = loose_units
        return values, entry, None

    if not units_per_pack or units_per_pack < 2:
        return None, None, "Enter how many units are in one full pack."

    try:
        pack_count = int(str(post_data.get("pack_count", 0) or 0).strip())
        loose_units = int(str(post_data.get("loose_units", 0) or 0).strip())
    except (TypeError, ValueError):
        return None, None, "Full packs and loose units must be whole numbers."

    if pack_count < 0 or loose_units < 0:
        return None, None, "Full packs and loose units cannot be negative."
    # A partially opened package can leave more than one pack's worth of
    # genuinely loose pieces. Do not fabricate sealed/full packs by normalizing.
    total = (pack_count * units_per_pack) + loose_units
    if total > MAX_STOCKTAKE_QUANTITY:
        return None, None, (
            f"Calculated stock quantity {total} exceeds the current stocktake safety limit of "
            f"{MAX_STOCKTAKE_QUANTITY:,} units."
        )

    values["good_quantity"] = total
    entry.update({
        "pack_count_entered": pack_count,
        "loose_units_entered": loose_units,
        "units_per_pack_snapshot": units_per_pack,
    })
    return values, entry, None


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
def stocktake_list(request):
    sessions = StocktakeSession.objects.annotate(
        zone_count=Count("zones", distinct=True),
        count_count=Count("counts", distinct=True),
    )
    if request.user.role != UserProfile.ROLE_ADMIN:
        sessions = sessions.filter(zones__assigned_users=request.user).distinct()
    return render(request, "inventory/stocktake_list.html", {"sessions": sessions})


@role_required([UserProfile.ROLE_ADMIN])
def stocktake_create(request):
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        zones = [z.strip() for z in request.POST.get("zones", "").splitlines() if z.strip()]
        if not name or not zones:
            messages.error(request, "Enter a session name and at least one zone, one per line.")
        else:
            session = StocktakeSession.objects.create(
                name=name,
                notes=request.POST.get("notes", "").strip(),
                blind_count=request.POST.get("blind_count") == "on",
                created_by=request.user,
            )
            for zone_name in dict.fromkeys(zones):
                StocktakeZone.objects.create(session=session, name=zone_name)
            _event(session, request.user, "created", f"Opening stocktake '{session.name}' created.")
            messages.success(request, "Stocktake created. Assign staff to zones before counting.")
            return redirect("stocktake_detail", session_id=session.pk)
    return render(request, "inventory/stocktake_create.html")


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
def _stocktake_detail_context(request, session, zones, staff):
    product_totals = (
        session.counts.values("product_id", "product__name", "product__barcode")
        .annotate(
            entered=Sum("good_quantity"),
            approved=Sum("approved_good_quantity"),
            damaged=Sum("damaged_quantity"),
            expired=Sum("expired_quantity"),
        )
        .order_by("product__name")
    )
    all_counts = list(session.counts.select_related("product"))
    total_entered_units = sum(c.good_quantity for c in all_counts)
    session_estimated_value = sum(
        (
            c.product.valuation_for_quantity(
                c.approved_good_quantity if c.status == StocktakeCount.STATUS_APPROVED else c.good_quantity
            )
            for c in all_counts
        ),
        Decimal("0.00"),
    )

    review_filter = request.GET.get("filter", "all").strip().lower()
    if review_filter not in {"all", "unapproved", "unpriced", "recount", "zero", "high", "approved"}:
        review_filter = "all"
    review_q = request.GET.get("q", "").strip()

    base_counts = session.counts.select_related("product", "zone", "counted_by").order_by("zone__name", "product__name")
    filter_counts = {
        "all": base_counts.count(),
        "unapproved": base_counts.exclude(status=StocktakeCount.STATUS_APPROVED).count(),
        "unpriced": base_counts.filter(product__selling_price=0).count(),
        "recount": base_counts.filter(status=StocktakeCount.STATUS_RECOUNT).count(),
        "zero": base_counts.filter(good_quantity=0).count(),
        "high": base_counts.filter(good_quantity__gte=100).count(),
        "approved": base_counts.filter(status=StocktakeCount.STATUS_APPROVED).count(),
    }

    review_qs = base_counts
    if review_filter == "unapproved":
        review_qs = review_qs.exclude(status=StocktakeCount.STATUS_APPROVED)
    elif review_filter == "unpriced":
        review_qs = review_qs.filter(product__selling_price=0)
    elif review_filter == "recount":
        review_qs = review_qs.filter(status=StocktakeCount.STATUS_RECOUNT)
    elif review_filter == "zero":
        review_qs = review_qs.filter(good_quantity=0)
    elif review_filter == "high":
        review_qs = review_qs.filter(good_quantity__gte=100)
    elif review_filter == "approved":
        review_qs = review_qs.filter(status=StocktakeCount.STATUS_APPROVED)

    if review_q:
        review_qs = review_qs.filter(
            Q(product__name__icontains=review_q)
            | Q(product__barcode__icontains=review_q)
            | Q(product__variant__icontains=review_q)
            | Q(zone__name__icontains=review_q)
            | Q(counted_by__username__icontains=review_q)
        )

    review_page = Paginator(review_qs, 100).get_page(request.GET.get("page"))

    from .stocktake_issues import analyze_session_issues
    issue_summary = (
        analyze_session_issues(session)
        if session.status in {StocktakeSession.STATUS_COUNTING, StocktakeSession.STATUS_REVIEW}
        else {"total_issues": 0, "flagged_count": 0}
    )

    approved_ready_count = session.counts.filter(
        status=StocktakeCount.STATUS_APPROVED, product__selling_price__gt=0
    ).count()
    unresolved_count = filter_counts["all"] - approved_ready_count

    return {
        "session": session,
        "zones": zones,
        "incomplete_zone_count": session.zones.filter(is_complete=False).count(),
        "product_totals": product_totals[:100],
        "product_totals_total": product_totals.count(),
        "staff": staff,
        "recount_count": filter_counts["recount"],
        "unapproved_count": filter_counts["unapproved"],
        "unpriced_products": unpriced_in_session(session),
        "issue_count": issue_summary["total_issues"],
        "flagged_issue_count": issue_summary["flagged_count"],
        "approved_ready_count": approved_ready_count,
        "unresolved_count": unresolved_count,
        "approvable_priced_count": session.counts.filter(
            status=StocktakeCount.STATUS_COUNTED, product__selling_price__gt=0
        ).count(),
        "total_entered_units": total_entered_units,
        "session_estimated_value": session_estimated_value,
        "review_page": review_page,
        "review_filter": review_filter,
        "review_q": review_q,
        "filter_counts": filter_counts,
        "can_change_selling_price": has_access(request.user, "change_selling_price"),
        "can_start": has_access(request.user, "start_stocktakes"),
        "can_assign": has_access(request.user, "assign_stocktake_teams"),
        "can_submit_review": has_access(request.user, "review_stocktake_counts"),
        "can_review": (
            has_access(request.user, "review_stocktake_counts")
            or has_access(request.user, "approve_stocktake_counts")
        ),
        "can_apply": has_access(request.user, "apply_stocktakes"),
        "can_cancel": (
            has_access(request.user, "apply_stocktakes")
            or has_access(request.user, "cancel_stocktakes")
        ),
        "can_view_valuation": has_access(request.user, "view_stock_valuation"),
    }


def stocktake_detail(request, session_id):
    session = get_object_or_404(StocktakeSession, pk=session_id)
    if request.user.role != UserProfile.ROLE_ADMIN and not session.zones.filter(assigned_users=request.user).exists():
        messages.error(request, "You are not assigned to this stocktake.")
        return redirect("stocktake_list")

    zones = session.zones.prefetch_related("assigned_users").annotate(item_count=Count("counts"))
    if request.user.role != UserProfile.ROLE_ADMIN:
        zones = zones.filter(assigned_users=request.user)

    staff = User.objects.filter(
        profile__role__in=[UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK],
        is_active=True,
    ).order_by("username")
    return render(
        request,
        "inventory/stocktake_detail.html",
        _stocktake_detail_context(request, session, zones, staff),
    )


@role_required([UserProfile.ROLE_ADMIN])
@require_POST
def stocktake_assign_zone(request, zone_id):
    zone = get_object_or_404(StocktakeZone, pk=zone_id)
    user_ids = request.POST.getlist("users")
    zone.assigned_users.set(User.objects.filter(pk__in=user_ids, is_active=True))
    _event(zone.session, request.user, "zone_assigned", f"Team assignment updated for zone '{zone.name}'.", {"zone_id": zone.pk, "user_ids": user_ids})
    messages.success(request, f"Assigned staff updated for {zone.name}.")
    return redirect("stocktake_detail", session_id=zone.session_id)


@role_required([UserProfile.ROLE_ADMIN])
@require_POST
def stocktake_start(request, session_id):
    session = get_object_or_404(StocktakeSession, pk=session_id, status=StocktakeSession.STATUS_DRAFT)
    if session.zones.filter(assigned_users=None).exists():
        messages.error(request, "Assign at least one staff member to every zone before starting.")
        return redirect("stocktake_detail", session_id=session.pk)
    session.status = StocktakeSession.STATUS_COUNTING
    session.started_at = timezone.now()
    session.save(update_fields=["status", "started_at"])
    _event(session, request.user, "started", f"Opening stocktake '{session.name}' started.")
    return redirect("stocktake_detail", session_id=session.pk)


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
def stocktake_count_zone(request, zone_id):
    zone = get_object_or_404(StocktakeZone.objects.select_related("session"), pk=zone_id)
    if not _can_access_zone(request.user, zone):
        messages.error(request, "You are not assigned to this zone.")
        return redirect("stocktake_list")
    if not zone.session.can_count or zone.is_complete:
        messages.error(request, "This zone is not open for counting.")
        return redirect("stocktake_detail", session_id=zone.session_id)

    recent = zone.counts.select_related("product", "product__category", "counted_by").order_by("-counted_at")
    query = request.GET.get("q", "").strip()
    if query:
        recent = recent.filter(
            Q(product__name__icontains=query)
            | Q(product__barcode__icontains=query)
            | Q(product__variant__icontains=query)
            | Q(product__category__name__icontains=query)
            | Q(counted_by__username__icontains=query)
        )
    removed_counts = (
        zone.removed_counts.filter(restored_at__isnull=True)
        .select_related("product", "removed_by").order_by("-removed_at")[:30]
    )
    return render(
        request,
        "inventory/stocktake_count.html",
        {"zone": zone, "session": zone.session, "recent": recent,
         "removed_counts": removed_counts, "count_search_query": query},
    )


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
@require_POST
@transaction.atomic
def stocktake_save_count(request, zone_id):
    zone = get_object_or_404(StocktakeZone.objects.select_related("session"), pk=zone_id)
    if not _can_access_zone(request.user, zone) or not zone.session.can_count or zone.is_complete:
        return JsonResponse({"error": "This zone is not available for counting."}, status=403)

    barcode = request.POST.get("barcode", "").strip()
    product = Product.objects.filter(barcode=barcode, is_active=True).first()
    if not product:
        return JsonResponse({"unknown": True, "barcode": barcode}, status=404)

    # Count creation is deliberately create-only. Editing an existing count must
    # use the explicit edit-record endpoint; never silently overwrite on a rescan.
    existing = StocktakeCount.objects.filter(session=zone.session, zone=zone, product=product).first()
    if existing:
        return JsonResponse({
            "error": "Already counted in this zone. Choose Edit existing count to make a correction.",
            "already_counted": True,
            "count_id": existing.pk,
            "good_quantity": existing.good_quantity,
        }, status=409)

    elsewhere = list(
        StocktakeCount.objects.filter(session=zone.session, product=product)
        .exclude(zone=zone)
        .select_related("zone")
        .values("zone__name", "good_quantity")[:20]
    )
    if elsewhere and request.POST.get("confirm_other_zone") != "1":
        return JsonResponse({
            "error": "Already counted in another zone. Confirm this is additional physical stock before saving.",
            "other_zone_counted": True,
            "other_zones": [{"zone": row["zone__name"], "good_quantity": row["good_quantity"]} for row in elsewhere],
        }, status=409)

    units_per_pack, pack_changed, pack_error = _resolve_units_per_pack(request.POST, product.units_per_pack)
    if pack_error:
        return JsonResponse({"error": pack_error}, status=400)
    # Every assigned counter may use the observed pack size for this count.
    # Only product editors may also update the catalogue pack configuration.
    values, pack_entry, quantity_error = _parse_stocktake_entry(request.POST, units_per_pack)
    if quantity_error:
        return JsonResponse({"error": quantity_error, "barcode_like_quantity": "barcode" in quantity_error.lower()}, status=400)

    try:
        with transaction.atomic():
            count = StocktakeCount.objects.create(
                session=zone.session, zone=zone, product=product,
                **values, **pack_entry,
                approved_good_quantity=values["good_quantity"],
                counted_by=request.user,
                note=request.POST.get("note", "").strip()[:240],
                status=StocktakeCount.STATUS_COUNTED,
            )
    except IntegrityError:
        # A second browser/scanner may have counted it between lookup and save.
        return JsonResponse({
            "error": "This product was just counted in this zone. Scan again to view the recorded count.",
            "already_counted": True,
        }, status=409)

    if pack_changed and has_access(request.user, "edit_products"):
        product.units_per_pack = units_per_pack
        if units_per_pack is None:
            product.pack_selling_price = None
            product.save(update_fields=["units_per_pack", "pack_selling_price", "updated_at"])
        else:
            product.save(update_fields=["units_per_pack", "updated_at"])

    _event(
        zone.session,
        request.user,
        "count_saved",
        f"Count saved for {product.name} in {zone.name}.",
        {"count_id": count.pk, "created": True, **values, **pack_entry},
    )
    return JsonResponse({
        "ok": True,
        "product": product.name,
        "variant": product.variant,
        "barcode": product.barcode,
        "barcode_display": "No barcode" if product.barcode.startswith("MANUAL-") else product.barcode,
        "category": product.category.name if product.category else "",
        "units_per_pack": product.units_per_pack,
        "count_id": count.pk,
        "count_entry": pack_entry,
        "quantities": values,
    })


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
@require_POST
def stocktake_quick_product(request, zone_id):
    zone = get_object_or_404(StocktakeZone.objects.select_related("session"), pk=zone_id)
    if not _can_access_zone(request.user, zone) or not zone.session.can_count:
        return JsonResponse({"error": "Not permitted."}, status=403)

    barcode = request.POST.get("barcode", "").strip()
    name = request.POST.get("name", "").strip()
    if not barcode or not name:
        return JsonResponse({"error": "Product name and barcode are required."}, status=400)
    if Product.objects.filter(barcode=barcode).exists():
        return JsonResponse({"error": "That barcode already exists. Scan it again."}, status=409)

    try:
        selling_price = Decimal(request.POST.get("selling_price", "0") or "0")
        cost_price = Decimal(request.POST.get("cost_price", "0") or "0")
    except InvalidOperation:
        return JsonResponse({"error": "Enter valid prices."}, status=400)

    category_name = request.POST.get("category", "").strip()
    category = None
    if category_name:
        category, _ = Category.objects.get_or_create(name=category_name)
    product = Product.objects.create(
        name=name,
        barcode=barcode,
        variant=request.POST.get("variant", "").strip(),
        selling_price=selling_price,
        cost_price=cost_price,
        category=category,
    )
    _event(zone.session, request.user, "product_created", f"{product.name} created during opening stocktake.", {"product_id": product.pk, "barcode": barcode})
    return JsonResponse({"ok": True, "product": product.name, "barcode": barcode})


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
@require_POST
def stocktake_complete_zone(request, zone_id):
    zone = get_object_or_404(StocktakeZone.objects.select_related("session"), pk=zone_id)
    if not _can_access_zone(request.user, zone) or not zone.session.can_count:
        messages.error(request, "You cannot complete this zone.")
    elif not zone.counts.exists():
        messages.error(request, "Record at least one count before completing the zone.")
    else:
        zone.is_complete = True
        zone.completed_by = request.user
        zone.completed_at = timezone.now()
        zone.save(update_fields=["is_complete", "completed_by", "completed_at"])
        _event(zone.session, request.user, "zone_completed", f"Zone '{zone.name}' marked complete.")
        messages.success(request, f"{zone.name} completed.")
    return redirect("stocktake_detail", session_id=zone.session_id)


@role_required([UserProfile.ROLE_ADMIN])
@require_POST
def stocktake_submit_review(request, session_id):
    session = get_object_or_404(StocktakeSession, pk=session_id, status=StocktakeSession.STATUS_COUNTING)
    if session.zones.filter(is_complete=False).exists():
        messages.error(request, "Every zone must be completed before review.")
    else:
        session.status = StocktakeSession.STATUS_REVIEW
        session.submitted_at = timezone.now()
        session.save(update_fields=["status", "submitted_at"])
        _event(session, request.user, "submitted", f"Opening stocktake '{session.name}' submitted for review.")
    return redirect("stocktake_detail", session_id=session.pk)


@role_required([UserProfile.ROLE_ADMIN])
@require_POST
def stocktake_review_count(request, count_id):
    count = get_object_or_404(StocktakeCount.objects.select_related("session", "product"), pk=count_id)
    action = request.POST.get("action")
    if action == "recount":
        count.status = StocktakeCount.STATUS_RECOUNT
        count.note = request.POST.get("note", "Recount requested").strip()[:240]
        count.save(update_fields=["status", "note"])
    else:
        if not count.product.selling_price:
            messages.error(request, price_block_message([count.product]))
            return redirect("stocktake_detail", session_id=count.session_id)
        try:
            approved = max(0, int(request.POST.get("approved_good_quantity", count.good_quantity)))
        except ValueError:
            approved = count.good_quantity
        count.approved_good_quantity = approved
        count.recount_quantity = approved if count.status == StocktakeCount.STATUS_RECOUNT else count.recount_quantity
        count.status = StocktakeCount.STATUS_APPROVED
        count.approved_by = request.user
        count.approved_at = timezone.now()
        count.save(update_fields=["approved_good_quantity", "recount_quantity", "status", "approved_by", "approved_at"])
    _event(count.session, request.user, "count_reviewed", f"Count reviewed for {count.product.name}.", {"count_id": count.pk, "action": action})
    return redirect("stocktake_detail", session_id=count.session_id)


@role_required([UserProfile.ROLE_ADMIN])
@require_POST
@transaction.atomic
def stocktake_approve_all(request, session_id):
    session = get_object_or_404(
        StocktakeSession.objects.select_for_update(),
        pk=session_id,
        status=StocktakeSession.STATUS_REVIEW,
    )
    approvable = session.counts.filter(
        status=StocktakeCount.STATUS_COUNTED,
        product__selling_price__gt=0,
    )
    now = timezone.now()
    approved_num = approvable.update(
        approved_good_quantity=F("good_quantity"),
        status=StocktakeCount.STATUS_APPROVED,
        approved_by=request.user,
        approved_at=now,
    )
    unpriced_remaining = session.counts.exclude(status=StocktakeCount.STATUS_APPROVED).filter(
        product__selling_price=0
    ).count()
    recount_remaining = session.counts.filter(status=StocktakeCount.STATUS_RECOUNT).count()

    if approved_num:
        _event(
            session,
            request.user,
            "counts_bulk_approved",
            f"Bulk-approved {approved_num} priced counts.",
            {
                "approved": approved_num,
                "unpriced_skipped": unpriced_remaining,
                "recount_skipped": recount_remaining,
            },
        )

    skipped_parts = []
    if unpriced_remaining:
        skipped_parts.append(f"{unpriced_remaining} unpriced")
    if recount_remaining:
        skipped_parts.append(f"{recount_remaining} waiting for recount")
    suffix = f" Skipped {', '.join(skipped_parts)}." if skipped_parts else ""

    if approved_num > 0:
        messages.success(request, f"Approved {approved_num} priced count(s).{suffix}")
    else:
        messages.warning(request, f"No priced counts were eligible for bulk approval.{suffix}")
    return redirect("stocktake_detail", session_id=session.pk)


@role_required([UserProfile.ROLE_ADMIN])
@require_POST
@transaction.atomic
def stocktake_cancel(request, session_id):
    session = get_object_or_404(StocktakeSession.objects.select_for_update(), pk=session_id)
    if session.status == StocktakeSession.STATUS_APPLIED:
        messages.error(request, "An applied stocktake cannot be cancelled.")
        return redirect("stocktake_detail", session_id=session.pk)
    if session.status == StocktakeSession.STATUS_CANCELLED:
        messages.info(request, "This stocktake is already cancelled.")
        return redirect("stocktake_detail", session_id=session.pk)

    reason = request.POST.get("reason", "").strip()
    if session.counts.exists() and len(reason) < 5:
        messages.error(request, "Enter a cancellation reason of at least 5 characters.")
        return redirect("stocktake_detail", session_id=session.pk)
    if not reason:
        reason = "Empty stocktake cancelled"

    session.status = StocktakeSession.STATUS_CANCELLED
    session.save(update_fields=["status"])
    _event(
        session,
        request.user,
        "cancelled",
        f"Stocktake '{session.name}' cancelled. Reason: {reason}"[:240],
        {"reason": reason[:240]},
    )
    messages.success(request, f"Stocktake '{session.name}' cancelled.")
    return redirect("stocktake_detail", session_id=session.pk)


@role_required([UserProfile.ROLE_ADMIN])
@require_POST
@transaction.atomic
def stocktake_apply(request, session_id):
    session = get_object_or_404(StocktakeSession.objects.select_for_update(), pk=session_id, status=StocktakeSession.STATUS_REVIEW)
    if session.counts.exclude(status=StocktakeCount.STATUS_APPROVED).exists():
        messages.error(request, "Approve every count before applying opening inventory.")
        return redirect("stocktake_detail", session_id=session.pk)

    missing_price = unpriced_in_session(session)
    if missing_price.exists():
        messages.error(request, price_block_message(missing_price))
        return redirect("stocktake_detail", session_id=session.pk)

    totals = defaultdict(int)
    for row in session.counts.values("product_id").annotate(total=Sum("approved_good_quantity")):
        totals[row["product_id"]] = row["total"] or 0

    products = Product.objects.select_for_update().filter(pk__in=totals)
    movements = 0
    for product in products:
        target = totals[product.pk]
        difference = target - product.stock_on_hand
        if difference:
            StockMovement.objects.create(
                product=product,
                actor=request.user,
                movement_type=StockMovement.ADJUSTMENT,
                quantity=difference,
                note=f"Opening inventory: {session.name} (session #{session.pk})"[:240],
            )
            movements += 1

    session.status = StocktakeSession.STATUS_APPLIED
    session.applied_by = request.user
    session.applied_at = timezone.now()
    session.save(update_fields=["status", "applied_by", "applied_at"])
    _event(session, request.user, "applied", f"Opening inventory '{session.name}' applied to {movements} products.", {"products": len(totals), "movements": movements})
    messages.success(request, f"Opening inventory applied. {movements} stock balances changed.")
    return redirect("stocktake_detail", session_id=session.pk)
