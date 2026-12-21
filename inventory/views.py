from functools import wraps
import csv
import json
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.models import User
from django.db import transaction
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST

from .access_control import can_view_sale, has_access, is_granularly_configured
from .forms import (
    AddToCartForm, CheckoutForm, ProductForm, ReceiveStockForm,
    StoreSettingsForm, CustomerForm, CategoryForm, StaffForm
)
from .models import AuditLog, Product, Sale, SaleItem, StockMovement, StockReceipt, StockReceiptLine, Customer, StoreSettings, Category, BackupLog, UserProfile
from .stocktake_models import StocktakeCount, StocktakeSession


from django.contrib.auth.views import redirect_to_login


def role_required(allowed_roles):
    """Legacy role gate, kept only for accounts that predate granular permissions.

    Accounts configured in the permission editor are enforced by
    GranularPermissionMiddleware and the per-view permission checks instead, so
    this decorator must not second-guess them: their profile role is not a
    meaningful access level.
    """
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped_view(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path())
            if request.user.is_superuser or is_granularly_configured(request.user):
                return view_func(request, *args, **kwargs)
            role = getattr(request.user, "role", UserProfile.ROLE_CASHIER)
            if role in allowed_roles:
                return view_func(request, *args, **kwargs)
            messages.error(request, "Access denied. You do not have permission to view that page.")
            if role == UserProfile.ROLE_CASHIER:
                return redirect("pos")
            elif role == UserProfile.ROLE_STOCK_CLERK:
                return redirect("receive_stock")
            return redirect("dashboard")
        return _wrapped_view
    return decorator


def _cart(request):
    return request.session.setdefault("cart", {})


def _cart_key(barcode, sale_unit="unit"):
    return f"{barcode}::{sale_unit}"


def _split_cart_key(key):
    if "::" in key:
        barcode, sale_unit = key.rsplit("::", 1)
        return barcode, sale_unit if sale_unit in {"unit", "pack"} else "unit"
    return key, "unit"


def _cart_lines(cart):
    cart_rows = [(_split_cart_key(key), quantity, key) for key, quantity in cart.items()]
    barcodes = {barcode for (barcode, _sale_unit), _quantity, _key in cart_rows}
    products = Product.objects.filter(barcode__in=barcodes, is_active=True)
    product_map = {product.barcode: product for product in products}
    lines = []
    total = Decimal("0.00")

    for (barcode, sale_unit), sale_quantity, cart_key in cart_rows:
        product = product_map.get(barcode)
        if not product:
            continue
        if sale_unit == "pack":
            if not product.units_per_pack:
                continue
            quantity = sale_quantity * product.units_per_pack
            unit_price = product.effective_pack_selling_price
            units_per_pack_snapshot = product.units_per_pack
        else:
            quantity = sale_quantity
            unit_price = product.selling_price
            units_per_pack_snapshot = None
        line_total = unit_price * sale_quantity
        total += line_total
        lines.append({
            "product": product,
            "quantity": quantity,
            "sale_quantity": sale_quantity,
            "sale_unit": sale_unit,
            "units_per_pack_snapshot": units_per_pack_snapshot,
            "unit_price": unit_price,
            "line_total": line_total,
            "cart_key": cart_key,
        })

    return lines, total


