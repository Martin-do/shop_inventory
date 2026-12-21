from decimal import Decimal, InvalidOperation
from functools import wraps
from uuid import uuid4

from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.db import transaction
from django.db.models import Count, Max, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .access_control import has_access, permission_required
from .pricing_gate import price_block_message, unpriced_in_receipt
from .models import Category, Product, StockMovement, StockReceipt, StockReceiptLine, Supplier
from .stocktake_models import StocktakeSession


def _can_open_receipts(user):
    return any(
        has_access(user, codename)
        for codename in (
            "receive_stock",
            "manage_suppliers",
            "review_stock_receipts",
            "bulk_approve_stock_receipts",
            "apply_stock_receipts",
        )
    )


def receipt_access_required(view_func):
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if _can_open_receipts(request.user):
            return view_func(request, *args, **kwargs)
        messages.error(request, "Access denied. This staff account does not have the required permission.")
        return redirect("dashboard")
    return wrapped


def _parse_optional_pack_size(raw_value, current=None):
    raw = str(raw_value or "").strip()
    if not raw:
        return current, None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, "Units per pack must be a whole number."
    if value < 2:
        return None, "Units per pack must be at least 2."
    if value > 1000:
        return None, "Units per pack cannot exceed 1,000 (that looks like a barcode scan)."
    return value, None


def _parse_receipt_quantity(post_data, units_per_pack):
    mode = (post_data.get("count_entry_mode") or "units").strip().lower()
    if mode not in {"units", "packs"}:
        return None, None, "Choose either Total units or Packs + loose units."

    if mode == "units":
        raw_quantity = str(post_data.get("quantity", "") or "").strip()
        if not raw_quantity:
            raw_quantity = str(post_data.get("loose_units", "") or "").strip()
        try:
            quantity = int(raw_quantity)
        except (TypeError, ValueError):
            quantity = 0
        if quantity < 1:
            return None, None, "Quantity received must be at least 1."
        return quantity, {
            "count_entry_mode": "units",
            "pack_count_entered": None,
            "loose_units_entered": None,
            "units_per_pack_snapshot": None,
        }, None

    if not units_per_pack:
        return None, None, "Set Units per pack before receiving this product by packs."
    try:
        pack_count = int(str(post_data.get("pack_count", 0) or 0).strip())
        loose_units = int(str(post_data.get("loose_units", 0) or 0).strip())
    except (TypeError, ValueError):
        return None, None, "Pack count and loose units must be whole numbers."
    if pack_count < 0 or loose_units < 0:
        return None, None, "Pack count and loose units cannot be negative."
    if loose_units >= units_per_pack:
        return None, None, f"Loose units must be fewer than {units_per_pack}; add another full pack instead."
    quantity = (pack_count * units_per_pack) + loose_units
    if quantity < 1:
        return None, None, "Received stock must contain at least one unit."
    return quantity, {
        "count_entry_mode": "packs",
        "pack_count_entered": pack_count,
        "loose_units_entered": loose_units,
        "units_per_pack_snapshot": units_per_pack,
    }, None


def _get_or_create_supplier(name, phone="", notes=""):
    clean_name = (name or "").strip()
    if not clean_name:
        return None
    supplier = Supplier.objects.filter(name__iexact=clean_name).first()
    if supplier:
        changed = False
        if not supplier.is_active:
            supplier.is_active = True
            changed = True
        if phone and not supplier.phone:
            supplier.phone = phone
            changed = True
        if notes and not supplier.notes:
            supplier.notes = notes
            changed = True
        if changed:
            supplier.save()
        return supplier
    return Supplier.objects.create(name=clean_name, phone=phone, notes=notes)


