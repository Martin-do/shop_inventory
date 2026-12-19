import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .access_control import has_access
from .models import PriceEntryClaim, Product, StockMovement, UserProfile
from .stocktake_models import StocktakeCount, StocktakeRemovedCount, StocktakeSession, StocktakeZone
from .stocktake_views import MAX_STOCKTAKE_QUANTITY, _event


REVIEWER_PERMISSIONS = (
    "view_all_stocktake_zones",
    "create_stocktakes",
    "assign_stocktake_teams",
    "start_stocktakes",
    "review_stocktake_counts",
    "approve_stocktake_counts",
    "resolve_stocktake_issues",
    "merge_stocktake_duplicates",
    "apply_stocktakes",
    "cancel_stocktakes",
)


def _can_view_all(user):
    return any(has_access(user, code) for code in REVIEWER_PERMISSIONS)


def _assigned_to_session(user, session):
    if not getattr(user, "is_authenticated", False) or not getattr(user, "pk", None):
        return False
    return session.zones.filter(assigned_users__pk=user.pk).exists()


def _assigned_to_zone(user, zone):
    if not getattr(user, "is_authenticated", False) or not getattr(user, "pk", None):
        return False
    return zone.assigned_users.filter(pk=user.pk).exists()


def _can_change_count(user, zone):
    return (
        (has_access(user, "count_assigned_zones") or has_access(user, "resolve_stocktake_issues"))
        and (
            _assigned_to_zone(user, zone)
            or has_access(user, "review_stocktake_counts")
            or has_access(user, "apply_stocktakes")
            or has_access(user, "resolve_stocktake_issues")
        )
    )


def _norm_text(value):
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def _compact_text(value):
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower()).replace("ck", "k")


def _safe_issues_redirect(request, session_id):
    params = {}
    for key in ("filter", "clerk", "q", "page"):
        val = (request.POST.get(f"ret_{key}") or "").strip()
        if val:
            params[key] = val
    url = reverse("stocktake_issues", args=[session_id])
    if params:
        url = f"{url}?{urlencode(params)}"
    return redirect(url)


def _removed_snapshot(count):
    return {
        "good_quantity": count.good_quantity,
        "damaged_quantity": count.damaged_quantity,
        "expired_quantity": count.expired_quantity,
        "reserved_quantity": count.reserved_quantity,
        "approved_good_quantity": count.approved_good_quantity,
        "first_count_quantity": count.first_count_quantity,
        "count_entry_mode": count.count_entry_mode,
        "pack_count_entered": count.pack_count_entered,
        "loose_units_entered": count.loose_units_entered,
        "units_per_pack_snapshot": count.units_per_pack_snapshot,
        "recount_quantity": count.recount_quantity,
        "note": count.note,
        "status": count.status,
        "counted_by_id": count.counted_by_id,
        "counted_at": count.counted_at.isoformat(),
    }


def _deactivate_if_unused(product):
    if (
        not product.movements.exists()
        and not product.saleitem_set.exists()
        and not product.stocktake_counts.exists()
        and not product.receipt_lines.exists()
    ):
        product.is_active = False
        product.save(update_fields=["is_active", "updated_at"])
        return True
    return False