@role_required([UserProfile.ROLE_ADMIN])
def dashboard(request):
    products = list(Product.objects.with_stock())
    stock_values = [product.stock_valuation for product in products]
    can_view_valuation = has_access(request.user, "view_stock_valuation")
    can_open_stocktakes = any(
        has_access(request.user, code)
        for code in ("view_assigned_stocktakes", "view_all_stocktake_zones", "review_stocktake_counts", "apply_stocktakes")
    )
    can_open_receipts = any(
        has_access(request.user, code)
        for code in ("receive_stock", "review_stock_receipts", "apply_stock_receipts")
    )
    can_change_selling_price = has_access(request.user, "change_selling_price")

    open_sessions = (
        StocktakeSession.objects.filter(
            status__in=[
                StocktakeSession.STATUS_DRAFT,
                StocktakeSession.STATUS_COUNTING,
                StocktakeSession.STATUS_REVIEW,
            ],
            counts__isnull=False,
        )
        .distinct()
        .order_by("-created_at")
    )
    from .stocktake_issues import analyze_session_issues
    pending_stocktakes = []
    for session in open_sessions:
        counts = list(session.counts.select_related("product"))
        unpriced_ids = {c.product_id for c in counts if c.product.selling_price == 0}
        est_val = sum(
            (
                c.product.valuation_for_quantity(
                    c.approved_good_quantity if c.status == StocktakeCount.STATUS_APPROVED else c.good_quantity
                )
                for c in counts
            ),
            Decimal("0.00"),
        )
        issue_summary = analyze_session_issues(session)
        pending_stocktakes.append({
            "id": session.pk,
            "name": session.name,
            "status_display": session.get_status_display(),
            "product_count": len({c.product_id for c in counts}),
            "total_units": sum(c.good_quantity for c in counts),
            "unapproved_count": sum(1 for c in counts if c.status != StocktakeCount.STATUS_APPROVED),
            "unpriced_count": len(unpriced_ids),
            "issue_count": issue_summary["total_issues"],
            "flagged_issue_count": issue_summary["flagged_count"],
            "estimated_value": est_val,
        })

    open_receipts = (
        StockReceipt.objects.filter(
            status__in=[StockReceipt.STATUS_DRAFT, StockReceipt.STATUS_SUBMITTED],
            lines__isnull=False,
        )
        .distinct()
        .order_by("-created_at")
    )
    pending_receipts = []
    for receipt in open_receipts:
        lines = list(receipt.lines.select_related("product"))
        unpriced_ids = {line.product_id for line in lines if line.product.selling_price == 0}
        est_val = sum(
            (
                line.product.valuation_for_quantity(
                    line.approved_quantity if line.approved_quantity is not None else line.quantity_received
                )
                for line in lines
            ),
            Decimal("0.00"),
        )
        pending_receipts.append({
            "id": receipt.pk,
            "reference": receipt.reference,
            "status_display": receipt.get_status_display(),
            "line_count": len(lines),
            "total_units": sum(
                line.approved_quantity if line.approved_quantity is not None else line.quantity_received
                for line in lines
            ),
            "unapproved_count": sum(1 for line in lines if line.status != StockReceiptLine.STATUS_APPROVED),
            "unpriced_count": len(unpriced_ids),
            "estimated_value": est_val,
        })

    context = {
        "product_count": len(products),
        "low_stock_count": sum(1 for product in products if product.is_low_stock),
        "sale_count": Sale.objects.filter(status=Sale.STATUS_COMPLETED).count(),
        "stock_value": sum(stock_values, Decimal("0.00")),
        "can_view_valuation": can_view_valuation,
        "can_open_stocktakes": can_open_stocktakes,
        "can_open_receipts": can_open_receipts,
        "can_change_selling_price": can_change_selling_price,
        "pending_stocktakes": pending_stocktakes,
        "pending_receipts": pending_receipts,
        "recent_movements": StockMovement.objects.select_related("product")[:8],
        "pos_stock_override_mode": StoreSettings.get_solo().pos_stock_override_mode,
        "recent_pos_overrides": AuditLog.objects.filter(object_type="inventory.posstockoverride").order_by("-created_at")[:10],
    }
    return render(request, "inventory/dashboard.html", context)


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
def product_list(request):
    query = request.GET.get("q", "").strip()
    products = Product.objects.select_related("category").with_stock()
    if query:
        products = products.filter(name__icontains=query) | products.filter(barcode__icontains=query)

    products = list(products)
    pending_session = (
        StocktakeSession.objects.filter(
            status__in=[
                StocktakeSession.STATUS_DRAFT,
                StocktakeSession.STATUS_COUNTING,
                StocktakeSession.STATUS_REVIEW,
            ],
            counts__isnull=False,
        )
        .distinct()
        .order_by("-created_at")
        .first()
    )
    if pending_session:
        pending_by_product = {
            row["product_id"]: row["pending_quantity"] or 0
            for row in pending_session.counts.values("product_id").annotate(
                pending_quantity=Sum("approved_good_quantity")
            )
        }
        for product in products:
            product.pending_stocktake_quantity = pending_by_product.get(product.pk)
    else:
        for product in products:
            product.pending_stocktake_quantity = None

    return render(
        request,
        "inventory/product_list.html",
        {
            "products": products,
            "query": query,
            "pending_stocktake_session": pending_session,
            "can_create_products": has_access(request.user, "create_products"),
            "can_edit_products": has_access(request.user, "edit_products"),
            "can_toggle_products": has_access(request.user, "toggle_products"),
            "can_delete_products": has_access(request.user, "delete_products"),
            "can_change_selling_price": has_access(request.user, "change_selling_price"),
            "can_open_receipts": any(
                has_access(request.user, code)
                for code in ("receive_stock", "review_stock_receipts", "apply_stock_receipts")
            ),
            "can_view_stock": has_access(request.user, "view_stock"),
        },
    )


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
def product_create(request):
    from .permission_middleware import RECEIPT_ENTRY_PERMISSIONS, STOCKTAKE_ENTRY_PERMISSIONS

    form = ProductForm(request.POST or None, request.FILES or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        product = form.save()
        messages.success(
            request,
            f"Product '{product.name}' created. Add stock through a Supplier Receipt or Stocktake.",
        )
        return redirect("product_list")
    return render(
        request,
        "inventory/product_form.html",
        {
            "form": form,
            "title": "Add Product",
            "can_open_receipts": any(has_access(request.user, code) for code in RECEIPT_ENTRY_PERMISSIONS),
            "can_open_stocktakes": any(has_access(request.user, code) for code in STOCKTAKE_ENTRY_PERMISSIONS),
        },
    )


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
def product_update(request, pk):
    product = get_object_or_404(Product, pk=pk)
    form = ProductForm(request.POST or None, request.FILES or None, instance=product)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Product '{product.name}' updated.")
        return redirect("product_list")
    return render(request, "inventory/product_form.html", {"form": form, "title": f"Edit Product: {product.name}"})


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
@require_POST
def product_toggle_active(request, pk):
    product = get_object_or_404(Product, pk=pk)
    product.is_active = not product.is_active
    product.save(update_fields=["is_active", "updated_at"])
    state = "activated" if product.is_active else "deactivated"
    messages.success(request, f"{product.name} {state}.")
    return redirect("product_list")


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
def receive_stock(request):
    product = None
    form = ReceiveStockForm(user=request.user)
    is_new_unregistered = False

    if request.method == "POST":
        form = ReceiveStockForm(request.POST, user=request.user)
        if form.is_valid():
            barcode = form.cleaned_data["barcode"]
            quantity = form.cleaned_data["quantity"]
            note = form.cleaned_data.get("note", "")

            product = Product.objects.filter(barcode=barcode, is_active=True).first()
            if not product and not has_access(request.user, "create_products"):
                messages.error(request, "That barcode is not in the catalogue, and your account cannot create products. Ask a colleague who can.")
                return redirect("receive_stock")
            if not product:
                cat = form.cleaned_data.get("category")
                new_cat_name = form.cleaned_data.get("new_category", "").strip()
                if new_cat_name:
                    cat, _ = Category.objects.get_or_create(name=new_cat_name)

                product = Product.objects.create(
                    barcode=barcode,
                    name=form.cleaned_data["name"].strip(),
                    variant=form.cleaned_data.get("variant", "").strip(),
                    category=cat,
                    cost_price=(form.cleaned_data.get("cost_price") or Decimal("0.00"))
                    if has_access(request.user, "change_cost_price") else Decimal("0.00"),
                    selling_price=form.cleaned_data["selling_price"],
                    reorder_level=form.cleaned_data.get("reorder_level") or 5,
                )
                messages.success(request, f"New product '{product.name}' created.")

            StockMovement.objects.create(
                product=product,
                movement_type=StockMovement.RECEIVE,
                quantity=quantity,
                note=note or "Stock received",
            )
            messages.success(request, f"Added {quantity} units to {product.name}.")
            return redirect("receive_stock")
        else:
            barcode = request.POST.get("barcode", "").strip()
            if barcode and not Product.objects.filter(barcode=barcode, is_active=True).exists():
                is_new_unregistered = True

    barcode = request.GET.get("barcode", "").strip()
    if barcode:
        product = Product.objects.filter(barcode=barcode, is_active=True).first()
        if not product:
            is_new_unregistered = True
        form = ReceiveStockForm(initial={"barcode": barcode, "quantity": 1}, user=request.user)

    return render(
        request,
        "inventory/receive_stock.html",
        {"form": form, "product": product, "is_new_unregistered": is_new_unregistered},
    )


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_CASHIER])
def pos(request):
    lines, total = _cart_lines(_cart(request))
    settings = StoreSettings.get_solo()
    customers = Customer.objects.all()
    
    default_tax_rate = Decimal("0.00")
    enable_tax = False
    if settings:
        default_tax_rate = settings.default_tax_rate
        enable_tax = settings.enable_tax

    from .pos_override_views import approvers_with_pin
    from .pos_price_flag_views import price_approvers_with_pin

    pin_approvers = [
        {"id": u.pk, "label": u.get_full_name() or u.username}
        for u in approvers_with_pin()
    ]
    price_pin_approvers = [
        {"id": u.pk, "label": u.get_full_name() or u.username}
        for u in price_approvers_with_pin()
    ]
    context = {
        "lines": lines,
        "total": total,
        "add_form": AddToCartForm(),
        "checkout_form": CheckoutForm(initial={"amount_paid": total, "tax_rate": default_tax_rate}),
        "customers": customers,
        "settings": settings,
        "default_tax_rate": default_tax_rate,
        "enable_tax": enable_tax,
        "pos_stock_override_mode": settings.pos_stock_override_mode if settings else StoreSettings.OVERRIDE_STRICT,
        "can_override_stock": has_access(request.user, "override_insufficient_stock"),
        "can_change_selling_price": has_access(request.user, "change_selling_price"),
        "can_edit_products": has_access(request.user, "edit_products"),
        "pin_approvers": pin_approvers,
        "price_pin_approvers": price_pin_approvers,
    }
    return render(request, "inventory/pos.html", context)


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_CASHIER])
@require_POST
def pos_add(request):
    form = AddToCartForm(request.POST)
    if not form.is_valid():
        messages.error(request, "; ".join(error for errors in form.errors.values() for error in errors))
        return redirect("pos")
    barcode = form.cleaned_data["barcode"]
    sale_quantity = form.cleaned_data["quantity"]
    sale_unit = form.cleaned_data.get("sale_unit") or "unit"
    product = Product.objects.get(barcode=barcode, is_active=True)
    base_to_add = sale_quantity * product.units_per_pack if sale_unit == "pack" else sale_quantity
    cart = _cart(request)
    current_base = sum(
        line["quantity"]
        for line in _cart_lines(cart)[0]
        if line["product"].barcode == barcode
    )
    if current_base + base_to_add > product.stock_on_hand:
        messages.error(request, f"Only {product.stock_on_hand} base units of {product.name} are in stock.")
        return redirect("pos")
    key = _cart_key(barcode, sale_unit)
    cart[key] = cart.get(key, 0) + sale_quantity
    request.session.modified = True
    return redirect("pos")


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_CASHIER])
@require_POST
def pos_remove(request, barcode):
    cart = _cart(request)
    if barcode in cart:
        del cart[barcode]
        request.session.modified = True
    return redirect("pos")


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_CASHIER])
@require_POST
def pos_clear(request):
    request.session["cart"] = {}
    return redirect("pos")


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_CASHIER])
@require_POST
@transaction.atomic
def pos_checkout(request):
    lines, subtotal = _cart_lines(_cart(request))
    if not lines:
        messages.error(request, "Cart is empty.")
        return redirect("pos")

    form = CheckoutForm(request.POST)
    if not form.is_valid():
        messages.error(request, "; ".join(error for errors in form.errors.values() for error in errors))
        return redirect("pos")

    barcodes = {line["product"].barcode for line in lines}
    locked = Product.objects.select_for_update().in_bulk(barcodes, field_name="barcode")

    requested_by_product = {}
    for line in lines:
        product = locked[line["product"].barcode]
        line["product"] = product
        requested_by_product[product.barcode] = requested_by_product.get(product.barcode, 0) + line["quantity"]

    for barcode, requested_quantity in requested_by_product.items():
        product = locked[barcode]
        if requested_quantity > product.stock_on_hand:
            messages.error(
                request,
                f"Not enough stock for {product.name}. Requested {requested_quantity}; available {product.stock_on_hand}.",
            )
            return redirect("pos")

    discount_amount = form.cleaned_data.get("discount_amount") or Decimal("0.00")
    tax_rate = form.cleaned_data.get("tax_rate") or Decimal("0.00")
    customer = form.cleaned_data.get("customer")

    if discount_amount > subtotal:
        messages.error(request, "Discount cannot exceed cart subtotal.")
        return redirect("pos")

    if discount_amount and not has_access(request.user, "apply_discount"):
        messages.error(request, "Your account is not allowed to apply discounts.")
        return redirect("pos")

    taxable_amount = subtotal - discount_amount
    tax_amount = taxable_amount * (tax_rate / Decimal("100.00"))
    final_total = taxable_amount + tax_amount

    amount_paid = form.cleaned_data["amount_paid"]
    if amount_paid < final_total:
        messages.error(request, f"Amount paid cannot be less than the sale total of {final_total}.")
        return redirect("pos")

    sale = Sale.objects.create(
        cashier_name=form.cleaned_data["cashier_name"] or request.user.get_full_name() or request.user.username,
        customer=customer,
        total=final_total,
        amount_paid=amount_paid,
        discount_amount=discount_amount,
        tax_rate=tax_rate,
        tax_amount=tax_amount,
    )
    for line in lines:
        product = line["product"]
        quantity = line["quantity"]
        SaleItem.objects.create(
            sale=sale,
            product=product,
            quantity=quantity,
            sale_unit=line["sale_unit"],
            sale_quantity=line["sale_quantity"],
            units_per_pack_snapshot=line["units_per_pack_snapshot"],
            unit_price=line["unit_price"],
            line_total=line["line_total"],
        )
        StockMovement.objects.create(
            product=product,
            movement_type=StockMovement.SALE,
            quantity=-quantity,
            note=f"Sale #{sale.pk} | {line['sale_quantity']} {line['sale_unit']}(s)",
        )
    request.session["cart"] = {}
    request.session["autoprint_sale_id"] = sale.pk
    messages.success(request, f"Sale #{sale.pk} completed. Change: {sale.change_due}.")
    return redirect("sale_receipt", sale_id=sale.pk)


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_CASHIER])
def sale_list(request):
    """List sales the account is allowed to see, so a receipt can be reopened later.

    Without this page, a completed sale was only reachable at the moment of
    checkout or reversal; there was no way to look one up afterwards to reprint
    it or answer a customer's question about it.
    """
    sales = Sale.objects.select_related("customer").order_by("-created_at")
    can_view_all_sales = has_access(request.user, "view_all_sales") or has_access(request.user, "reverse_sale")
    can_reverse_sale = has_access(request.user, "reverse_sale")
    if not can_view_all_sales:
        if has_access(request.user, "view_own_sales") or has_access(request.user, "create_sale"):
            sales = sales.filter(
                Q(cashier=request.user) | Q(cashier__isnull=True, cashier_name__in=[
                    request.user.get_full_name(), request.user.username,
                ])
            )
        else:
            sales = sales.none()

    query = request.GET.get("q", "").strip()
    if query:
        sales = sales.filter(
            Q(receipt_number__icontains=query)
            | Q(cashier_name__icontains=query)
            | Q(customer__name__icontains=query)
        )
    status = request.GET.get("status", "").strip()
    if status in (Sale.STATUS_COMPLETED, Sale.STATUS_REVERTED):
        sales = sales.filter(status=status)

    date_str = request.GET.get("date", "").strip()
    if date_str:
        import datetime
        from .daily_close_service import day_bounds
        try:
            selected_date = datetime.date.fromisoformat(date_str)
            start_dt, end_dt = day_bounds(selected_date)
            sales = sales.filter(created_at__gte=start_dt, created_at__lt=end_dt)
        except ValueError:
            date_str = ""

    paginator = Paginator(sales, 50)
    page_obj = paginator.get_page(request.GET.get("page"))
    return render(request, "inventory/sale_list.html", {
        "page_obj": page_obj, "query": query, "selected_status": status,
        "selected_date": date_str,
        "status_choices": Sale.STATUS_CHOICES,
        "can_view_all_sales": can_view_all_sales,
        "can_reverse_sale": can_reverse_sale,
    })


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_CASHIER])
def sale_detail(request, sale_id):
    sale = get_object_or_404(Sale.objects.prefetch_related("items__product"), pk=sale_id)
    if not can_view_sale(request.user, sale):
        messages.error(request, "You can only open sales recorded by your own account.")
        return redirect("pos" if has_access(request.user, "access_pos") else "sale_list")
    return render(request, "inventory/sale_detail.html", {
        "sale": sale,
        "can_reverse_sale": has_access(request.user, "reverse_sale"),
        "can_access_pos": has_access(request.user, "access_pos"),
    })