@receipt_access_required
def receipt_list(request):
    query = request.GET.get("q", "").strip()
    receipts = StockReceipt.objects.select_related(
        "created_by", "submitted_by", "applied_by", "supplier_record"
    ).prefetch_related("lines")
    suppliers_qs = Supplier.objects.filter(is_active=True).annotate(
        receipt_count=Count(
            "receipts",
            filter=Q(receipts__status=StockReceipt.STATUS_APPLIED),
            distinct=True,
        ),
        last_receipt_at=Max(
            "receipts__applied_at",
            filter=Q(receipts__status=StockReceipt.STATUS_APPLIED),
        ),
    )
    if query:
        suppliers_qs = suppliers_qs.filter(
            Q(name__icontains=query)
            | Q(phone__icontains=query)
            | Q(notes__icontains=query)
        )
        receipts = receipts.filter(
            Q(reference__icontains=query)
            | Q(supplier__icontains=query)
            | Q(supplier_record__name__icontains=query)
            | Q(supplier_record__phone__icontains=query)
            | Q(supplier_record__notes__icontains=query)
            | Q(invoice_reference__icontains=query)
            | Q(notes__icontains=query)
        )
    suppliers = list(suppliers_qs)
    drafts_by_supplier = {}
    for draft in StockReceipt.objects.filter(
        status=StockReceipt.STATUS_DRAFT, supplier_record__isnull=False
    ).order_by("-created_at"):
        drafts_by_supplier.setdefault(draft.supplier_record_id, draft)
    for sup in suppliers:
        sup.open_draft = drafts_by_supplier.get(sup.pk)
    return render(request, "inventory/receipt_list.html", {
        "receipts": receipts,
        "suppliers": suppliers,
        "query": query,
        "can_receive_stock": has_access(request.user, "receive_stock"),
        "can_manage_suppliers": has_access(request.user, "receive_stock") or has_access(request.user, "manage_suppliers"),
    })


@require_POST
def supplier_create(request):
    if not (has_access(request.user, "receive_stock") or has_access(request.user, "manage_suppliers")):
        messages.error(request, "Access denied. Your account cannot create suppliers.")
        return redirect("receive_stock")
    name = request.POST.get("name", "").strip()
    phone = request.POST.get("phone", "").strip()
    notes = request.POST.get("notes", "").strip()
    if not name:
        messages.error(request, "Enter a supplier name.")
        return redirect("receive_stock")
    supplier = _get_or_create_supplier(name, phone=phone, notes=notes)
    messages.success(request, f"Supplier '{supplier.name}' is saved and ready for deliveries.")
    return redirect("receive_stock")


@receipt_access_required
def supplier_detail(request, supplier_id):
    supplier = get_object_or_404(Supplier, pk=supplier_id)
    can_receive_stock = has_access(request.user, "receive_stock")
    can_manage_suppliers = can_receive_stock or has_access(request.user, "manage_suppliers")
    if request.method == "POST":
        if not can_manage_suppliers:
            messages.error(request, "Access denied. Your account cannot edit suppliers.")
            return redirect("stock_supplier_detail", supplier_id=supplier.pk)
        new_name = request.POST.get("name", "").strip()
        if not new_name:
            messages.error(request, "Supplier name cannot be empty.")
        elif Supplier.objects.filter(name__iexact=new_name).exclude(pk=supplier.pk).exists():
            messages.error(request, f"Another supplier named '{new_name}' already exists.")
        else:
            old_name = supplier.name
            supplier.name = new_name
            supplier.phone = request.POST.get("phone", "").strip()
            supplier.notes = request.POST.get("notes", "").strip()
            supplier.save()
            if old_name != new_name:
                supplier.receipts.update(supplier=new_name)
            messages.success(request, f"Supplier '{supplier.name}' updated.")
        return redirect("stock_supplier_detail", supplier_id=supplier.pk)

    receipts = supplier.receipts.select_related(
        "created_by", "submitted_by", "applied_by"
    ).prefetch_related("lines")
    open_draft = (
        supplier.receipts.filter(status=StockReceipt.STATUS_DRAFT)
        .order_by("-created_at")
        .first()
    )
    return render(request, "inventory/supplier_detail.html", {
        "supplier": supplier,
        "receipts": receipts,
        "open_draft": open_draft,
        "can_receive_stock": can_receive_stock,
        "can_manage_suppliers": can_manage_suppliers,
    })