def analyze_session_issues(session):
    """Detect data discrepancies and reviewer-flagged counts in a stocktake session."""
    counts = list(
        session.counts.select_related("product", "zone", "counted_by").order_by("product__name", "id")
    )

    # Disjoint-set union to group duplicate products without false-positiving on distinct variants
    parent = {c.pk: c.pk for c in counts}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    by_name_var = defaultdict(list)
    by_name = defaultdict(list)
    by_compact_empty_var = defaultdict(list)

    for c in counts:
        norm_name = _norm_text(c.product.name)
        norm_var = _norm_text(c.product.variant)
        compact_name = _compact_text(c.product.name)
        if norm_name:
            by_name_var[(norm_name, norm_var)].append(c)
            by_name[norm_name].append(c)
        if compact_name and not norm_var:
            by_compact_empty_var[compact_name].append(c)

    for group in by_name_var.values():
        if len({c.product_id for c in group}) > 1:
            first = group[0].pk
            for row in group[1:]:
                union(first, row.pk)

    for group in by_name.values():
        empty_rows = [c for c in group if not _norm_text(c.product.variant)]
        if empty_rows and len({c.product_id for c in group}) > 1:
            anchor = empty_rows[0].pk
            for row in empty_rows[1:]:
                union(anchor, row.pk)
            if len({c.product_id for c in empty_rows}) == 1:
                for row in group:
                    if row.product_id != empty_rows[0].product_id:
                        union(anchor, row.pk)

    for group in by_compact_empty_var.values():
        if len({c.product_id for c in group}) > 1:
            first = group[0].pk
            for row in group[1:]:
                union(first, row.pk)

    comp_groups = defaultdict(list)
    for c in counts:
        comp_groups[find(c.pk)].append(c)

    duplicate_groups = []
    duplicate_count_ids = {}
    for g_idx, rows in enumerate(comp_groups.values(), start=1):
        if len({c.product_id for c in rows}) > 1:
            rows_sorted = sorted(rows, key=lambda r: r.id)
            duplicate_groups.append({
                "id": g_idx,
                "label": rows_sorted[0].product.name,
                "counts": rows_sorted,
            })
            for r in rows_sorted:
                duplicate_count_ids[r.pk] = rows_sorted

    items = []
    counts_by_type = {
        "all": 0,
        "flagged": 0,
        "duplicate": 0,
        "pack_issue": 0,
        "junk_name": 0,
        "zero_qty": 0,
        "unpriced": 0,
    }
    clerk_map = {}

    for c in counts:
        p = c.product
        name = (p.name or "").strip()
        variant = (p.variant or "").strip()
        issues = []

        if c.status == StocktakeCount.STATUS_RECOUNT:
            issues.append({
                "code": "flagged",
                "label": "Flagged for clerk",
                "severity": "warn",
                "detail": c.note or "Flagged for clerk review",
            })

        if (
            name.isdigit()
            or "http" in name.lower()
            or "www." in name.lower()
            or len(name) < 3
            or (variant.isdigit() and len(variant) >= 8)
        ):
            issues.append({
                "code": "junk_name",
                "label": "Junk / barcode name",
                "severity": "danger",
                "detail": "Product name or variant looks like a scanned barcode or URL.",
            })

        if c.pk in duplicate_count_ids:
            others = [o for o in duplicate_count_ids[c.pk] if o.product_id != c.product_id]
            other_txt = ", ".join(f"#{o.product_id} (qty {o.good_quantity})" for o in others[:3])
            issues.append({
                "code": "duplicate",
                "label": "Possible duplicate",
                "severity": "warn",
                "detail": f"Matches {other_txt}",
            })

        upp = p.units_per_pack or c.units_per_pack_snapshot
        if c.count_entry_mode == "packs" and c.units_per_pack_snapshot:
            expected_qty = (c.pack_count_entered or 0) * c.units_per_pack_snapshot + (c.loose_units_entered or 0)
            if c.good_quantity != expected_qty:
                issues.append({
                    "code": "pack_qty_mismatch",
                    "label": "Pack math mismatch",
                    "severity": "danger",
                    "detail": (
                        f"Saved {c.good_quantity} units, but {c.pack_count_entered or 0}×"
                        f"{c.units_per_pack_snapshot} + {c.loose_units_entered or 0} = {expected_qty}."
                    ),
                })

        if upp and upp >= 2 and p.pack_selling_price is not None:
            if p.pack_selling_price < p.selling_price or p.pack_selling_price < (
                p.selling_price * Decimal(upp) * Decimal("0.70")
            ):
                issues.append({
                    "code": "pack_price_error",
                    "label": "Pack price too low",
                    "severity": "danger",
                    "detail": (
                        f"Pack price ₦{p.pack_selling_price:,.2f} vs {upp} × ₦{p.selling_price:,.2f} "
                        f"(₦{p.selling_price * upp:,.2f})."
                    ),
                })

        if (
            c.count_entry_mode == "packs"
            and upp
            and upp >= 2
            and p.selling_price > 0
            and p.pack_selling_price is None
            and (p.selling_price * Decimal(upp)) >= Decimal("15000")
            and c.status != StocktakeCount.STATUS_APPROVED
            and not (c.note or "").startswith("Resolved by ")
        ):
            issues.append({
                "code": "pack_price_high",
                "label": "Verify unit vs pack price",
                "severity": "warn",
                "detail": f"1 pack ({upp}) = ₦{p.selling_price * upp:,.2f} at current unit price.",
            })

        if c.good_quantity == 0 and c.damaged_quantity == 0 and c.expired_quantity == 0:
            issues.append({
                "code": "zero_qty",
                "label": "Zero quantity",
                "severity": "warn",
                "detail": "Counted as 0 good, 0 damaged, 0 expired.",
            })

        if p.selling_price == 0:
            issues.append({
                "code": "unpriced",
                "label": "Needs price",
                "severity": "warn",
                "detail": "Selling price is ₦0.00.",
            })

        if not issues:
            continue

        codes = {i["code"] for i in issues}
        implied_pack = None
        if upp and upp >= 2 and p.selling_price > 0:
            implied_pack = p.pack_selling_price if p.pack_selling_price is not None else (p.selling_price * upp)

        items.append({
            "count": c,
            "issues": issues,
            "codes": codes,
            "is_flagged": c.status == StocktakeCount.STATUS_RECOUNT,
            "effective_upp": upp or "",
            "implied_pack_price": implied_pack,
        })

        counts_by_type["all"] += 1
        if "flagged" in codes:
            counts_by_type["flagged"] += 1
        if "duplicate" in codes:
            counts_by_type["duplicate"] += 1
        if codes & {"pack_qty_mismatch", "pack_price_error", "pack_price_high"}:
            counts_by_type["pack_issue"] += 1
        if "junk_name" in codes:
            counts_by_type["junk_name"] += 1
        if "zero_qty" in codes:
            counts_by_type["zero_qty"] += 1
        if "unpriced" in codes:
            counts_by_type["unpriced"] += 1

        if c.counted_by_id:
            if c.counted_by_id not in clerk_map:
                clerk_map[c.counted_by_id] = {
                    "id": c.counted_by_id,
                    "username": c.counted_by.username,
                    "issue_count": 0,
                }
            clerk_map[c.counted_by_id]["issue_count"] += 1

    clerks = sorted(clerk_map.values(), key=lambda row: row["username"].lower())
    return {
        "items": items,
        "duplicate_groups": duplicate_groups,
        "counts_by_type": counts_by_type,
        "clerks": clerks,
        "total_issues": len(items),
        "flagged_count": counts_by_type["flagged"],
    }