@role_required([UserProfile.ROLE_ADMIN])
def reports(request):
    context = {
        "sales_total": Sale.objects.aggregate(total=Sum("total"))["total"] or Decimal("0.00"),
        "sales_count": Sale.objects.count(),
        "items_sold": SaleItem.objects.aggregate(total=Sum("quantity"))["total"] or 0,
        "top_products": (
            SaleItem.objects.values("product__name")
            .annotate(quantity=Sum("quantity"), sales=Sum("line_total"), rows=Count("id"))
            .order_by("-quantity")[:10]
        ),
    }
    return render(request, "inventory/reports.html", context)


@role_required([UserProfile.ROLE_ADMIN])
def export_products_csv(request):
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="products.csv"'
    writer = csv.writer(response)
    with_cost = has_access(request.user, "view_cost_price")
    with_stock = has_access(request.user, "view_stock")
    header = ["Name", "Barcode", "Category"]
    if with_cost:
        header.append("Cost Price")
    header.extend(["Selling Price", "Units Per Pack", "Pack Selling Price"])
    if with_stock:
        header.extend(["Stock", "Full Packs", "Loose Units"])
    header.append("Reorder Level")
    writer.writerow(header)
    for product in Product.objects.select_related("category").with_stock():
        row = [product.name, product.barcode, product.category.name if product.category else ""]
        if with_cost:
            row.append(product.cost_price)
        row.extend([
            product.selling_price,
            product.units_per_pack or "",
            product.effective_pack_selling_price if product.units_per_pack else "",
        ])
        if with_stock:
            row.extend([
                product.stock_on_hand,
                product.stock_pack_count if product.units_per_pack else "",
                product.stock_loose_units if product.units_per_pack else "",
            ])
        row.append(product.reorder_level)
        writer.writerow(row)
    return response