@permission_required("receive_stock")
@require_POST
def supplier_receive(request, supplier_id):
    supplier = get_object_or_404(Supplier, pk=supplier_id)
    reference = request.POST.get("reference", "").strip()
    invoice_reference = request.POST.get("invoice_reference", "").strip()
    notes = request.POST.get("notes", "").strip()
    force_new = request.POST.get("force_new") == "1"

    if not force_new and not reference and not invoice_reference and not notes:
        existing_empty = (
            StockReceipt.objects.filter(
                supplier_record=supplier,
                status=StockReceipt.STATUS_DRAFT,
                lines__isnull=True,
            )
            .order_by("-created_at")
            .first()
        )
        if existing_empty:
            messages.info(
                request,
                f"Opened existing empty draft '{existing_empty.reference}' for {supplier.name} instead of creating a duplicate.",
            )
            return redirect("stock_receipt_detail", receipt_id=existing_empty.pk)

    if not reference:
        reference = f"{supplier.name} — {timezone.localdate().strftime('%d %b %Y')}"[:180]
    receipt = StockReceipt.objects.create(
        reference=reference,
        supplier=supplier.name,
        supplier_record=supplier,
        invoice_reference=invoice_reference,
        notes=notes,
        created_by=request.user,
    )
    messages.success(request, f"Started delivery '{receipt.reference}' for {supplier.name}. Add the delivered products below.")
    return redirect("stock_receipt_detail", receipt_id=receipt.pk)


@permission_required("receive_stock")
def receipt_create(request):
    if request.method == "POST":
        reference = request.POST.get("reference", "").strip()
        supplier_id = request.POST.get("supplier_id", "").strip()
        supplier_name = request.POST.get("supplier", "").strip()
        supplier_obj = None
        if supplier_id and supplier_id.isdigit():
            supplier_obj = Supplier.objects.filter(pk=int(supplier_id)).first()
            if supplier_obj:
                supplier_name = supplier_obj.name
        elif supplier_name:
            supplier_obj = _get_or_create_supplier(supplier_name)
            if supplier_obj:
                supplier_name = supplier_obj.name

        if not reference and supplier_name:
            reference = f"{supplier_name} — {timezone.localdate().strftime('%d %b %Y')}"[:180]

        if not reference:
            messages.error(request, "Enter a delivery or receipt reference.")
        else:
            receipt = StockReceipt.objects.create(
                reference=reference,
                supplier=supplier_name,
                supplier_record=supplier_obj,
                invoice_reference=request.POST.get("invoice_reference", "").strip(),
                notes=request.POST.get("notes", "").strip(),
                created_by=request.user,
            )
            messages.success(request, "Stock receipt created. Add the products that were delivered.")
            return redirect("stock_receipt_detail", receipt_id=receipt.pk)

    suppliers = Supplier.objects.filter(is_active=True)
    return render(request, "inventory/receipt_create.html", {"suppliers": suppliers})


@receipt_access_required
def receipt_detail(request, receipt_id):
    receipt = get_object_or_404(
        StockReceipt.objects.select_related(
            "created_by", "submitted_by", "applied_by", "supplier_record"
        ),
        pk=receipt_id,
    )
    lines = receipt.lines.select_related("product", "entered_by", "approved_by").all()
    unapproved_count = lines.exclude(status=StockReceiptLine.STATUS_APPROVED).count()

    active_stocktake_products = set()
    if receipt.status == StockReceipt.STATUS_SUBMITTED:
        active_stocktake_products = set(
            receipt.lines.filter(
                product__stocktake_counts__session__status__in=[
                    StocktakeSession.STATUS_DRAFT,
                    StocktakeSession.STATUS_COUNTING,
                    StocktakeSession.STATUS_REVIEW,
                ]
            ).values_list("product_id", flat=True)
        )

    return render(
        request,
        "inventory/receipt_detail.html",
        {
            "receipt": receipt,
            "lines": lines,
            "unapproved_count": unapproved_count,
            "approvable_priced_count": lines.exclude(status=StockReceiptLine.STATUS_APPROVED).filter(
                product__selling_price__gt=0
            ).count(),
            "unpriced_products": unpriced_in_receipt(receipt),
            "can_receive_stock": has_access(request.user, "receive_stock"),
            "can_review": has_access(request.user, "review_stock_receipts"),
            "can_bulk_approve": (
                has_access(request.user, "review_stock_receipts")
                or has_access(request.user, "bulk_approve_stock_receipts")
            ),
            "can_apply": has_access(request.user, "apply_stock_receipts"),
            "can_create_products": has_access(request.user, "create_products"),
            "can_change_cost": has_access(request.user, "change_cost_price"),
            "can_change_selling_price": has_access(request.user, "change_selling_price"),
            "can_edit_products": has_access(request.user, "edit_products"),
            "active_stocktake_products": active_stocktake_products,
        },
    )


