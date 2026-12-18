from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import json
import re

from django.contrib.auth.models import User
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from .models import Category, Customer, Product, Sale, StockReceipt

OBJECT_TYPE_LABELS = {
    "inventory.product": "Product",
    "inventory.category": "Category",
    "inventory.sale": "Sale",
    "inventory.saleitem": "Sale Item",
    "inventory.stockmovement": "Stock Movement",
    "inventory.stockreceipt": "Stock Receipt",
    "inventory.stockreceiptline": "Receipt Line",
    "inventory.customer": "Customer",
    "inventory.storesettings": "Store Settings",
    "inventory.userprofile": "Staff Account",
    "inventory.stocktakesession": "Stocktake",
    "": "Account",
}

FIELD_LABELS = {
    "id": "ID",
    "name": "Name",
    "barcode": "Barcode",
    "category": "Category",
    "cost_price": "Cost Price",
    "selling_price": "Selling Price",
    "pack_selling_price": "Pack Price",
    "units_per_pack": "Units per Pack",
    "reorder_level": "Reorder Level",
    "is_active": "Status",
    "image": "Image",
    "variant": "Variant",
    "product": "Product",
    "actor": "Staff Member",
    "movement_type": "Movement Type",
    "quantity": "Quantity",
    "note": "Note",
    "notes": "Notes",
    "reference": "Reference",
    "supplier": "Supplier",
    "invoice_reference": "Invoice Reference",
    "status": "Status",
    "created_by": "Created By",
    "submitted_by": "Submitted By",
    "submitted_at": "Submitted At",
    "applied_by": "Applied By",
    "applied_at": "Applied At",
    "receipt": "Stock Receipt",
    "quantity_received": "Quantity Received",
    "count_entry_mode": "Count Mode",
    "pack_count_entered": "Packs Entered",
    "loose_units_entered": "Loose Units Entered",
    "units_per_pack_snapshot": "Units per Pack",
    "approved_quantity": "Approved Quantity",
    "entered_by": "Entered By",
    "approved_by": "Approved By",
    "approved_at": "Approved At",
    "phone": "Phone",
    "email": "Email",
    "store_name": "Store Name",
    "default_tax_rate": "Default Tax Rate",
    "enable_tax": "Tax Enabled",
    "receipt_header": "Receipt Header",
    "receipt_footer": "Receipt Footer",
    "store_logo": "Store Logo",
    "google_drive_folder_id": "Google Drive Folder",
    "google_service_account_json": "Service Account Key",
    "auto_backup_enabled": "Auto Backup",
    "auto_backup_interval_hours": "Backup Interval (hrs)",
    "cashier": "Cashier",
    "cashier_name": "Cashier Name",
    "customer": "Customer",
    "total": "Total",
    "amount_paid": "Amount Paid",
    "discount_amount": "Discount",
    "tax_rate": "Tax Rate",
    "tax_amount": "Tax Amount",
    "client_reference": "Offline Reference",
    "receipt_number": "Receipt Number",
    "sale": "Sale",
    "sale_unit": "Sale Unit",
    "sale_quantity": "Sale Quantity",
    "unit_price": "Unit Price",
    "line_total": "Line Total",
    "user": "User",
    "role": "Role",
    "username": "Username",
    "item_count": "Items",
    "stocktake_event": "Stocktake Event",
    "stocktake_session_id": "Stocktake Session",
    "zone_id": "Zone",
    "count_id": "Count Entry",
    "created_at": "Date & Time",
    "updated_at": "Last Updated",
}

MONEY_FIELDS = {
    "selling_price",
    "cost_price",
    "pack_selling_price",
    "total",
    "amount_paid",
    "discount_amount",
    "tax_amount",
    "unit_price",
    "line_total",
}

USER_FK_FIELDS = {
    "actor",
    "cashier",
    "user",
    "created_by",
    "submitted_by",
    "applied_by",
    "entered_by",
    "approved_by",
}