@role_required([UserProfile.ROLE_ADMIN])
def export_sales_csv(request):
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="sales.csv"'
    writer = csv.writer(response)
    writer.writerow(["Sale ID", "Date", "Cashier", "Total", "Amount Paid", "Change"])
    for sale in Sale.objects.all():
        writer.writerow([sale.pk, sale.created_at, sale.cashier_name, sale.total, sale.amount_paid, sale.change_due])
    return response


@role_required([UserProfile.ROLE_ADMIN])
def settings_dashboard(request):
    settings = StoreSettings.get_solo()
    form = StoreSettingsForm(request.POST or None, request.FILES or None, instance=settings)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Store settings updated.")
        return redirect("settings_dashboard")
    
    from django.conf import settings as django_settings
    from .webpush_utils import is_webpush_configured

    backup_logs = BackupLog.objects.all()[:15]
    return render(request, "inventory/settings_dashboard.html", {
        "form": form,
        "settings": settings,
        "backup_logs": backup_logs,
        "smtp_configured": bool(getattr(django_settings, "EMAIL_HOST", "")),
        "vapid_configured": is_webpush_configured(),
    })


@role_required([UserProfile.ROLE_ADMIN])
def trigger_manual_backup(request):
    from .backup_utils import run_backup_job
    success, message = run_backup_job()
    if success:
        messages.success(request, message)
    else:
        messages.error(request, message)
    return redirect("settings_dashboard")