@permission_required("receive_stock")
@require_POST
@transaction.atomic
def receipt_add_line(request, receipt_id):
    receipt = get_object_or_404(StockReceipt.objects.select_for_update(), pk=receipt_id)
    if receipt.status != StockReceipt.STATUS_DRAFT:
        messages.error(request, "This receipt has already been submitted and can no longer be edited.")
        return redirect("stock_receipt_detail", receipt_id=receipt.pk)

    barcode = request.POST.get("barcode", "").strip()
    product = Product.objects.filter(barcode=barcode, is_active=True).first() if barcode else None

    if product is None:
        if not has_access(request.user, "create_products"):
            messages.error(request, "Product not found. Your account cannot create new products.")
            return redirect("stock_receipt_detail", receipt_id=receipt.pk)

        name = request.POST.get("name", "").strip()
        if not name:
            messages.error(request, "For a new product, enter the product name.")
            return redirect("stock_receipt_detail", receipt_id=receipt.pk)

        if not barcode:
            barcode = f"MANUAL-{uuid4().hex[:12].upper()}"
        elif Product.objects.filter(barcode=barcode).exists():
            messages.error(request, "That barcode belongs to an existing inactive product. Reactivate or edit that product instead.")
            return redirect("stock_receipt_detail", receipt_id=receipt.pk)

        try:
            selling_price = Decimal(request.POST.get("selling_price", "0") or "0")
            cost_price = Decimal(request.POST.get("cost_price", "0") or "0")
            pack_price_raw = str(request.POST.get("pack_selling_price", "") or "").strip()
            pack_selling_price = Decimal(pack_price_raw) if pack_price_raw else None
        except InvalidOperation:
            messages.error(request, "Enter valid product prices.")
            return redirect("stock_receipt_detail", receipt_id=receipt.pk)

        if selling_price < 0 or cost_price < 0 or (pack_selling_price is not None and pack_selling_price < 0):
            messages.error(request, "Product prices cannot be negative.")
            return redirect("stock_receipt_detail", receipt_id=receipt.pk)

        units_per_pack, pack_error = _parse_optional_pack_size(request.POST.get("units_per_pack"))
        if pack_error:
            messages.error(request, pack_error)
            return redirect("stock_receipt_detail", receipt_id=receipt.pk)
        if pack_selling_price is not None and not units_per_pack:
            messages.error(request, "Set Units per pack before setting a pack selling price.")
            return redirect("stock_receipt_detail", receipt_id=receipt.pk)

        category = None
        category_name = request.POST.get("category", "").strip()
        if category_name:
            category, _ = Category.objects.get_or_create(name=category_name)

        product = Product.objects.create(
            name=name,
            barcode=barcode,
            variant=request.POST.get("variant", "").strip(),
            category=category,
            cost_price=cost_price if has_access(request.user, "change_cost_price") else Decimal("0.00"),
            selling_price=selling_price,
            units_per_pack=units_per_pack,
            pack_selling_price=pack_selling_price,
            reorder_level=max(0, int(request.POST.get("reorder_level", "5") or "5")),
        )
    else:
        units_per_pack, pack_error = _parse_optional_pack_size(
            request.POST.get("units_per_pack"),
            product.units_per_pack,
        )
        if pack_error:
            messages.error(request, pack_error)
            return redirect("stock_receipt_detail", receipt_id=receipt.pk)
        if units_per_pack != product.units_per_pack:
            if not has_access(request.user, "edit_products"):
                messages.error(request, "You do not have permission to change this product's pack size.")
                return redirect("stock_receipt_detail", receipt_id=receipt.pk)
            product.units_per_pack = units_per_pack
            product.save(update_fields=["units_per_pack", "updated_at"])

    quantity, pack_entry, quantity_error = _parse_receipt_quantity(request.POST, product.units_per_pack)
    if quantity_error:
        messages.error(request, quantity_error)
        return redirect("stock_receipt_detail", receipt_id=receipt.pk)

    line_action = (request.POST.get("line_action") or "add").strip().lower()
    if line_action not in {"add", "set"}:
        line_action = "add"

    line, created = StockReceiptLine.objects.get_or_create(
        receipt=receipt,
        product=product,
        defaults={
            "quantity_received": quantity,
            **pack_entry,
            "note": request.POST.get("note", "").strip()[:240],
            "entered_by": request.user,
        },
    )
    if not created:
        if line_action == "set":
            line.quantity_received = quantity
            line.count_entry_mode = pack_entry["count_entry_mode"]
            line.pack_count_entered = pack_entry["pack_count_entered"]
            line.loose_units_entered = pack_entry["loose_units_entered"]
            line.units_per_pack_snapshot = pack_entry["units_per_pack_snapshot"]
            line.note = request.POST.get("note", "").strip()[:240]
        else:
            line.quantity_received += quantity
            if (
                line.count_entry_mode == "packs"
                and pack_entry["count_entry_mode"] == "packs"
                and line.units_per_pack_snapshot == pack_entry["units_per_pack_snapshot"]
            ):
                units = line.units_per_pack_snapshot
                pack_total = (line.pack_count_entered or 0) + (pack_entry["pack_count_entered"] or 0)
                loose_total = (line.loose_units_entered or 0) + (pack_entry["loose_units_entered"] or 0)
                extra_packs, loose_total = divmod(loose_total, units)
                line.pack_count_entered = pack_total + extra_packs
                line.loose_units_entered = loose_total
            else:
                line.count_entry_mode = "units"
                line.pack_count_entered = None
                line.loose_units_entered = None
                line.units_per_pack_snapshot = None
            note = request.POST.get("note", "").strip()
            if note:
                line.note = note[:240]
        line.status = StockReceiptLine.STATUS_PENDING
        line.approved_quantity = None
        line.approved_by = None
        line.approved_at = None
        line.entered_by = request.user
        line.save(update_fields=[
            "quantity_received", "count_entry_mode", "pack_count_entered",
            "loose_units_entered", "units_per_pack_snapshot", "note", "status",
            "approved_quantity", "approved_by", "approved_at", "entered_by", "updated_at",
        ])

    messages.success(
        request,
        f"{product.name}: {'added' if created else 'updated'} to {line.quantity_received} units pending approval.",
    )
    return redirect("stock_receipt_detail", receipt_id=receipt.pk)