CHOICE_LABELS = {
    "movement_type": {
        "receive": "Received stock",
        "sale": "Sale",
        "adjustment": "Adjustment",
        "return": "Return",
    },
    "status": {
        "completed": "Completed",
        "reverted": "Reverted",
        "draft": "Draft",
        "submitted": "Awaiting approval",
        "applied": "Applied",
        "cancelled": "Cancelled",
        "pending": "Pending",
        "approved": "Approved",
    },
    "role": {
        "cashier": "Cashier (POS Only)",
        "stock_clerk": "Stock Clerk",
        "admin": "Admin/Manager",
    },
    "sale_unit": {
        "unit": "Unit",
        "pack": "Pack",
    },
    "count_entry_mode": {
        "units": "Total units",
        "packs": "Packs + loose units",
    },
}

PRIMARY_OBJECT_PRIORITY = {
    "inventory.sale": 0,
    "inventory.stockreceipt": 1,
    "inventory.stocktakesession": 2,
    "inventory.product": 3,
    "inventory.customer": 4,
    "inventory.category": 5,
    "inventory.userprofile": 6,
    "inventory.storesettings": 7,
    "inventory.stockreceiptline": 8,
    "inventory.stockmovement": 9,
    "inventory.saleitem": 10,
}

ISO_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}")


def friendly_object_type(object_type):
    if object_type in OBJECT_TYPE_LABELS:
        return OBJECT_TYPE_LABELS[object_type]
    cleaned = (object_type or "").strip()
    if cleaned.startswith("inventory."):
        cleaned = cleaned[len("inventory."):]
    if not cleaned:
        return "System"
    return cleaned.replace("_", " ").title()


def friendly_field_label(field_name):
    if field_name in FIELD_LABELS:
        return FIELD_LABELS[field_name]
    return field_name.replace("_", " ").title()


def action_badge(log):
    after = log.after if isinstance(log.after, dict) else {}
    path = log.request_path or ""
    if log.action == "revert" or (
        log.object_type == "inventory.sale"
        and (after.get("status") == "reverted" or "/revert/" in path)
    ):
        return {"label": "Reverted", "tone": "danger"}

    mapping = {
        "create": {"label": "Created", "tone": "ok"},
        "update": {"label": "Updated", "tone": "info"},
        "delete": {"label": "Deleted", "tone": "danger"},
        "sync": {"label": "Synced", "tone": "low"},
        "login": {"label": "Logged in", "tone": "off"},
        "logout": {"label": "Logged out", "tone": "off"},
        "export": {"label": "Exported", "tone": "off"},
        "view": {"label": "Viewed", "tone": "off"},
    }
    return mapping.get(log.action, {"label": log.get_action_display(), "tone": "off"})


def friendly_source(request_path, action=""):
    path = (request_path or "").strip()
    if not path:
        if action == "login":
            return "Sign In"
        if action == "logout":
            return "Sign Out"
        return "System"
    if path == "/api/pos/sync-offline/":
        return "Offline POS Sync"
    if "/revert/" in path:
        return "Sale Reversal"
    if path.startswith("/pos"):
        return "Point of Sale"
    if path.startswith("/products/prices"):
        return "Price Entry"
    if path.startswith("/products"):
        return "Products"
    if path.startswith("/stock/receipts") or path.startswith("/stock/receive"):
        return "Stock Receiving"
    if path.startswith("/stocktakes"):
        return "Stocktake"
    if path.startswith("/customers"):
        return "Customers"
    if path.startswith("/settings"):
        return "Settings"
    if path.startswith("/sales"):
        return "Sales"
    if "/login" in path or action == "login":
        return "Sign In"
    if "/logout" in path or action == "logout":
        return "Sign Out"
    return path.strip("/").replace("/", " / ") or "System"


def friendly_device(user_agent):
    ua = (user_agent or "").strip()
    if not ua:
        return "—"

    if "Edg/" in ua or "Edge/" in ua:
        browser = "Edge"
    elif "OPR/" in ua or "Opera" in ua:
        browser = "Opera"
    elif "Chrome/" in ua and "Chromium" not in ua:
        browser = "Chrome"
    elif "Firefox/" in ua:
        browser = "Firefox"
    elif "Safari/" in ua and "Chrome/" not in ua:
        browser = "Safari"
    else:
        browser = "Browser"

    if "iPhone" in ua:
        os_name = "iPhone"
    elif "iPad" in ua:
        os_name = "iPad"
    elif "Android" in ua:
        os_name = "Android"
    elif "Windows" in ua:
        os_name = "Windows"
    elif "Mac OS X" in ua or "Macintosh" in ua:
        os_name = "Mac"
    elif "Linux" in ua:
        os_name = "Linux"
    else:
        os_name = ""

    return f"{browser} on {os_name}" if os_name else browser