@role_required([UserProfile.ROLE_ADMIN])
def settings_staff_list(request):
    staff_members = User.objects.all().select_related("profile").order_by("-is_staff", "username")
    return render(request, "inventory/settings_staff_list.html", {"staff_members": staff_members})


@role_required([UserProfile.ROLE_ADMIN])
def settings_staff_create(request):
    form = StaffForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        messages.success(request, f"Staff account for {user.username} created.")
        return redirect("settings_staff_list")
    return render(request, "inventory/settings_staff_form.html", {"form": form, "title": "Create Staff Account"})


@role_required([UserProfile.ROLE_ADMIN])
def settings_staff_update(request, pk):
    user = get_object_or_404(User, pk=pk)
    form = StaffForm(request.POST or None, instance=user)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Staff account for {user.username} updated.")
        return redirect("settings_staff_list")
    return render(request, "inventory/settings_staff_form.html", {"form": form, "title": f"Edit Staff Account: {user.username}"})


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
def settings_category_list(request):
    categories = Category.objects.all().annotate(product_count=Count("product"))
    form = CategoryForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        category = form.save()
        messages.success(request, f"Category '{category.name}' created.")
        return redirect("settings_category_list")
    return render(request, "inventory/settings_category_list.html", {"categories": categories, "form": form})


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
def settings_category_update(request, pk):
    category = get_object_or_404(Category, pk=pk)
    form = CategoryForm(request.POST or None, instance=category)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Category '{category.name}' updated.")
        return redirect("settings_category_list")
    return render(request, "inventory/settings_category_form.html", {"form": form, "category": category})


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_STOCK_CLERK])
@require_POST
def settings_category_delete(request, pk):
    category = get_object_or_404(Category, pk=pk)
    if category.product_set.exists():
        messages.error(request, f"Cannot delete category '{category.name}' because it contains products.")
    else:
        category.delete()
        messages.success(request, f"Category '{category.name}' deleted.")
    return redirect("settings_category_list")


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_CASHIER])
def customer_list(request):
    query = request.GET.get("q", "").strip()
    customers = Customer.objects.all()
    if query:
        customers = customers.filter(name__icontains=query) | customers.filter(phone__icontains=query)
    return render(request, "inventory/customer_list.html", {"customers": customers, "query": query})


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_CASHIER])
def customer_create(request):
    form = CustomerForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        customer = form.save()
        messages.success(request, f"Customer '{customer.name}' created.")
        return redirect("customer_list")
    return render(request, "inventory/customer_form.html", {"form": form, "title": "Add Customer"})


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_CASHIER])
def customer_update(request, pk):
    customer = get_object_or_404(Customer, pk=pk)
    form = CustomerForm(request.POST or None, instance=customer)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Customer '{customer.name}' updated.")
        return redirect("customer_list")
    return render(request, "inventory/customer_form.html", {"form": form, "title": "Edit Customer"})


