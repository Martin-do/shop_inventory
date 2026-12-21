"""Views for Close of Business (End-of-Day) summaries, notifications & Web Push."""

import csv
import datetime
import json
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from .access_control import has_access
from .daily_close_service import (
    close_business_day,
    compute_daily_trend,
    compute_day_sales_breakdown,
    compute_post_close_delta,
)
from .models import DailyClose, StaffNotification, StoreSettings, WebPushSubscription
from .webpush_utils import is_webpush_configured


def _parse_date_or_404(date_str: str) -> datetime.date:
    try:
        return datetime.date.fromisoformat(date_str)
    except (TypeError, ValueError) as exc:
        raise Http404("Invalid business date.") from exc


def _parse_optional_decimal(raw_value: str) -> Decimal | None:
    cleaned = (raw_value or "").replace(",", "").strip()
    if not cleaned:
        return None
    val = Decimal(cleaned)
    if val < Decimal("0.00"):
        raise InvalidOperation("Negative cash count is not allowed.")
    return val.quantize(Decimal("0.01"))


def _can_open_daily_close(user) -> bool:
    return has_access(user, "view_daily_close") or has_access(user, "perform_daily_close")


def daily_close_list(request):
    if not _can_open_daily_close(request.user):
        messages.error(request, "Access denied. Your account does not have permission to view daily closes.")
        return redirect("dashboard")

    jump_date = request.GET.get("date", "").strip()
    if jump_date:
        try:
            parsed = datetime.date.fromisoformat(jump_date)
            return redirect("daily_close_detail", date_str=parsed.isoformat())
        except ValueError:
            messages.error(request, "Enter a valid date (YYYY-MM-DD).")

    today = timezone.localdate()
    today_breakdown = compute_day_sales_breakdown(today)
    today_close = DailyClose.objects.filter(business_date=today).first()
    today_delta = compute_post_close_delta(today_close, today_breakdown) if today_close else None
    trend_14d = compute_daily_trend(days=14, end_date=today)

    history_qs = DailyClose.objects.all().order_by("-business_date")
    paginator = Paginator(history_qs, 30)
    page_obj = paginator.get_page(request.GET.get("page"))

    store_settings = StoreSettings.get_solo()
    return render(
        request,
        "inventory/daily_close_list.html",
        {
            "today": today,
            "today_breakdown": today_breakdown,
            "today_close": today_close,
            "today_delta": today_delta,
            "trend_14d": trend_14d,
            "page_obj": page_obj,
            "store_settings": store_settings,
            "can_perform_close": has_access(request.user, "perform_daily_close"),
            "can_view_profit": has_access(request.user, "view_profit_information"),
            "can_view_notifications": has_access(request.user, "view_daily_close"),
        },
    )


def daily_close_detail(request, date_str: str):
    if not _can_open_daily_close(request.user):
        messages.error(request, "Access denied. Your account does not have permission to view daily closes.")
        return redirect("dashboard")

    business_date = _parse_date_or_404(date_str)
    breakdown = compute_day_sales_breakdown(business_date)
    daily_close = DailyClose.objects.filter(business_date=business_date).first()
    post_close_delta = compute_post_close_delta(daily_close, breakdown) if daily_close else None

    # Auto-mark any unread notification for this user & business day as read.
    if daily_close:
        StaffNotification.objects.filter(
            recipient=request.user,
            daily_close=daily_close,
            is_read=False,
        ).update(is_read=True, read_at=timezone.now())

    can_view_all_sales = has_access(request.user, "view_all_sales") or has_access(request.user, "reverse_sale")
    can_view_profit = has_access(request.user, "view_profit_information")
    can_perform_close = has_access(request.user, "perform_daily_close")
    can_export = has_access(request.user, "view_daily_close")

    return render(
        request,
        "inventory/daily_close_detail.html",
        {
            "business_date": business_date,
            "daily_close": daily_close,
            "breakdown": breakdown,
            "post_close_delta": post_close_delta,
            "prev_date": business_date - datetime.timedelta(days=1),
            "next_date": business_date + datetime.timedelta(days=1),
            "is_today": business_date == timezone.localdate(),
            "can_view_profit": can_view_profit,
            "can_perform_close": can_perform_close,
            "can_view_all_sales": can_view_all_sales,
            "can_export": can_export,
        },
    )


