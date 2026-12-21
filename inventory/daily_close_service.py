"""Aggregation, close-of-business snapshotting, and multi-channel dispatch."""

import datetime
import logging
from collections import defaultdict
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from .access_control import has_access
from .models import DailyClose, Sale, StaffNotification, StoreSettings, WebPushSubscription
from .webpush_utils import is_webpush_configured, send_webpush

logger = logging.getLogger(__name__)


def day_bounds(business_date: datetime.date) -> tuple[datetime.datetime, datetime.datetime]:
    """Return timezone-aware [start, end) datetimes for a shop business date."""
    tz = timezone.get_current_timezone()
    start_naive = datetime.datetime.combine(business_date, datetime.time.min)
    end_naive = datetime.datetime.combine(business_date + datetime.timedelta(days=1), datetime.time.min)
    return timezone.make_aware(start_naive, tz), timezone.make_aware(end_naive, tz)


def users_with_daily_close_access() -> list[User]:
    """Return active users allowed to view and receive End-of-Day summaries."""
    qs = (
        User.objects.filter(is_active=True)
        .select_related("profile")
        .prefetch_related("groups", "user_permissions")
        .order_by("username")
    )
    return [user for user in qs if has_access(user, "view_daily_close")]


def _money(value) -> Decimal:
    return Decimal(value or 0).quantize(Decimal("0.01"))


def _fmt_naira(value) -> str:
    return f"₦{_money(value):,.2f}"


def compute_day_sales_breakdown(business_date: datetime.date) -> dict:
    """Compute complete live sales breakdown for a single shop calendar date."""
    start_dt, end_dt = day_bounds(business_date)
    sales = list(
        Sale.objects.filter(created_at__gte=start_dt, created_at__lt=end_dt)
        .select_related("customer", "cashier")
        .prefetch_related("items__product")
        .order_by("-created_at")
    )

    net_sales_total = Decimal("0.00")
    discount_total = Decimal("0.00")
    tax_total = Decimal("0.00")
    reverted_sales_total = Decimal("0.00")
    estimated_cost_total = Decimal("0.00")
    completed_sales_count = 0
    reverted_sales_count = 0
    items_sold_count = 0

    cashier_map: dict[str, dict] = {}
    product_map: dict[int, dict] = {}
    hourly_map: dict[int, dict] = defaultdict(lambda: {"hour": 0, "sales_count": 0, "net_total": Decimal("0.00")})

    tz = timezone.get_current_timezone()

    for sale in sales:
        cashier_label = sale.cashier_name or (
            (sale.cashier.get_full_name() or sale.cashier.username) if sale.cashier else "Unknown"
        )
        c_row = cashier_map.setdefault(
            cashier_label,
            {
                "cashier_name": cashier_label,
                "completed_count": 0,
                "reverted_count": 0,
                "items_sold": 0,
                "net_total": Decimal("0.00"),
                "reverted_total": Decimal("0.00"),
                "discount_total": Decimal("0.00"),
            },
        )

        if sale.status == Sale.STATUS_REVERTED:
            reverted_sales_count += 1
            reverted_sales_total += _money(sale.total)
            c_row["reverted_count"] += 1
            c_row["reverted_total"] += _money(sale.total)
            continue

        completed_sales_count += 1
        sale_total = _money(sale.total)
        sale_discount = _money(sale.discount_amount)
        sale_tax = _money(sale.tax_amount)

        net_sales_total += sale_total
        discount_total += sale_discount
        tax_total += sale_tax

        c_row["completed_count"] += 1
        c_row["net_total"] += sale_total
        c_row["discount_total"] += sale_discount

        local_dt = timezone.localtime(sale.created_at, tz)
        h_row = hourly_map[local_dt.hour]
        h_row["hour"] = local_dt.hour
        h_row["sales_count"] += 1
        h_row["net_total"] += sale_total

        for item in sale.items.all():
            qty = int(item.quantity or 0)
            line_total = _money(item.line_total)
            unit_cost = _money(getattr(item.product, "cost_price", Decimal("0.00")))
            line_cost = unit_cost * Decimal(qty)

            items_sold_count += qty
            c_row["items_sold"] += qty
            estimated_cost_total += line_cost

            p_row = product_map.setdefault(
                item.product_id,
                {
                    "product_id": item.product_id,
                    "product_name": item.product.name,
                    "barcode": item.product.barcode,
                    "quantity": 0,
                    "sales_total": Decimal("0.00"),
                    "cost_total": Decimal("0.00"),
                    "profit_total": Decimal("0.00"),
                },
            )
            p_row["quantity"] += qty
            p_row["sales_total"] += line_total
            p_row["cost_total"] += line_cost
            p_row["profit_total"] += line_total - line_cost

    gross_sales_total = net_sales_total + discount_total - tax_total
    estimated_profit_total = net_sales_total - tax_total - estimated_cost_total

    cashier_breakdown = sorted(cashier_map.values(), key=lambda r: (-r["net_total"], r["cashier_name"]))
    product_breakdown = sorted(product_map.values(), key=lambda r: (-r["sales_total"], -r["quantity"], r["product_name"]))
    hourly_breakdown = [
        {
            "hour": h,
            "label": f"{h:02d}:00",
            "sales_count": hourly_map[h]["sales_count"],
            "net_total": hourly_map[h]["net_total"],
        }
        for h in sorted(hourly_map.keys())
    ]

    return {
        "business_date": business_date,
        "net_sales_total": _money(net_sales_total),
        "gross_sales_total": _money(gross_sales_total),
        "discount_total": _money(discount_total),
        "tax_total": _money(tax_total),
        "completed_sales_count": completed_sales_count,
        "items_sold_count": items_sold_count,
        "reverted_sales_count": reverted_sales_count,
        "reverted_sales_total": _money(reverted_sales_total),
        "estimated_cost_total": _money(estimated_cost_total),
        "estimated_profit_total": _money(estimated_profit_total),
        "cashier_breakdown": cashier_breakdown,
        "product_breakdown": product_breakdown,
        "hourly_breakdown": hourly_breakdown,
        "sales": sales,
    }