@login_required
def stocktake_issues(request, session_id):
    session = get_object_or_404(StocktakeSession, pk=session_id)
    can_view_all = _can_view_all(request.user)
    if not can_view_all and not _assigned_to_session(request.user, session):
        messages.error(request, "You are not assigned to this stocktake.")
        return redirect("stocktake_list")

    can_review = has_access(request.user, "review_stocktake_counts")
    analysis = analyze_session_issues(session)
    items = analysis["items"]

    if not can_view_all:
        assigned_zone_ids = set(
            session.zones.filter(assigned_users__pk=request.user.pk).values_list("pk", flat=True)
        )
        items = [row for row in items if row["count"].zone_id in assigned_zone_ids]

    # Recompute scoped filter counts & clerk counts for this user's visibility
    counts_by_type = {
        "all": len(items),
        "flagged": sum(1 for r in items if "flagged" in r["codes"]),
        "duplicate": sum(1 for r in items if "duplicate" in r["codes"]),
        "pack_issue": sum(1 for r in items if r["codes"] & {"pack_qty_mismatch", "pack_price_error", "pack_price_high"}),
        "junk_name": sum(1 for r in items if "junk_name" in r["codes"]),
        "zero_qty": sum(1 for r in items if "zero_qty" in r["codes"]),
        "unpriced": sum(1 for r in items if "unpriced" in r["codes"]),
    }

    clerk_map = {}
    for row in items:
        c = row["count"]
        if c.counted_by_id:
            if c.counted_by_id not in clerk_map:
                clerk_map[c.counted_by_id] = {"id": c.counted_by_id, "username": c.counted_by.username, "issue_count": 0}
            clerk_map[c.counted_by_id]["issue_count"] += 1
    clerks = sorted(clerk_map.values(), key=lambda r: r["username"].lower())

    default_clerk = "all" if can_review else str(request.user.pk)
    selected_clerk = request.GET.get("clerk", default_clerk).strip() or default_clerk
    issue_type = request.GET.get("filter", "all").strip().lower()
    if issue_type not in counts_by_type:
        issue_type = "all"
    q = request.GET.get("q", "").strip()

    filtered = items
    if selected_clerk != "all" and selected_clerk.isdigit():
        clerk_id = int(selected_clerk)
        filtered = [r for r in filtered if r["count"].counted_by_id == clerk_id]

    if issue_type == "pack_issue":
        filtered = [r for r in filtered if r["codes"] & {"pack_qty_mismatch", "pack_price_error", "pack_price_high"}]
    elif issue_type != "all":
        filtered = [r for r in filtered if issue_type in r["codes"]]

    if q:
        ql = q.lower()
        filtered = [
            r for r in filtered
            if ql in (r["count"].product.name or "").lower()
            or ql in (r["count"].product.barcode or "").lower()
            or ql in (r["count"].product.variant or "").lower()
            or ql in (r["count"].zone.name or "").lower()
            or ql in (r["count"].counted_by.username or "").lower()
            or ql in (r["count"].note or "").lower()
        ]

    can_edit_products = has_access(request.user, "edit_products")
    can_change_selling_price = has_access(request.user, "change_selling_price")
    can_toggle_products = has_access(request.user, "toggle_products")
    can_change_session_counts = (
        (session.can_count and has_access(request.user, "count_assigned_zones"))
        or (session.status == StocktakeSession.STATUS_REVIEW and can_review)
    )

    for row in filtered:
        c = row["count"]
        row["can_edit_row"] = (
            (session.can_count and not c.zone.is_complete and _can_change_count(request.user, c.zone))
            or (session.status == StocktakeSession.STATUS_REVIEW and can_review)
        )
        row["can_remove_row"] = (
            session.can_count
            and not c.zone.is_complete
            and (_can_change_count(request.user, c.zone) or can_review)
        )

    page_obj = Paginator(filtered, 50).get_page(request.GET.get("page"))

    unflagged_detected_count = sum(
        1 for r in items
        if r["count"].status == StocktakeCount.STATUS_COUNTED
    )

    return render(
        request,
        "inventory/stocktake_issues.html",
        {
            "session": session,
            "page_obj": page_obj,
            "duplicate_groups": analysis["duplicate_groups"] if can_review else [],
            "counts_by_type": counts_by_type,
            "clerks": clerks,
            "issue_type": issue_type,
            "selected_clerk": selected_clerk,
            "q": q,
            "unflagged_detected_count": unflagged_detected_count,
            "can_review": can_review,
            "can_edit_products": can_edit_products,
            "can_change_selling_price": can_change_selling_price,
            "can_toggle_products": can_toggle_products,
            "can_change_session_counts": can_change_session_counts,
        },
    )