@require_POST
def daily_close_submit(request, date_str: str):
    if not has_access(request.user, "perform_daily_close"):
        messages.error(request, "Access denied. You do not have permission to close the business day.")
        return redirect("daily_close_detail", date_str=date_str)

    business_date = _parse_date_or_404(date_str)
    action = request.POST.get("action", "close").strip()
    notes = request.POST.get("notes", "").strip()
    raw_cash = request.POST.get("counted_cash", "")

    try:
        counted_cash = _parse_optional_decimal(raw_cash)
    except InvalidOperation:
        messages.error(request, "Counted cash must be a valid non-negative amount.")
        return redirect("daily_close_detail", date_str=business_date.isoformat())

    base_url = request.build_absolute_uri("/").rstrip("/")

    if action == "update_reconciliation":
        notify_staff = request.POST.get("notify_staff") == "1"
        daily_close, created = close_business_day(
            business_date,
            actor=request.user,
            trigger_mode=DailyClose.TRIGGER_MANUAL,
            counted_cash=counted_cash,
            notes=notes,
            notify=notify_staff,
            allow_update=True,
            base_url=base_url,
            notification_kind="reconciliation",
        )
        if notify_staff:
            messages.success(
                request,
                f"Reconciliation updated for {business_date.isoformat()} and authorised staff notified.",
            )
        else:
            messages.success(
                request,
                f"Reconciliation updated for {business_date.isoformat()}.",
            )
    elif action == "refresh":
        daily_close, created = close_business_day(
            business_date,
            actor=request.user,
            trigger_mode=DailyClose.TRIGGER_MANUAL,
            counted_cash=counted_cash,
            notes=notes,
            notify=True,
            allow_update=True,
            base_url=base_url,
            notification_kind="refresh",
        )
        messages.success(
            request,
            f"End-of-day snapshot refreshed and authorised staff notified for {business_date.isoformat()}.",
        )
    else:
        daily_close, created = close_business_day(
            business_date,
            actor=request.user,
            trigger_mode=DailyClose.TRIGGER_MANUAL,
            counted_cash=counted_cash,
            notes=notes,
            notify=True,
            allow_update=False,
            base_url=base_url,
        )
        if created:
            messages.success(
                request,
                f"Business day {business_date.isoformat()} closed (₦{daily_close.net_sales_total:,.2f}). Authorised staff have been notified.",
            )
        else:
            messages.info(
                request,
                f"Business day {business_date.isoformat()} was already closed. Use Refresh Snapshot to include late sales.",
            )

    return redirect("daily_close_detail", date_str=business_date.isoformat())


def daily_close_export_csv(request, date_str: str):
    if not has_access(request.user, "view_daily_close"):
        messages.error(request, "Access denied. Your account cannot export daily sales summaries.")
        return redirect("dashboard")

    business_date = _parse_date_or_404(date_str)
    breakdown = compute_day_sales_breakdown(business_date)

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="daily_sales_{business_date.isoformat()}.csv"'
    writer = csv.writer(response)
    writer.writerow([
        "Business Date",
        "Receipt",
        "Timestamp",
        "Cashier",
        "Customer",
        "Status",
        "Discount",
        "Tax",
        "Total",
        "Amount Paid",
        "Change",
    ])
    for sale in breakdown["sales"]:
        local_ts = timezone.localtime(sale.created_at, timezone.get_current_timezone()).strftime("%Y-%m-%d %H:%M:%S")
        writer.writerow([
            business_date.isoformat(),
            sale.receipt_number or f"#{sale.pk}",
            local_ts,
            sale.cashier_name or "-",
            sale.customer.name if sale.customer else "",
            sale.status,
            sale.discount_amount,
            sale.tax_amount,
            sale.total,
            sale.amount_paid,
            sale.change_due,
        ])
    return response