def _compact_snapshot_payload(breakdown: dict) -> dict:
    return {
        "business_date": breakdown["business_date"].isoformat(),
        "cashiers": [
            {
                "cashier_name": row["cashier_name"],
                "completed_count": row["completed_count"],
                "reverted_count": row["reverted_count"],
                "items_sold": row["items_sold"],
                "net_total": str(row["net_total"]),
                "reverted_total": str(row["reverted_total"]),
                "discount_total": str(row["discount_total"]),
            }
            for row in breakdown["cashier_breakdown"]
        ],
        "top_products": [
            {
                "product_id": row["product_id"],
                "product_name": row["product_name"],
                "quantity": row["quantity"],
                "sales_total": str(row["sales_total"]),
            }
            for row in breakdown["product_breakdown"][:20]
        ],
    }


def compute_post_close_delta(daily_close: DailyClose, live_breakdown: dict | None = None) -> dict:
    """Compare live sales for the day against the stored close snapshot."""
    live = live_breakdown or compute_day_sales_breakdown(daily_close.business_date)
    net_delta = _money(live["net_sales_total"]) - _money(daily_close.net_sales_total)
    completed_delta = live["completed_sales_count"] - daily_close.completed_sales_count
    reverted_delta = live["reverted_sales_count"] - daily_close.reverted_sales_count
    has_drift = net_delta != Decimal("0.00") or completed_delta != 0 or reverted_delta != 0
    return {
        "has_drift": has_drift,
        "net_sales_delta": net_delta,
        "completed_count_delta": completed_delta,
        "reverted_count_delta": reverted_delta,
        "live_net_sales_total": _money(live["net_sales_total"]),
        "live_completed_sales_count": live["completed_sales_count"],
        "live_reverted_sales_count": live["reverted_sales_count"],
    }


def _resolve_base_url(base_url: str = "") -> str:
    if base_url:
        return base_url.strip().rstrip("/")
    store_settings = StoreSettings.get_solo()
    if store_settings.eod_site_base_url:
        return store_settings.eod_site_base_url.strip().rstrip("/")
    return getattr(settings, "SITE_BASE_URL", "").strip().rstrip("/")