def _as_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _collect_fk_ids(data, buckets):
    if not isinstance(data, dict):
        return
    for key, raw_val in data.items():
        val = raw_val
        if key in USER_FK_FIELDS:
            pk = _as_int(val)
            if pk is not None:
                buckets["users"].add(pk)
        elif key == "product":
            pk = _as_int(val)
            if pk is not None:
                buckets["products"].add(pk)
        elif key == "category":
            pk = _as_int(val)
            if pk is not None:
                buckets["categories"].add(pk)
        elif key == "customer":
            pk = _as_int(val)
            if pk is not None:
                buckets["customers"].add(pk)
        elif key == "sale":
            pk = _as_int(val)
            if pk is not None:
                buckets["sales"].add(pk)
        elif key == "receipt":
            pk = _as_int(val)
            if pk is not None:
                buckets["receipts"].add(pk)


def build_reference_lookup(logs):
    buckets = {
        "users": set(),
        "products": set(),
        "categories": set(),
        "customers": set(),
        "sales": set(),
        "receipts": set(),
    }
    for log in logs:
        _collect_fk_ids(log.before, buckets)
        _collect_fk_ids(log.after, buckets)
        metadata = log.metadata if isinstance(log.metadata, dict) else {}
        changes = metadata.get("changes")
        if isinstance(changes, dict):
            for pair in changes.values():
                if isinstance(pair, dict):
                    pass
            for key, pair in changes.items():
                if not isinstance(pair, dict):
                    continue
                _collect_fk_ids({key: pair.get("from")}, buckets)
                _collect_fk_ids({key: pair.get("to")}, buckets)

    lookup = {k: {} for k in buckets}
    if buckets["users"]:
        for u in User.objects.filter(pk__in=buckets["users"]):
            lookup["users"][u.pk] = u.get_full_name() or u.username
    if buckets["products"]:
        for p in Product.objects.filter(pk__in=buckets["products"]):
            lookup["products"][p.pk] = str(p)
    if buckets["categories"]:
        for c in Category.objects.filter(pk__in=buckets["categories"]):
            lookup["categories"][c.pk] = c.name
    if buckets["customers"]:
        for c in Customer.objects.filter(pk__in=buckets["customers"]):
            lookup["customers"][c.pk] = c.name
    if buckets["sales"]:
        for s in Sale.objects.filter(pk__in=buckets["sales"]):
            lookup["sales"][s.pk] = s.receipt_number or f"Sale #{s.pk}"
    if buckets["receipts"]:
        for r in StockReceipt.objects.filter(pk__in=buckets["receipts"]):
            lookup["receipts"][r.pk] = r.reference
    return lookup


def _resolve_fk(field_name, value, lookup):
    if not lookup:
        return None
    pk = _as_int(value)
    if pk is None:
        return None
    if field_name in USER_FK_FIELDS:
        return lookup.get("users", {}).get(pk, f"User #{pk}")
    if field_name == "product":
        return lookup.get("products", {}).get(pk, f"Product #{pk}")
    if field_name == "category":
        return lookup.get("categories", {}).get(pk, f"Category #{pk}")
    if field_name == "customer":
        return lookup.get("customers", {}).get(pk, f"Customer #{pk}")
    if field_name == "sale":
        return lookup.get("sales", {}).get(pk, f"Sale #{pk}")
    if field_name == "receipt":
        return lookup.get("receipts", {}).get(pk, f"Receipt #{pk}")
    return None


def _format_unit_quantity(qty, signed=False):
    abs_qty = abs(qty)
    noun = "unit" if abs_qty == 1 else "units"
    if signed:
        return f"{qty:+d} {noun}"
    return f"{qty} {noun}"