@xframe_options_sameorigin
@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_CASHIER])
def sale_receipt(request, sale_id):
    sale = get_object_or_404(Sale.objects.prefetch_related("items__product"), pk=sale_id)
    if not can_view_sale(request.user, sale):
        messages.error(request, "You can only open receipts for sales recorded by your own account.")
        return redirect("pos" if has_access(request.user, "access_pos") else "sale_list")
    settings = StoreSettings.get_solo()
    subtotal = sum(item.line_total for item in sale.items.all())
    session_autoprint = request.session.pop("autoprint_sale_id", None) == sale.pk
    should_autoprint = sale.status == Sale.STATUS_COMPLETED and (
        request.GET.get("autoprint") == "1" or session_autoprint
    )
    return render(request, "inventory/sale_receipt.html", {
        "sale": sale,
        "settings": settings,
        "subtotal": subtotal,
        "should_autoprint": should_autoprint,
        "is_embed": request.GET.get("embed") == "1",
        "open_reversal": request.GET.get("reverse") == "1",
        "can_reverse_sale": has_access(request.user, "reverse_sale"),
        "can_access_pos": has_access(request.user, "access_pos"),
        "can_view_sales_list": any(
            has_access(request.user, code)
            for code in ("view_own_sales", "view_all_sales", "reverse_sale", "create_sale")
        ),
    })