@permission_required("receive_stock")
@require_POST
def receipt_remove_line(request, receipt_id, line_id):
    receipt = get_object_or_404(StockReceipt, pk=receipt_id)
    if receipt.status != StockReceipt.STATUS_DRAFT:
        messages.error(request, "Submitted receipts cannot be edited.")
        return redirect("stock_receipt_detail", receipt_id=receipt.pk)

    line = get_object_or_404(StockReceiptLine, pk=line_id, receipt=receipt)
    name = line.product.name
    line.delete()
    messages.success(request, f"{name} removed from the draft receipt.")
    return redirect("stock_receipt_detail", receipt_id=receipt.pk)


@permission_required("receive_stock")
@require_POST
@transaction.atomic
def receipt_submit(request, receipt_id):
    receipt = get_object_or_404(StockReceipt.objects.select_for_update(), pk=receipt_id)
    if receipt.status != StockReceipt.STATUS_DRAFT:
        messages.error(request, "Only draft receipts can be submitted.")
    elif not receipt.lines.exists():
        messages.error(request, "Add at least one delivered product before submitting.")
    else:
        receipt.lines.update(
            status=StockReceiptLine.STATUS_PENDING,
            approved_quantity=None,
            approved_by=None,
            approved_at=None,
        )
        receipt.status = StockReceipt.STATUS_SUBMITTED
        receipt.submitted_by = request.user
        receipt.submitted_at = timezone.now()
        receipt.save(update_fields=["status", "submitted_by", "submitted_at"])
        messages.success(request, "Receipt submitted. Live stock has not changed; it is awaiting approval.")
    return redirect("stock_receipt_detail", receipt_id=receipt.pk)


@permission_required("review_stock_receipts")
@require_POST
def receipt_review_line(request, receipt_id, line_id):
    receipt = get_object_or_404(StockReceipt, pk=receipt_id, status=StockReceipt.STATUS_SUBMITTED)
    line = get_object_or_404(StockReceiptLine, pk=line_id, receipt=receipt)

    try:
        approved = int(request.POST.get("approved_quantity", line.quantity_received))
    except (TypeError, ValueError):
        approved = -1

    if approved < 0:
        messages.error(request, "Approved quantity cannot be negative.")
        return redirect("stock_receipt_detail", receipt_id=receipt.pk)

    if not line.product.selling_price:
        messages.error(request, price_block_message([line.product]))
        return redirect("stock_receipt_detail", receipt_id=receipt.pk)

    line.approved_quantity = approved
    line.status = StockReceiptLine.STATUS_APPROVED
    line.approved_by = request.user
    line.approved_at = timezone.now()
    line.save(update_fields=["approved_quantity", "status", "approved_by", "approved_at", "updated_at"])
    messages.success(request, f"{line.product.name} approved at {approved} units.")
    return redirect("stock_receipt_detail", receipt_id=receipt.pk)