def format_field_value(field_name, value, object_type="", lookup=None):
    if value is None or value == "":
        return "—"
    if value == "[REDACTED]":
        return "Hidden for security"

    resolved = _resolve_fk(field_name, value, lookup)
    if resolved is not None:
        return resolved

    if isinstance(value, bool):
        if field_name == "is_active":
            return "Active" if value else "Inactive"
        return "Yes" if value else "No"

    if field_name in MONEY_FIELDS:
        try:
            amount = Decimal(str(value))
            return f"₦{amount:,.2f}"
        except (InvalidOperation, ValueError):
            pass

    if field_name in CHOICE_LABELS and isinstance(value, str):
        mapped = CHOICE_LABELS[field_name].get(value)
        if mapped:
            return mapped

    if field_name == "quantity" and object_type == "inventory.stockmovement":
        try:
            return _format_unit_quantity(int(value), signed=True)
        except (TypeError, ValueError):
            pass

    if isinstance(value, str) and ISO_DATETIME_RE.match(value):
        try:
            dt = datetime.fromisoformat(value)
            if timezone.is_aware(dt):
                dt = timezone.localtime(dt)
            return dt.strftime("%b %d, %Y, %I:%M %p").replace(" 0", " ")
        except ValueError:
            pass

    if isinstance(value, dict):
        if not value:
            return "—"
        parts = [f"{friendly_field_label(str(k))}: {format_field_value(str(k), v, object_type, lookup)}" for k, v in value.items()]
        return ", ".join(parts)

    if isinstance(value, list):
        if not value:
            return "—"
        return ", ".join(str(item) for item in value)

    return str(value)


def resolve_object_url(log):
    if log.action == "delete":
        return None, ""

    after = log.after if isinstance(log.after, dict) else {}
    before = log.before if isinstance(log.before, dict) else {}
    pk = _as_int(log.object_id)

    try:
        if log.object_type == "inventory.product" and pk is not None:
            return reverse("product_update", args=[pk]), "Open Product"
        if log.object_type == "inventory.sale" and pk is not None:
            return reverse("sale_receipt", args=[pk]), "View Receipt"
        if log.object_type == "inventory.stockreceipt" and pk is not None:
            return reverse("stock_receipt_detail", args=[pk]), "Open Stock Receipt"
        if log.object_type == "inventory.stocktakesession" and pk is not None:
            return reverse("stocktake_detail", args=[pk]), "Open Stocktake"
        if log.object_type == "inventory.customer" and pk is not None:
            return reverse("customer_update", args=[pk]), "Open Customer"
        if log.object_type == "inventory.stockmovement":
            product_id = _as_int(after.get("product") or before.get("product"))
            if product_id is not None:
                return reverse("product_update", args=[product_id]), "Open Product"
    except NoReverseMatch:
        return None, ""

    return None, ""


def _build_headline_and_subtitle(log, badge, object_type_label, lookup):
    after = log.after if isinstance(log.after, dict) else {}
    before = log.before if isinstance(log.before, dict) else {}
    data = after or before

    if log.object_type == "inventory.stockmovement":
        mtype = data.get("movement_type", "")
        qty = _as_int(data.get("quantity"))
        product_id = _as_int(data.get("product"))
        product_name = (
            lookup.get("products", {}).get(product_id)
            if lookup and product_id is not None
            else None
        )
        if not product_name and log.object_label:
            product_name = log.object_label.rsplit(" ", 1)[0]
        product_name = product_name or "item"

        if qty is not None:
            unit_str = _format_unit_quantity(abs(qty))
            if mtype == "sale":
                headline = f"Sold {unit_str} of {product_name}"
            elif mtype == "return":
                headline = f"Returned {unit_str} of {product_name}"
            elif mtype == "receive":
                headline = f"Received {unit_str} of {product_name}"
            else:
                headline = f"Adjusted {product_name} ({qty:+d})"
        else:
            headline = log.object_label or log.summary

        subtitle = (data.get("note") or "").strip()
        return headline, subtitle

    if log.object_type == "inventory.sale":
        label = log.object_label or (f"Sale #{log.object_id}" if log.object_id else "Sale")
        if badge["label"] == "Reverted":
            headline = f"Reverted {label}"
        elif log.action == "create":
            headline = f"Completed {label}"
        elif log.action == "sync":
            headline = log.summary or f"Synced {label}"
        else:
            headline = f"Updated {label}"

        cashier = data.get("cashier_name")
        subtitle = f"Cashier: {cashier}" if cashier and cashier != (log.actor_name or "") else ""
        return headline, subtitle

    if log.object_type == "inventory.stockreceipt":
        label = (log.object_label or "").strip()
        if label:
            headline = label if label.lower().startswith("stock receipt") else f"Stock Receipt {label}"
        else:
            headline = f"Stock Receipt #{log.object_id}" if log.object_id else (log.summary or "Stock Receipt")
        supplier = (data.get("supplier") or "").strip()
        notes = (data.get("notes") or "").strip()
        subtitle_parts = []
        if supplier:
            subtitle_parts.append(f"Supplier: {supplier}")
        if notes:
            subtitle_parts.append(notes)
        return headline, " · ".join(subtitle_parts)

    if log.action in ("login", "logout"):
        return log.summary, ""

    if log.object_label:
        headline = log.object_label
        subtitle = log.summary if log.summary and log.summary != log.object_label else ""
        return headline, subtitle

    return log.summary or f"{object_type_label} {badge['label'].lower()}", ""