@role_required([UserProfile.ROLE_ADMIN, UserProfile.ROLE_CASHIER])
@require_POST
@transaction.atomic
def sale_revert(request, sale_id):
    sale = get_object_or_404(Sale, pk=sale_id)
    if sale.status == Sale.STATUS_REVERTED:
        messages.error(request, f"Sale #{sale.pk} has already been reverted.")
        return redirect("sale_receipt", sale_id=sale.pk)
    
    for item in sale.items.all():
        StockMovement.objects.create(
            product=item.product,
            movement_type=StockMovement.RETURN,
            quantity=item.quantity,
            note=f"Revert of Sale #{sale.pk}",
        )
    
    sale.status = Sale.STATUS_REVERTED
    sale.save(update_fields=["status"])
    
    messages.success(request, f"Sale #{sale.pk} successfully reverted. Stock levels restored.")
    return redirect("sale_receipt", sale_id=sale.pk)


@login_required
def api_product_search(request):
    query = request.GET.get("q", "").strip()
    if len(query) < 2:
        return JsonResponse({"results": []})

    products = (
        Product.objects.filter(is_active=True)
        .select_related("category")
        .with_stock()
        .filter(
            Q(name__icontains=query)
            | Q(barcode__icontains=query)
            | Q(variant__icontains=query)
            | Q(category__name__icontains=query)
        )
        .order_by("name")[:12]
    )

    can_view_cost = has_access(request.user, "view_cost_price") or has_access(request.user, "change_cost_price")
    results = []
    for p in products:
        item = {
            "id": p.pk,
            "name": p.name,
            "barcode": p.barcode,
            "barcode_display": "No barcode" if p.barcode.startswith("MANUAL-") else p.barcode,
            "variant": p.variant or "",
            "category": p.category.name if p.category else "",
            "price": str(p.selling_price),
            "selling_price": str(p.selling_price),
            "reorder_level": p.reorder_level,
            "units_per_pack": p.units_per_pack,
            "pack_price": str(p.effective_pack_selling_price) if p.effective_pack_selling_price is not None else None,
            "pack_selling_price": str(p.pack_selling_price) if p.pack_selling_price is not None else "",
            "stock": p.stock_on_hand,
            "image_url": p.image.url if p.image else None,
        }
        if can_view_cost:
            item["cost_price"] = str(p.cost_price)
        results.append(item)
    return JsonResponse({"results": results})