def dispatch_daily_close_notifications(daily_close: DailyClose, base_url: str = "") -> dict:
    """Deliver in-app, email, and Web Push notifications for a DailyClose."""
    store_settings = StoreSettings.get_solo()
    target_path = reverse("daily_close_detail", args=[daily_close.business_date.isoformat()])
    resolved_base = _resolve_base_url(base_url)
    full_url = f"{resolved_base}{target_path}" if resolved_base else target_path

    date_label = daily_close.business_date.strftime("%a, %b %d, %Y")
    title = f"Close of Business: {date_label} — {_fmt_naira(daily_close.net_sales_total)}"
    summary_parts = [
        f"Net sales: {_fmt_naira(daily_close.net_sales_total)}",
        f"{daily_close.completed_sales_count} transaction(s)",
        f"{daily_close.items_sold_count} item(s) sold",
    ]
    if daily_close.reverted_sales_count:
        summary_parts.append(f"{daily_close.reverted_sales_count} reverted ({_fmt_naira(daily_close.reverted_sales_total)})")
    if daily_close.counted_cash is not None and daily_close.cash_variance is not None:
        summary_parts.append(
            f"Cash counted: {_fmt_naira(daily_close.counted_cash)} (variance: {_fmt_naira(daily_close.cash_variance)})"
        )
    trigger_label = "Auto-closed at cutoff" if daily_close.trigger_mode == DailyClose.TRIGGER_AUTO else f"Closed by {daily_close.closed_by_name or 'staff'}"
    body = f"{' · '.join(summary_parts)}. {trigger_label}."

    recipients = users_with_daily_close_access()
    in_app_count = 0
    email_count = 0
    push_count = 0

    push_enabled = bool(store_settings.eod_notify_push_enabled and is_webpush_configured())
    email_enabled = bool(store_settings.eod_notify_email_enabled)
    push_payload = {
        "title": title,
        "body": body,
        "url": target_path,
        "tag": f"eod-{daily_close.business_date.isoformat()}",
    }

    for user in recipients:
        can_view_profit = has_access(user, "view_profit_information")
        metadata = {
            "business_date": daily_close.business_date.isoformat(),
            "net_sales_total": str(daily_close.net_sales_total),
            "completed_sales_count": daily_close.completed_sales_count,
            "items_sold_count": daily_close.items_sold_count,
            "reverted_sales_count": daily_close.reverted_sales_count,
            "trigger_mode": daily_close.trigger_mode,
        }
        if can_view_profit:
            metadata["estimated_profit_total"] = str(daily_close.estimated_profit_total)

        StaffNotification.objects.create(
            recipient=user,
            category="daily_close",
            title=title,
            body=body,
            target_url=target_path,
            daily_close=daily_close,
            metadata=metadata,
        )
        in_app_count += 1

        if email_enabled and user.email:
            try:
                email_context = {
                    "daily_close": daily_close,
                    "store_name": store_settings.store_name,
                    "date_label": date_label,
                    "recipient": user,
                    "breakdown_url": full_url,
                    "can_view_profit": can_view_profit,
                    "trigger_label": trigger_label,
                }
                text_body = render_to_string("inventory/emails/daily_close_summary.txt", email_context)
                html_body = render_to_string("inventory/emails/daily_close_summary.html", email_context)
                msg = EmailMultiAlternatives(
                    subject=f"[{store_settings.store_name}] {title}",
                    body=text_body,
                    from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@localhost"),
                    to=[user.email],
                )
                msg.attach_alternative(html_body, "text/html")
                msg.send(fail_silently=False)
                email_count += 1
            except Exception:
                logger.exception("Failed to send EOD email to %s", user.email)

        if push_enabled:
            subs = WebPushSubscription.objects.filter(user=user, is_active=True)
            for sub in subs:
                if send_webpush(sub, push_payload):
                    push_count += 1

    return {
        "recipients": len(recipients),
        "in_app_sent": in_app_count,
        "emails_sent": email_count,
        "pushes_sent": push_count,
    }