def notification_list(request):
    if not has_access(request.user, "view_daily_close"):
        messages.error(request, "Access denied. Your account does not receive EOD notifications.")
        return redirect("dashboard")

    qs = StaffNotification.objects.filter(recipient=request.user).select_related("daily_close").order_by("-created_at")
    unread_count = qs.filter(is_read=False).count()
    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(request.GET.get("page"))

    push_configured = is_webpush_configured()
    active_push_count = WebPushSubscription.objects.filter(user=request.user, is_active=True).count()
    vapid_public_key = getattr(settings, "WEBPUSH_VAPID_PUBLIC_KEY", "") if push_configured else ""

    return render(
        request,
        "inventory/notifications.html",
        {
            "page_obj": page_obj,
            "unread_count": unread_count,
            "push_configured": push_configured,
            "vapid_public_key": vapid_public_key,
            "active_push_count": active_push_count,
            "store_settings": StoreSettings.get_solo(),
        },
    )


@require_POST
def notification_mark_read(request, pk: int):
    notification = get_object_or_404(StaffNotification, pk=pk, recipient=request.user)
    if not notification.is_read:
        notification.is_read = True
        notification.read_at = timezone.now()
        notification.save(update_fields=["is_read", "read_at"])
    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", ""):
        unread_count = StaffNotification.objects.filter(recipient=request.user, is_read=False).count()
        return JsonResponse({"ok": True, "unread_count": unread_count})
    next_url = request.POST.get("next") or reverse("notification_list")
    if not next_url.startswith("/"):
        next_url = reverse("notification_list")
    return redirect(next_url)


@require_POST
def notification_mark_all_read(request):
    StaffNotification.objects.filter(recipient=request.user, is_read=False).update(
        is_read=True,
        read_at=timezone.now(),
    )
    messages.success(request, "All notifications marked as read.")
    return redirect("notification_list")


@require_GET
def api_notifications_summary(request):
    if not has_access(request.user, "view_daily_close"):
        return JsonResponse({"unread_count": 0, "latest": []})

    unread_qs = StaffNotification.objects.filter(recipient=request.user, is_read=False).order_by("-created_at")
    unread_count = unread_qs.count()
    latest = [
        {
            "id": n.pk,
            "title": n.title,
            "body": n.body,
            "target_url": n.target_url,
            "created_at": timezone.localtime(n.created_at).strftime("%b %d, %H:%M"),
            "category": n.category,
        }
        for n in unread_qs[:5]
    ]
    return JsonResponse({"unread_count": unread_count, "latest": latest})


@require_POST
def api_push_subscribe(request):
    if not has_access(request.user, "view_daily_close"):
        return JsonResponse({"error": "Permission denied."}, status=403)
    if not is_webpush_configured():
        return JsonResponse({"error": "Web Push VAPID keys are not configured on the server."}, status=400)

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON body."}, status=400)

    endpoint = (payload.get("endpoint") or "").strip()
    keys = payload.get("keys") or {}
    p256dh = (keys.get("p256dh") or "").strip()
    auth = (keys.get("auth") or "").strip()
    if not endpoint or not p256dh or not auth:
        return JsonResponse({"error": "Missing push subscription endpoint or encryption keys."}, status=400)

    sub, _ = WebPushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={
            "user": request.user,
            "p256dh": p256dh,
            "auth": auth,
            "user_agent": request.META.get("HTTP_USER_AGENT", "")[:255],
            "is_active": True,
        },
    )
    return JsonResponse({"ok": True, "subscription_id": sub.pk})


@require_POST
def api_push_unsubscribe(request):
    if not has_access(request.user, "view_daily_close"):
        return JsonResponse({"error": "Permission denied."}, status=403)

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON body."}, status=400)

    endpoint = (payload.get("endpoint") or "").strip()
    if endpoint:
        WebPushSubscription.objects.filter(user=request.user, endpoint=endpoint).update(is_active=False)
    else:
        WebPushSubscription.objects.filter(user=request.user, is_active=True).update(is_active=False)
    return JsonResponse({"ok": True})