@login_required
@require_POST
@transaction.atomic
def stocktake_flag_issue(request, session_id):
    if not has_access(request.user, "review_stocktake_counts"):
        messages.error(request, "You do not have permission to flag stocktake counts.")
        return redirect("stocktake_detail", session_id=session_id)

    session = get_object_or_404(StocktakeSession.objects.select_for_update(), pk=session_id)
    if session.status not in {StocktakeSession.STATUS_COUNTING, StocktakeSession.STATUS_REVIEW}:
        messages.error(request, "Only active or under-review stocktakes can have items flagged.")
        return _safe_issues_redirect(request, session.pk)

    if request.POST.get("mode") == "all_detected":
        analysis = analyze_session_issues(session)
        flagged = 0
        for row in analysis["items"]:
            c = row["count"]
            if c.status == StocktakeCount.STATUS_COUNTED:
                c.status = StocktakeCount.STATUS_RECOUNT
                if not c.note:
                    c.note = "; ".join(i["label"] for i in row["issues"])[:240]
                c.save(update_fields=["status", "note"])
                flagged += 1
        if flagged:
            _event(
                session,
                request.user,
                "issues_flagged",
                f"Flagged {flagged} stocktake issue(s) for clerk review.",
                {"flagged": flagged},
            )
            messages.success(request, f"Flagged {flagged} item(s) for clerk review.")
        else:
            messages.info(request, "All detected issues are already flagged or approved.")
        return _safe_issues_redirect(request, session.pk)

    count_id = request.POST.get("count_id")
    count = get_object_or_404(
        StocktakeCount.objects.select_for_update().select_related("product", "counted_by"),
        pk=count_id,
        session=session,
    )
    note = (request.POST.get("note") or "").strip()[:240] or "Please verify this entry."
    count.status = StocktakeCount.STATUS_RECOUNT
    count.note = note
    count.save(update_fields=["status", "note"])
    _event(
        session,
        request.user,
        "count_flagged",
        f"Flagged {count.product.name} for {count.counted_by.username}.",
        {"count_id": count.pk, "note": note},
    )
    messages.success(request, f"Flagged '{count.product.name}' for {count.counted_by.username}.")
    return _safe_issues_redirect(request, session.pk)