def close_business_day(
    business_date: datetime.date,
    actor: User | None = None,
    trigger_mode: str = DailyClose.TRIGGER_MANUAL,
    counted_cash: Decimal | None = None,
    notes: str = "",
    notify: bool = True,
    allow_update: bool = False,
    base_url: str = "",
) -> tuple[DailyClose, bool]:
    """Create (or optionally update) a DailyClose snapshot and dispatch alerts.

    Returns ``(daily_close, created)``.
    """
    should_notify = False
    with transaction.atomic():
        breakdown = compute_day_sales_breakdown(business_date)
        existing = DailyClose.objects.select_for_update().filter(business_date=business_date).first()
        actor_name = (actor.get_full_name() or actor.username) if actor else "System (Auto-close)"

        if existing:
            if trigger_mode == DailyClose.TRIGGER_AUTO or not allow_update:
                return existing, False
            existing.net_sales_total = breakdown["net_sales_total"]
            existing.gross_sales_total = breakdown["gross_sales_total"]
            existing.discount_total = breakdown["discount_total"]
            existing.tax_total = breakdown["tax_total"]
            existing.completed_sales_count = breakdown["completed_sales_count"]
            existing.items_sold_count = breakdown["items_sold_count"]
            existing.reverted_sales_count = breakdown["reverted_sales_count"]
            existing.reverted_sales_total = breakdown["reverted_sales_total"]
            existing.estimated_cost_total = breakdown["estimated_cost_total"]
            existing.estimated_profit_total = breakdown["estimated_profit_total"]
            existing.snapshot_payload = _compact_snapshot_payload(breakdown)
            if counted_cash is not None:
                existing.counted_cash = _money(counted_cash)
            existing.cash_variance = (
                _money(existing.counted_cash) - _money(existing.net_sales_total)
                if existing.counted_cash is not None
                else None
            )
            if notes is not None and notes != "":
                existing.notes = notes.strip()
            if actor:
                existing.closed_by = actor
                existing.closed_by_name = actor_name
            existing.save()
            daily_close = existing
            created = False
            should_notify = notify
        else:
            counted_val = _money(counted_cash) if counted_cash is not None else None
            variance_val = (counted_val - breakdown["net_sales_total"]) if counted_val is not None else None
            daily_close = DailyClose.objects.create(
                business_date=business_date,
                trigger_mode=trigger_mode,
                closed_at=timezone.now(),
                closed_by=actor,
                closed_by_name=actor_name,
                net_sales_total=breakdown["net_sales_total"],
                gross_sales_total=breakdown["gross_sales_total"],
                discount_total=breakdown["discount_total"],
                tax_total=breakdown["tax_total"],
                completed_sales_count=breakdown["completed_sales_count"],
                items_sold_count=breakdown["items_sold_count"],
                reverted_sales_count=breakdown["reverted_sales_count"],
                reverted_sales_total=breakdown["reverted_sales_total"],
                estimated_cost_total=breakdown["estimated_cost_total"],
                estimated_profit_total=breakdown["estimated_profit_total"],
                counted_cash=counted_val,
                cash_variance=variance_val,
                notes=(notes or "").strip(),
                snapshot_payload=_compact_snapshot_payload(breakdown),
            )
            created = True
            should_notify = notify

    if should_notify:
        dispatch_daily_close_notifications(daily_close, base_url=base_url)

    return daily_close, created


def run_due_auto_close(now: datetime.datetime | None = None) -> tuple[DailyClose | None, bool]:
    """Run automatic End-of-Day close if enabled and local time is past cutoff."""
    store_settings = StoreSettings.get_solo()
    if not store_settings.eod_auto_close_enabled:
        return None, False

    current_dt = timezone.localtime(now or timezone.now(), timezone.get_current_timezone())
    if current_dt.time() < store_settings.eod_auto_close_time:
        return None, False

    today = current_dt.date()
    if DailyClose.objects.filter(business_date=today).exists():
        return None, False

    daily_close, created = close_business_day(
        today,
        actor=None,
        trigger_mode=DailyClose.TRIGGER_AUTO,
        notify=True,
    )
    return daily_close, created