@require_POST
@transaction.atomic
def receipt_approve_all(request, receipt_id):
    if not (
        has_access(request.user, "review_stock_receipts")
        or has_access(request.user, "bulk_approve_stock_receipts")
    ):
        messages.error(request, "Access denied. This staff account does not have the required permission.")
        return redirect("stock_receipt_detail", receipt_id=receipt_id)
    receipt = get_object_or_404(
        StockReceipt.objects.select_for_update(),
        pk=receipt_id,
        status=StockReceipt.STATUS_SUBMITTED,
    )
    pending_lines = list(
        receipt.lines.select_for_update()
        .select_related("product")
        .exclude(status=StockReceiptLine.STATUS_APPROVED)
    )
    now = timezone.now()
    approved_num = 0
    skipped_unpriced = 0
    for line in pending_lines:
        if not line.product.selling_price:
            skipped_unpriced += 1
            continue
        line.approved_quantity = line.approved_quantity if line.approved_quantity is not None else line.quantity_received
        line.status = StockReceiptLine.STATUS_APPROVED
        line.approved_by = request.user
        line.approved_at = now
        line.save(update_fields=["approved_quantity", "status", "approved_by", "approved_at", "updated_at"])
        approved_num += 1

    suffix = f" Skipped {skipped_unpriced} unpriced line(s)." if skipped_unpriced else ""
    if approved_num > 0:
        messages.success(request, f"Approved {approved_num} priced receipt line(s).{suffix}")
    else:
        messages.warning(request, f"No priced receipt lines were eligible for bulk approval.{suffix}")
    return redirect("stock_receipt_detail", receipt_id=receipt.pk)


@permission_required("apply_stock_receipts")
@require_POST
@transaction.atomic
def receipt_apply(request, receipt_id):
    receipt = get_object_or_404(
        StockReceipt.objects.select_for_update(),
        pk=receipt_id,
        status=StockReceipt.STATUS_SUBMITTED,
    )
    lines = list(
        receipt.lines.select_for_update().select_related("product").all()
    )

    if any(line.status != StockReceiptLine.STATUS_APPROVED for line in lines):
        messages.error(request, "Approve every receipt line before applying it.")
        return redirect("stock_receipt_detail", receipt_id=receipt.pk)

    missing_price = unpriced_in_receipt(receipt)
    if missing_price.exists():
        messages.error(request, price_block_message(missing_price))
        return redirect("stock_receipt_detail", receipt_id=receipt.pk)

    active_conflicts = [
        line.product.name
        for line in lines
        if line.product.stocktake_counts.filter(
            session__status__in=[
                StocktakeSession.STATUS_DRAFT,
                StocktakeSession.STATUS_COUNTING,
                StocktakeSession.STATUS_REVIEW,
            ]
        ).exists()
    ]
    if active_conflicts:
        names = ", ".join(active_conflicts[:5])
        suffix = "…" if len(active_conflicts) > 5 else ""
        messages.error(
            request,
            f"Cannot apply this receipt while an active stocktake includes: {names}{suffix}. "
            "Keep the receipt pending and apply it after that stocktake is applied or cancelled.",
        )
        return redirect("stock_receipt_detail", receipt_id=receipt.pk)

    movements = 0
    for line in lines:
        quantity = line.approved_quantity or 0
        if quantity <= 0:
            continue
        note_bits = [f"Stock receipt #{receipt.pk}: {receipt.reference}"]
        if receipt.supplier:
            note_bits.append(receipt.supplier)
        if receipt.invoice_reference:
            note_bits.append(f"Invoice {receipt.invoice_reference}")
        StockMovement.objects.create(
            product=line.product,
            actor=request.user,
            movement_type=StockMovement.RECEIVE,
            quantity=quantity,
            note=" | ".join(note_bits)[:240],
        )
        movements += 1

    receipt.status = StockReceipt.STATUS_APPLIED
    receipt.applied_by = request.user
    receipt.applied_at = timezone.now()
    receipt.save(update_fields=["status", "applied_by", "applied_at"])
    messages.success(request, f"Receipt applied. {movements} product stock balances increased.")
    return redirect("stock_receipt_detail", receipt_id=receipt.pk)