def _build_changes(log, lookup):
    metadata = log.metadata if isinstance(log.metadata, dict) else {}
    raw_changes = metadata.get("changes")
    if not isinstance(raw_changes, dict):
        return []

    skip_fields = set()
    if log.action == "create":
        skip_fields.add("id")
    if len(raw_changes) > 1:
        skip_fields.add("updated_at")

    changes = []
    for key, pair in raw_changes.items():
        if key in skip_fields or not isinstance(pair, dict):
            continue
        changes.append({
            "field": friendly_field_label(key),
            "key": key,
            "before": format_field_value(key, pair.get("from"), log.object_type, lookup),
            "after": format_field_value(key, pair.get("to"), log.object_type, lookup),
        })
    return changes


def _build_snapshot_rows(data, object_type, lookup):
    if not isinstance(data, dict) or not data:
        return []
    rows = []
    for key, val in data.items():
        if key == "id":
            continue
        if val is None or val == "":
            continue
        rows.append({
            "label": friendly_field_label(key),
            "value": format_field_value(key, val, object_type, lookup),
        })
    return rows


def _build_extra_metadata_rows(log, lookup):
    metadata = log.metadata if isinstance(log.metadata, dict) else {}
    rows = []
    for key, val in metadata.items():
        if key == "changes":
            continue
        if val is None or val == "":
            continue
        rows.append({
            "label": friendly_field_label(key),
            "value": format_field_value(key, val, log.object_type, lookup),
        })
    return rows


def _build_highlights(log, changes, lookup):
    after = log.after if isinstance(log.after, dict) else {}
    before = log.before if isinstance(log.before, dict) else {}
    data = after or before

    if log.action == "update" and changes:
        return [
            {
                "label": item["field"],
                "before": item["before"],
                "after": item["after"],
                "is_diff": True,
            }
            for item in changes[:3]
        ]

    chips = []
    if log.object_type == "inventory.stockmovement" and data:
        if "quantity" in data:
            chips.append({
                "label": "Quantity",
                "value": format_field_value("quantity", data.get("quantity"), log.object_type, lookup),
                "is_diff": False,
            })
        if data.get("movement_type"):
            chips.append({
                "label": "Type",
                "value": format_field_value("movement_type", data.get("movement_type"), log.object_type, lookup),
                "is_diff": False,
            })
        return chips

    if log.object_type == "inventory.sale" and data:
        for key in ("total", "amount_paid", "customer"):
            val = data.get(key)
            if val not in (None, ""):
                chips.append({
                    "label": friendly_field_label(key),
                    "value": format_field_value(key, val, log.object_type, lookup),
                    "is_diff": False,
                })
        return chips[:3]

    if log.object_type == "inventory.product" and data:
        for key in ("selling_price", "barcode", "category"):
            val = data.get(key)
            if val not in (None, ""):
                chips.append({
                    "label": friendly_field_label(key),
                    "value": format_field_value(key, val, log.object_type, lookup),
                    "is_diff": False,
                })
        return chips[:3]

    if log.object_type == "inventory.stockreceipt" and data:
        for key in ("status", "supplier", "invoice_reference"):
            val = data.get(key)
            if val not in (None, ""):
                chips.append({
                    "label": friendly_field_label(key),
                    "value": format_field_value(key, val, log.object_type, lookup),
                    "is_diff": False,
                })
        return chips[:3]

    extra = _build_extra_metadata_rows(log, lookup)
    for row in extra[:3]:
        chips.append({"label": row["label"], "value": row["value"], "is_diff": False})
    return chips