@login_required
@require_POST
@transaction.atomic
def stocktake_resolve_issue(request, count_id):
    count = get_object_or_404(
        StocktakeCount.objects.select_for_update().select_related("session", "zone", "product", "counted_by"),
        pk=count_id,
    )
    can_review = has_access(request.user, "review_stocktake_counts")
    can_resolve = can_review or has_access(request.user, "resolve_stocktake_issues")
    if not (_can_change_count(request.user, count.zone) or can_resolve):
        messages.error(request, "You do not have permission to update this count.")
        return redirect("stocktake_list")

    session_id = count.session_id
    action = request.POST.get("action", "resolve").strip()

    if action == "remove":
        if not count.session.can_count or count.zone.is_complete:
            messages.error(request, "Counts can only be removed while the zone is still open for counting.")
            return _safe_issues_redirect(request, session_id)
        reason = (request.POST.get("reason") or "").strip()
        if not reason and can_review:
            reason = "Removed from discrepancies review"
        if len(reason) < 5:
            messages.error(request, "Enter a removal reason of at least 5 characters.")
            return _safe_issues_redirect(request, session_id)

        product = count.product
        product_name = product.name
        snapshot = _removed_snapshot(count)
        original_count_id = count.pk
        removed = StocktakeRemovedCount.objects.create(
            session=count.session,
            zone=count.zone,
            product=product,
            original_count_id=original_count_id,
            snapshot=snapshot,
            reason=reason[:240],
            removed_by=request.user,
        )
        count.delete()
        _event(
            removed.session,
            request.user,
            "count_removed",
            f"Count for {product_name} removed from {removed.zone.name}.",
            {
                "removed_id": removed.pk,
                "original_count_id": original_count_id,
                "product_id": product.pk,
                "zone_id": removed.zone_id,
                "reason": removed.reason,
                "snapshot": snapshot,
            },
        )
        deactivated = False
        if request.POST.get("deactivate_product") == "1" and has_access(request.user, "toggle_products"):
            deactivated = _deactivate_if_unused(product)
        msg = f"Removed '{product_name}' from {removed.zone.name}."
        if deactivated:
            msg += " Unused product deactivated."
        messages.success(request, msg)
        return _safe_issues_redirect(request, session_id)

    can_edit_open = count.session.can_count and not count.zone.is_complete and _can_change_count(request.user, count.zone)
    can_edit_review = count.session.status == StocktakeSession.STATUS_REVIEW and can_review
    if not (can_edit_open or can_edit_review):
        messages.error(request, "This count cannot be edited in its current session state.")
        return _safe_issues_redirect(request, session_id)

    mode = (request.POST.get("count_entry_mode") or count.count_entry_mode or "units").strip().lower()
    if mode not in {"units", "packs"}:
        mode = "units"

    raw_upp = (request.POST.get("units_per_pack") or "").strip()
    new_upp = None
    if raw_upp:
        if not raw_upp.isdigit() or int(raw_upp) < 2:
            messages.error(request, "Units per pack must be a whole number of 2 or more.")
            return _safe_issues_redirect(request, session_id)
        new_upp = int(raw_upp)

    if mode == "packs":
        upp_for_math = new_upp or count.units_per_pack_snapshot or count.product.units_per_pack
        if not upp_for_math or upp_for_math < 2:
            messages.error(request, "Set units per pack (2 or more) when counting by packs.")
            return _safe_issues_redirect(request, session_id)
        try:
            packs = int((request.POST.get("pack_count") or "0").strip())
            loose = int((request.POST.get("loose_units") or "0").strip())
        except ValueError:
            messages.error(request, "Full packs and loose units must be whole numbers.")
            return _safe_issues_redirect(request, session_id)
        if packs < 0 or loose < 0 or loose >= upp_for_math:
            messages.error(request, f"Check packs (>= 0) and loose units (0 to {upp_for_math - 1}).")
            return _safe_issues_redirect(request, session_id)
        new_qty = (packs * upp_for_math) + loose
        if new_qty > MAX_STOCKTAKE_QUANTITY:
            messages.error(request, f"Total units cannot exceed {MAX_STOCKTAKE_QUANTITY:,}.")
            return _safe_issues_redirect(request, session_id)
        count.count_entry_mode = "packs"
        count.pack_count_entered = packs
        count.loose_units_entered = loose
        count.units_per_pack_snapshot = upp_for_math
    else:
        try:
            new_qty = int((request.POST.get("good_quantity") or str(count.good_quantity)).strip())
        except ValueError:
            messages.error(request, "Quantity must be a whole number.")
            return _safe_issues_redirect(request, session_id)
        if new_qty < 0 or new_qty > MAX_STOCKTAKE_QUANTITY:
            messages.error(request, f"Quantity must be between 0 and {MAX_STOCKTAKE_QUANTITY:,}.")
            return _safe_issues_redirect(request, session_id)
        count.count_entry_mode = "units"
        count.pack_count_entered = None
        count.loose_units_entered = None
        count.units_per_pack_snapshot = None

    product = count.product
    product_changed = False

    if has_access(request.user, "edit_products"):
        if "product_name" in request.POST:
            pname = (request.POST.get("product_name") or "").strip()
            if pname and pname != product.name:
                product.name = pname
                product_changed = True
        if "product_variant" in request.POST:
            pvar = (request.POST.get("product_variant") or "").strip()
            if pvar != product.variant:
                product.variant = pvar
                product_changed = True
        if new_upp and new_upp != product.units_per_pack:
            product.units_per_pack = new_upp
            product_changed = True

    if has_access(request.user, "change_selling_price"):
        if "selling_price" in request.POST:
            raw_sp = (request.POST.get("selling_price") or "").strip()
            if raw_sp:
                try:
                    sp = Decimal(raw_sp).quantize(Decimal("0.01"))
                except InvalidOperation:
                    messages.error(request, "Selling price must be a valid number.")
                    return _safe_issues_redirect(request, session_id)
                if sp < 0:
                    messages.error(request, "Selling price cannot be negative.")
                    return _safe_issues_redirect(request, session_id)
                if sp != product.selling_price:
                    product.selling_price = sp
                    product_changed = True
        if new_upp and new_upp != product.units_per_pack:
            product.units_per_pack = new_upp
            product_changed = True
        if "pack_selling_price" in request.POST:
            raw_psp = (request.POST.get("pack_selling_price") or "").strip()
            if not raw_psp or raw_psp == "0" or raw_psp == "0.00":
                if product.pack_selling_price is not None:
                    product.pack_selling_price = None
                    product_changed = True
            else:
                try:
                    psp = Decimal(raw_psp).quantize(Decimal("0.01"))
                except InvalidOperation:
                    messages.error(request, "Pack selling price must be a valid number.")
                    return _safe_issues_redirect(request, session_id)
                if psp < 0:
                    messages.error(request, "Pack selling price cannot be negative.")
                    return _safe_issues_redirect(request, session_id)
                if not product.units_per_pack:
                    messages.error(request, "Set units per pack before setting a pack selling price.")
                    return _safe_issues_redirect(request, session_id)
                if psp != product.pack_selling_price:
                    product.pack_selling_price = psp
                    product_changed = True

    if product_changed:
        product.save()
        if product.selling_price > 0:
            PriceEntryClaim.objects.filter(product=product).delete()

    was_recount = count.status == StocktakeCount.STATUS_RECOUNT
    count.good_quantity = new_qty
    count.approved_good_quantity = new_qty
    if was_recount:
        count.recount_quantity = new_qty
    count.status = StocktakeCount.STATUS_COUNTED
    new_note = (request.POST.get("note") or "").strip()[:240]
    count.note = new_note or f"Resolved by {request.user.username}"
    count.save()

    _event(
        count.session,
        request.user,
        "issue_resolved",
        f"Resolved issue for {product.name} (qty {new_qty}).",
        {"count_id": count.pk, "good_quantity": new_qty},
    )
    messages.success(request, f"Saved and marked '{product.name}' as resolved (qty {new_qty}).")
    return _safe_issues_redirect(request, session_id)