@login_required
def api_active_catalog(request):
    """Endpoint for POS to download full active product catalog for offline caching."""
    products = Product.objects.filter(is_active=True).with_stock()
    results = []
    for p in products:
        results.append({
            "id": p.id,
            "name": p.name,
            "barcode": p.barcode,
            "variant": p.variant or "",
            "price": float(p.selling_price),
            "units_per_pack": p.units_per_pack,
            "pack_price": float(p.effective_pack_selling_price) if p.effective_pack_selling_price is not None else None,
            "stock": p.stock_on_hand,
            "image_url": p.image.url if p.image else None,
            "category": p.category.name if p.category else "",
        })
    return JsonResponse({"products": results})


@login_required
@require_POST
def api_sync_offline(request):
    """Sync sales completed offline by cashiers when connection is restored."""
    try:
        data = json.loads(request.body)
    except Exception as e:
        return JsonResponse({"error": f"Invalid JSON payload: {str(e)}"}, status=400)

    sales_payload = data.get("sales", [])
    synced = []
    errors = []

    for sale_data in sales_payload:
        temp_receipt = sale_data.get("temp_receipt", "")
        items_data = sale_data.get("items", [])
        if not items_data:
            continue

        try:
            with transaction.atomic():
                lines = []
                subtotal = Decimal("0.00")

                for item in items_data:
                    barcode = item.get("barcode")
                    qty = int(item.get("quantity", 1))
                    product = Product.objects.select_for_update().filter(barcode=barcode, is_active=True).first()
                    if not product:
                        raise ValueError(f"Product with barcode '{barcode}' not found or inactive.")

                    unit_price = Decimal(str(item.get("unit_price", product.selling_price)))
                    line_total = unit_price * qty
                    subtotal += line_total
                    lines.append({
                        "product": product,
                        "quantity": qty,
                        "unit_price": unit_price,
                        "line_total": line_total,
                    })

                discount_amount = Decimal(str(sale_data.get("discount_amount", 0)))
                tax_rate = Decimal(str(sale_data.get("tax_rate", 0)))
                taxable_amount = max(Decimal("0.00"), subtotal - discount_amount)
                tax_amount = taxable_amount * (tax_rate / Decimal("100.00"))
                final_total = taxable_amount + tax_amount

                amount_paid = Decimal(str(sale_data.get("amount_paid", final_total)))
                cashier_name = sale_data.get("cashier_name") or request.user.get_full_name() or request.user.username

                customer_id = sale_data.get("customer_id")
                customer = Customer.objects.filter(pk=customer_id).first() if customer_id else None

                sale = Sale.objects.create(
                    cashier_name=cashier_name,
                    customer=customer,
                    total=final_total,
                    amount_paid=amount_paid,
                    discount_amount=discount_amount,
                    tax_rate=tax_rate,
                    tax_amount=tax_amount,
                )

                for line in lines:
                    SaleItem.objects.create(
                        sale=sale,
                        product=line["product"],
                        quantity=line["quantity"],
                        unit_price=line["unit_price"],
                        line_total=line["line_total"],
                    )
                    StockMovement.objects.create(
                        product=line["product"],
                        movement_type=StockMovement.SALE,
                        quantity=-line["quantity"],
                        note=f"Offline Sale #{sale.pk} (temp: {temp_receipt})",
                    )

                synced.append({
                    "temp_receipt": temp_receipt,
                    "server_receipt": sale.receipt_number,
                    "sale_id": sale.id,
                })
        except Exception as err:
            errors.append({
                "temp_receipt": temp_receipt,
                "error": str(err),
            })

    return JsonResponse({"synced": synced, "errors": errors})