def _pretty_json(data):
    if not data:
        return ""
    return json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True)


def present_log(log, lookup=None):
    badge = action_badge(log)
    object_type_label = friendly_object_type(log.object_type)
    actor_display = (log.actor_name or "").strip() or "System"
    headline, subtitle = _build_headline_and_subtitle(log, badge, object_type_label, lookup)
    changes = _build_changes(log, lookup)
    highlights = _build_highlights(log, changes, lookup)

    snapshot_source = log.before if log.action == "delete" else log.after
    snapshot_rows = _build_snapshot_rows(snapshot_source, log.object_type, lookup)
    extra_metadata_rows = _build_extra_metadata_rows(log, lookup)
    object_url, object_url_label = resolve_object_url(log)

    return {
        "log": log,
        "badge": badge,
        "object_type_label": object_type_label,
        "source_label": friendly_source(log.request_path, log.action),
        "device_label": friendly_device(log.user_agent),
        "actor_display": actor_display,
        "actor_initial": actor_display[0].upper(),
        "headline": headline,
        "subtitle": subtitle,
        "changes": changes,
        "highlights": highlights,
        "snapshot_rows": snapshot_rows,
        "extra_metadata_rows": extra_metadata_rows,
        "object_url": object_url,
        "object_url_label": object_url_label,
        "raw_before_json": _pretty_json(log.before),
        "raw_after_json": _pretty_json(log.after),
        "raw_metadata_json": _pretty_json(log.metadata),
    }


def _same_operation(prev_log, curr_log):
    if not prev_log.request_path or prev_log.request_path != curr_log.request_path:
        return False
    if (prev_log.actor_name or "") != (curr_log.actor_name or ""):
        return False
    return abs((prev_log.created_at - curr_log.created_at).total_seconds()) <= 2


def _day_label(day_date, today):
    if day_date == today:
        return f"Today — {day_date.strftime('%b %d, %Y')}"
    if day_date == today - timedelta(days=1):
        return f"Yesterday — {day_date.strftime('%b %d, %Y')}"
    return day_date.strftime("%A, %b %d, %Y")


def group_history_entries(logs):
    if not logs:
        return []

    lookup = build_reference_lookup(logs)
    presented = [present_log(log, lookup) for log in logs]

    raw_groups = []
    for entry in presented:
        if raw_groups and _same_operation(raw_groups[-1][-1]["log"], entry["log"]):
            raw_groups[-1].append(entry)
        else:
            raw_groups.append([entry])

    today = timezone.localdate()
    day_buckets = []
    day_map = {}

    for group_entries in raw_groups:
        ordered = sorted(
            group_entries,
            key=lambda item: (
                PRIMARY_OBJECT_PRIORITY.get(item["log"].object_type, 99),
                -item["log"].pk,
            ),
        )
        primary = ordered[0]
        subitems = ordered[1:]
        local_dt = timezone.localtime(primary["log"].created_at)
        day_date = local_dt.date()

        group_obj = {
            "primary": primary,
            "subitems": subitems,
            "visible_subitems": subitems[:2] if len(subitems) > 3 else subitems,
            "hidden_subitems": subitems[2:] if len(subitems) > 3 else [],
        }

        if day_date not in day_map:
            bucket = {
                "date": day_date,
                "label": _day_label(day_date, today),
                "groups": [],
            }
            day_map[day_date] = bucket
            day_buckets.append(bucket)
        day_map[day_date]["groups"].append(group_obj)

    return day_buckets