@login_required
@require_POST
@transaction.atomic
def stocktake_merge_duplicate(request, session_id):
    if not (
        has_access(request.user, "review_stocktake_counts")
        or has_access(request.user, "merge_stocktake_duplicates")
    ):
        messages.error(request, "You do not have permission to merge stocktake duplicates.")
        return redirect("stocktake_detail", session_id=session_id)

    session = get_object_or_404(StocktakeSession.objects.select_for_update(), pk=session_id)
    if not session.can_count:
        messages.error(request, "Duplicates can only be merged while the stocktake is still in counting.")
        return _safe_issues_redirect(request, session.pk)

    keep_count = get_object_or_404(
        StocktakeCount.objects.select_for_update().select_related("product", "zone"),
        pk=request.POST.get("keep_count_id"),
        session=session,
    )
    drop_count = get_object_or_404(
        StocktakeCount.objects.select_for_update().select_related("product", "zone"),
        pk=request.POST.get("drop_count_id"),
        session=session,
    )
    if keep_count.pk == drop_count.pk or keep_count.product_id == drop_count.product_id:
        messages.error(request, "Choose two distinct duplicate products to merge.")
        return _safe_issues_redirect(request, session.pk)
    if keep_count.zone.is_complete or drop_count.zone.is_complete:
        messages.error(request, "Cannot merge counts in a completed zone.")
        return _safe_issues_redirect(request, session.pk)

    qty_mode = request.POST.get("qty_mode", "keep").strip()
    new_qty = keep_count.good_quantity + drop_count.good_quantity if qty_mode == "sum" else keep_count.good_quantity
    if new_qty > MAX_STOCKTAKE_QUANTITY:
        messages.error(request, f"Combined quantity {new_qty} exceeds the {MAX_STOCKTAKE_QUANTITY:,} safety limit.")
        return _safe_issues_redirect(request, session.pk)

    if keep_count.status == StocktakeCount.STATUS_RECOUNT:
        keep_count.recount_quantity = new_qty
    keep_count.good_quantity = new_qty
    keep_count.approved_good_quantity = new_qty
    keep_count.status = StocktakeCount.STATUS_COUNTED
    keep_count.save()

    drop_product = drop_count.product
    drop_name = drop_product.name
    snapshot = _removed_snapshot(drop_count)
    original_count_id = drop_count.pk
    reason = f"Merged duplicate into {keep_count.product.name} (#{keep_count.product_id})"[:240]
    StocktakeRemovedCount.objects.create(
        session=session,
        zone=drop_count.zone,
        product=drop_product,
        original_count_id=original_count_id,
        snapshot=snapshot,
        reason=reason,
        removed_by=request.user,
    )
    drop_count.delete()

    deactivated = False
    if has_access(request.user, "toggle_products"):
        deactivated = _deactivate_if_unused(drop_product)

    _event(
        session,
        request.user,
        "duplicate_merged",
        f"Merged '{drop_name}' into '{keep_count.product.name}' (qty={new_qty}, mode={qty_mode})."[:240],
        {
            "keep_count_id": keep_count.pk,
            "keep_product_id": keep_count.product_id,
            "dropped_count_id": original_count_id,
            "dropped_product_id": drop_product.pk,
            "qty_mode": qty_mode,
            "resulting_quantity": new_qty,
            "deactivated": deactivated,
        },
    )
    msg = f"Kept '{keep_count.product.name}' at {new_qty} units and removed duplicate '{drop_name}'."
    if deactivated:
        msg += " Duplicate product deactivated."
    messages.success(request, msg)
    return _safe_issues_redirect(request, session.pk)