@permission_required("apply_stock_receipts")
@require_POST
@transaction.atomic
def receipt_quick_apply(request, receipt_id):
    receipt = get_object_or_404(
        StockReceipt.objects.select_for_update(),
        pk=receipt_id,
        status__in=[StockReceipt.STATUS_DRAFT, StockReceipt.STATUS_SUBMITTED],
    )
    lines = list(
        receipt.lines.select_for_update().select_related("product").all()
    )
    if not lines:
        messages.error(request, "Add at least one delivered product before applying.")
        return redirect("stock_receipt_detail", receipt_id=receipt.pk)

    missing_price = unpriced_in_receipt(receipt)
    if missing_price.exists():
        messages.error(request, price_block_message(missing_price))
        return redirect("stock_receipt_detail", receipt_id=receipt.pk)

    active_conflicts = [
        line.product.name
        for line in lines
        if line.product.stocktake_counts.filter(
            session__status__in=[
                StocktakeSession.STATUS_DRAFT,
                StocktakeSession.STATUS_COUNTING,
                StocktakeSession.STATUS_REVIEW,
            ]
        ).exists()
    ]
    if active_conflicts:
        names = ", ".join(active_conflicts[:5])
        suffix = "…" if len(active_conflicts) > 5 else ""
        messages.error(
            request,
            f"Cannot apply this receipt while an active stocktake includes: {names}{suffix}. "
            "Keep the receipt pending and apply it after that stocktake is applied or cancelled.",
        )
        return redirect("stock_receipt_detail", receipt_id=receipt.pk)

    now = timezone.now()
    for line in lines:
        if line.status != StockReceiptLine.STATUS_APPROVED:
            line.approved_quantity = (
                line.approved_quantity
                if line.approved_quantity is not None
                else line.quantity_received
            )
            line.status = StockReceiptLine.STATUS_APPROVED
            line.approved_by = request.user
            line.approved_at = now
            line.save(update_fields=[
                "approved_quantity", "status", "approved_by", "approved_at", "updated_at",
            ])

    movements = 0
    for line in lines:
        quantity = line.approved_quantity or 0
        if quantity <= 0:
            continue
        note_bits = [f"Stock receipt #{receipt.pk}: {receipt.reference}"]
        if receipt.supplier:
            note_bits.append(receipt.supplier)
        if receipt.invoice_reference:
            note_bits.append(f"Invoice {receipt.invoice_reference}")
        StockMovement.objects.create(
            product=line.product,
            actor=request.user,
            movement_type=StockMovement.RECEIVE,
            quantity=quantity,
            note=" | ".join(note_bits)[:240],
        )
        movements += 1

    update_fields = ["status", "applied_by", "applied_at"]
    if receipt.status == StockReceipt.STATUS_DRAFT:
        receipt.submitted_by = request.user
        receipt.submitted_at = now
        update_fields.extend(["submitted_by", "submitted_at"])
    receipt.status = StockReceipt.STATUS_APPLIED
    receipt.applied_by = request.user
    receipt.applied_at = now
    receipt.save(update_fields=update_fields)
    messages.success(
        request,
        f"Receipt approved and applied directly. {movements} product stock balances increased.",
    )
    return redirect("stock_receipt_detail", receipt_id=receipt.pk)


@permission_required("receive_stock")
@require_POST
@transaction.atomic
def receipt_discard(request, receipt_id):
    receipt = get_object_or_404(StockReceipt.objects.select_for_update(), pk=receipt_id)
    if receipt.status != StockReceipt.STATUS_DRAFT:
        messages.error(request, "Only draft receipts can be discarded.")
        return redirect("stock_receipt_detail", receipt_id=receipt.pk)
    supplier_id = receipt.supplier_record_id
    ref = receipt.reference
    receipt.delete()
    messages.success(request, f"Draft receipt '{ref}' discarded.")
    if supplier_id:
        return redirect("stock_supplier_detail", supplier_id=supplier_id)
    return redirect("receive_stock")