@login_required
@require_POST
@transaction.atomic
def stocktake_split_and_apply(request, session_id):
    if not has_access(request.user, "apply_stocktakes"):
        messages.error(request, "You do not have permission to apply stocktakes.")
        return redirect("stocktake_detail", session_id=session_id)

    session = get_object_or_404(
        StocktakeSession.objects.select_for_update(),
        pk=session_id,
        status=StocktakeSession.STATUS_REVIEW,
    )
    all_counts = list(
        session.counts.select_for_update().select_related("product", "zone", "counted_by")
    )
    ready_counts = [
        c for c in all_counts
        if c.status == StocktakeCount.STATUS_APPROVED and c.product.selling_price > 0
    ]
    unresolved_counts = [
        c for c in all_counts
        if not (c.status == StocktakeCount.STATUS_APPROVED and c.product.selling_price > 0)
    ]

    if not ready_counts:
        messages.error(request, "Approve at least one priced count before applying.")
        return redirect("stocktake_detail", session_id=session.pk)

    if not unresolved_counts:
        messages.info(request, "All counts are already approved and priced. Use Apply opening inventory.")
        return redirect("stocktake_detail", session_id=session.pk)

    follow_up = StocktakeSession.objects.create(
        name=f"{session.name} (Follow-up)"[:180],
        blind_count=session.blind_count,
        notes=f"Unresolved items moved from '{session.name}' (#{session.pk}).",
        created_by=request.user,
        status=StocktakeSession.STATUS_COUNTING,
        started_at=timezone.now(),
    )

    zone_map = {}
    for c in unresolved_counts:
        if c.zone_id not in zone_map:
            old_zone = c.zone
            new_zone = StocktakeZone.objects.create(
                session=follow_up,
                name=old_zone.name,
                description=old_zone.description,
                is_complete=False,
            )
            assigned = list(old_zone.assigned_users.all())
            if assigned:
                new_zone.assigned_users.add(*assigned)
            zone_map[c.zone_id] = new_zone
        if c.counted_by_id:
            zone_map[c.zone_id].assigned_users.add(c.counted_by_id)

    for c in unresolved_counts:
        c.session = follow_up
        c.zone = zone_map[c.zone_id]
        c.approved_by = None
        c.approved_at = None
        if c.status == StocktakeCount.STATUS_APPROVED:
            c.status = StocktakeCount.STATUS_COUNTED
        c.save(update_fields=["session", "zone", "approved_by", "approved_at", "status"])

    totals = defaultdict(int)
    for c in ready_counts:
        totals[c.product_id] += c.approved_good_quantity or 0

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

    _event(
        session,
        request.user,
        "applied",
        f"Applied {movements} valid stock balances; moved {len(unresolved_counts)} unresolved item(s) to '{follow_up.name}'.",
        {"products": len(totals), "movements": movements, "follow_up_session_id": follow_up.pk, "moved": len(unresolved_counts)},
    )
    _event(
        follow_up,
        request.user,
        "created",
        f"Follow-up stocktake created with {len(unresolved_counts)} unresolved item(s) from '{session.name}'.",
        {"source_session_id": session.pk, "moved": len(unresolved_counts)},
    )
    messages.success(
        request,
        f"Applied {movements} product balance(s) from '{session.name}'. "
        f"Moved {len(unresolved_counts)} unresolved item(s) to follow-up stocktake '{follow_up.name}'.",
    )
    return redirect("stocktake_detail", session_id=session.pk)
