import base64
import datetime
import json
from decimal import Decimal
from io import StringIO
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth.models import Group, Permission, User
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .access_control import PRESETS
from .daily_close_service import (
    close_business_day,
    compute_day_sales_breakdown,
    compute_post_close_delta,
    run_due_auto_close,
)
from .models import (
    DailyClose,
    Product,
    Sale,
    SaleItem,
    StaffNotification,
    StoreSettings,
    WebPushSubscription,
)
from .webpush_utils import (
    build_vapid_headers,
    encrypt_webpush_payload,
    generate_vapid_keypair,
    send_webpush,
)


def _grant_codes(user, codes):
    perms = Permission.objects.filter(content_type__app_label="inventory", codename__in=codes)
    user.user_permissions.set(perms)


def _make_user(username, password="password123", email="", codes=None, group_name=None):
    user = User.objects.create_user(username=username, password=password, email=email)
    if group_name:
        group, _ = Group.objects.get_or_create(name=group_name)
        user.groups.add(group)
    if codes is not None:
        _grant_codes(user, codes)
    return user


class DailyCloseAggregationAndPermissionsTests(TestCase):
    def setUp(self):
        self.tz = timezone.get_current_timezone()
        self.business_date = datetime.date(2026, 12, 20)
        self.manager = _make_user(
            "manager",
            email="manager@example.com",
            codes=["view_daily_close", "perform_daily_close", "view_profit_information", "view_all_sales"],
        )
        self.viewer_no_profit = _make_user(
            "viewer_noprofit",
            email="noprofit@example.com",
            codes=["view_daily_close"],
        )
        self.closer_only = _make_user(
            "closer_only",
            codes=["perform_daily_close"],
        )
        self.cashier = _make_user(
            "cashier",
            codes=list(PRESETS["cashier"]["permissions"]),
        )
        self.product_a = Product.objects.create(
            name="Rice 5kg",
            barcode="111111",
            cost_price=Decimal("4000.00"),
            selling_price=Decimal("5000.00"),
        )
        self.product_b = Product.objects.create(
            name="Oil 1L",
            barcode="222222",
            cost_price=Decimal("1000.00"),
            selling_price=Decimal("1500.00"),
        )

    def _sale_at(self, dt, cashier, total, discount="0.00", tax="0.00", status=Sale.STATUS_COMPLETED, items=()):
        sale = Sale.objects.create(
            created_at=dt,
            cashier=cashier,
            cashier_name=cashier.username,
            total=Decimal(total),
            amount_paid=Decimal(total),
            discount_amount=Decimal(discount),
            tax_amount=Decimal(tax),
            status=status,
        )
        for product, qty, unit_price, line_total in items:
            SaleItem.objects.create(
                sale=sale,
                product=product,
                quantity=qty,
                sale_unit=SaleItem.SALE_UNIT,
                sale_quantity=qty,
                unit_price=Decimal(unit_price),
                line_total=Decimal(line_total),
            )
        return sale

    def test_day_breakdown_respects_lagos_timezone_and_reverts(self):
        # 23:30 UTC on Dec 19 == 00:30 Africa/Lagos on Dec 20 (should be INCLUDED)
        early_lagos = datetime.datetime(2026, 12, 19, 23, 30, tzinfo=datetime.timezone.utc)
        # 23:30 UTC on Dec 20 == 00:30 Africa/Lagos on Dec 21 (should be EXCLUDED)
        next_day_lagos = datetime.datetime(2026, 12, 20, 23, 30, tzinfo=datetime.timezone.utc)
        midday = timezone.make_aware(datetime.datetime(2026, 12, 20, 14, 15), self.tz)

        self._sale_at(
            early_lagos,
            self.cashier,
            "5000.00",
            items=[(self.product_a, 1, "5000.00", "5000.00")],
        )
        self._sale_at(
            midday,
            self.manager,
            "2800.00",
            discount="200.00",
            items=[(self.product_b, 2, "1500.00", "3000.00")],
        )
        self._sale_at(
            midday,
            self.cashier,
            "5000.00",
            status=Sale.STATUS_REVERTED,
            items=[(self.product_a, 1, "5000.00", "5000.00")],
        )
        self._sale_at(
            next_day_lagos,
            self.cashier,
            "9999.00",
            items=[(self.product_a, 1, "9999.00", "9999.00")],
        )

        breakdown = compute_day_sales_breakdown(self.business_date)
        self.assertEqual(breakdown["net_sales_total"], Decimal("7800.00"))
        self.assertEqual(breakdown["discount_total"], Decimal("200.00"))
        self.assertEqual(breakdown["gross_sales_total"], Decimal("8000.00"))
        self.assertEqual(breakdown["completed_sales_count"], 2)
        self.assertEqual(breakdown["items_sold_count"], 3)
        self.assertEqual(breakdown["reverted_sales_count"], 1)
        self.assertEqual(breakdown["reverted_sales_total"], Decimal("5000.00"))
        self.assertEqual(breakdown["estimated_cost_total"], Decimal("6000.00"))
        self.assertEqual(breakdown["estimated_profit_total"], Decimal("1800.00"))
        self.assertEqual(len(breakdown["cashier_breakdown"]), 2)
        self.assertEqual(len(breakdown["product_breakdown"]), 2)

    def test_empty_day_breakdown(self):
        breakdown = compute_day_sales_breakdown(datetime.date(2026, 12, 1))
        self.assertEqual(breakdown["net_sales_total"], Decimal("0.00"))
        self.assertEqual(breakdown["completed_sales_count"], 0)
        self.assertEqual(breakdown["items_sold_count"], 0)
        self.assertEqual(breakdown["sales"], [])

    def test_cashier_denied_daily_close_and_notifications(self):
        self.client.force_login(self.cashier)
        for url in [
            reverse("daily_close_list"),
            reverse("daily_close_detail", args=[self.business_date.isoformat()]),
            reverse("daily_close_export_csv", args=[self.business_date.isoformat()]),
            reverse("notification_list"),
        ]:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 302)

        resp = self.client.post(reverse("daily_close_submit", args=[self.business_date.isoformat()]))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(DailyClose.objects.filter(business_date=self.business_date).exists())

    def test_closer_only_can_open_and_close_day_without_profit_leak(self):
        midday = timezone.make_aware(datetime.datetime(2026, 12, 20, 12, 0), self.tz)
        self._sale_at(midday, self.cashier, "5000.00", items=[(self.product_a, 1, "5000.00", "5000.00")])

        self.client.force_login(self.closer_only)
        resp = self.client.get(reverse("daily_close_list"))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Est. Profit")

        detail_resp = self.client.get(reverse("daily_close_detail", args=[self.business_date.isoformat()]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertNotContains(detail_resp, "Est. profit")
        self.assertNotContains(detail_resp, "4,000.00")

        post_resp = self.client.post(
            reverse("daily_close_submit", args=[self.business_date.isoformat()]),
            {"action": "close", "counted_cash": "4900.00", "notes": "Short by 100"},
        )
        self.assertRedirects(post_resp, reverse("daily_close_detail", args=[self.business_date.isoformat()]))
        dc = DailyClose.objects.get(business_date=self.business_date)
        self.assertEqual(dc.counted_cash, Decimal("4900.00"))
        self.assertEqual(dc.cash_variance, Decimal("-100.00"))
        self.assertEqual(dc.notes, "Short by 100")

    def test_profit_gating_in_breakdown_and_notification_metadata_and_email(self):
        store = StoreSettings.get_solo()
        store.eod_notify_email_enabled = True
        store.eod_site_base_url = "https://shop.test"
        store.save()

        midday = timezone.make_aware(datetime.datetime(2026, 12, 20, 12, 0), self.tz)
        self._sale_at(midday, self.cashier, "5000.00", items=[(self.product_a, 1, "5000.00", "5000.00")])

        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            close_business_day(self.business_date, actor=self.manager, notify=True)

        # In-app metadata gating
        mgr_notif = StaffNotification.objects.get(recipient=self.manager)
        viewer_notif = StaffNotification.objects.get(recipient=self.viewer_no_profit)
        self.assertIn("estimated_profit_total", mgr_notif.metadata)
        self.assertNotIn("estimated_profit_total", viewer_notif.metadata)
        # closer_only lacks view_daily_close so should not receive notification
        self.assertFalse(StaffNotification.objects.filter(recipient=self.closer_only).exists())

        # Email gating & clickable URL
        self.assertEqual(len(mail.outbox), 2)
        by_to = {m.to[0]: m for m in mail.outbox}
        expected_url = f"https://shop.test{reverse('daily_close_detail', args=[self.business_date.isoformat()])}"
        self.assertIn(expected_url, by_to["manager@example.com"].body)
        self.assertIn("Estimated profit", by_to["manager@example.com"].body)
        self.assertIn(expected_url, by_to["noprofit@example.com"].body)
        self.assertNotIn("Estimated profit", by_to["noprofit@example.com"].body)

        # Breakdown HTML gating
        self.client.force_login(self.viewer_no_profit)
        resp = self.client.get(reverse("daily_close_detail", args=[self.business_date.isoformat()]))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Est. profit")

        # Opening breakdown auto-marks unread notification as read
        viewer_notif.refresh_from_db()
        self.assertTrue(viewer_notif.is_read)

        self.client.force_login(self.manager)
        resp_mgr = self.client.get(reverse("daily_close_detail", args=[self.business_date.isoformat()]))
        self.assertContains(resp_mgr, "Est. profit")
        self.assertContains(resp_mgr, "1,000.00")

    def test_post_close_drift_and_refresh_snapshot(self):
        midday = timezone.make_aware(datetime.datetime(2026, 12, 20, 12, 0), self.tz)
        self._sale_at(midday, self.cashier, "5000.00", items=[(self.product_a, 1, "5000.00", "5000.00")])
        dc, created = close_business_day(self.business_date, actor=self.manager, counted_cash=Decimal("5000.00"), notify=True)
        self.assertTrue(created)
        self.assertEqual(dc.net_sales_total, Decimal("5000.00"))

        # Late offline sale syncs after close
        late = timezone.make_aware(datetime.datetime(2026, 12, 20, 21, 10), self.tz)
        self._sale_at(late, self.cashier, "1500.00", items=[(self.product_b, 1, "1500.00", "1500.00")])

        delta = compute_post_close_delta(dc)
        self.assertTrue(delta["has_drift"])
        self.assertEqual(delta["net_sales_delta"], Decimal("1500.00"))
        self.assertEqual(delta["completed_count_delta"], 1)

        # Refresh via view
        self.client.force_login(self.manager)
        self.client.post(
            reverse("daily_close_submit", args=[self.business_date.isoformat()]),
            {"action": "refresh"},
        )
        dc.refresh_from_db()
        self.assertEqual(dc.net_sales_total, Decimal("6500.00"))
        self.assertEqual(dc.cash_variance, Decimal("-1500.00"))

    def test_auto_close_cutoff_and_idempotency_and_command(self):
        store = StoreSettings.get_solo()
        store.eod_auto_close_enabled = True
        store.eod_auto_close_time = datetime.time(21, 0)
        store.save()

        before = timezone.make_aware(datetime.datetime(2026, 12, 20, 20, 59), self.tz)
        dc, created = run_due_auto_close(now=before)
        self.assertIsNone(dc)
        self.assertFalse(created)

        after = timezone.make_aware(datetime.datetime(2026, 12, 20, 21, 5), self.tz)
        dc, created = run_due_auto_close(now=after)
        self.assertIsNotNone(dc)
        self.assertTrue(created)
        self.assertEqual(dc.trigger_mode, DailyClose.TRIGGER_AUTO)
        self.assertEqual(dc.business_date, datetime.date(2026, 12, 20))

        # Running again is idempotent
        dc2, created2 = run_due_auto_close(now=after)
        self.assertIsNone(dc2)
        self.assertFalse(created2)

        # Force-close command on another date
        out = StringIO()
        call_command("run_daily_close", "--date", "2026-12-18", "--force", stdout=out)
        self.assertTrue(DailyClose.objects.filter(business_date=datetime.date(2026, 12, 18)).exists())
        self.assertIn("Closed business day 2026-12-18", out.getvalue())

    def test_notifications_summary_api_and_mark_read_flows(self):
        close_business_day(self.business_date, actor=self.manager, notify=True)
        close_business_day(datetime.date(2026, 12, 19), actor=self.manager, notify=True)

        self.client.force_login(self.manager)
        summary = self.client.get(reverse("api_notifications_summary"))
        self.assertEqual(summary.status_code, 200)
        data = summary.json()
        self.assertEqual(data["unread_count"], 2)
        first_id = data["latest"][0]["id"]

        mark_one = self.client.post(
            reverse("notification_mark_read", args=[first_id]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(mark_one.status_code, 200)
        self.assertEqual(mark_one.json()["unread_count"], 1)

        self.client.post(reverse("notification_mark_all_read"))
        self.assertEqual(StaffNotification.objects.filter(recipient=self.manager, is_read=False).count(), 0)

    def test_daily_close_export_csv_and_sale_list_date_filter(self):
        midday = timezone.make_aware(datetime.datetime(2026, 12, 20, 12, 0), self.tz)
        other_day = timezone.make_aware(datetime.datetime(2026, 12, 19, 12, 0), self.tz)
        self._sale_at(midday, self.cashier, "5000.00", items=[(self.product_a, 1, "5000.00", "5000.00")])
        self._sale_at(other_day, self.cashier, "1500.00", items=[(self.product_b, 1, "1500.00", "1500.00")])

        self.client.force_login(self.manager)
        csv_resp = self.client.get(reverse("daily_close_export_csv", args=[self.business_date.isoformat()]))
        self.assertEqual(csv_resp.status_code, 200)
        content = csv_resp.content.decode("utf-8")
        self.assertIn("5000.00", content)
        self.assertNotIn("1500.00", content)

        list_resp = self.client.get(reverse("sale_list") + "?date=2026-12-20")
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(list_resp.context["page_obj"].paginator.count, 1)

    def test_webpush_crypto_and_subscription_endpoints_and_410_cleanup(self):
        pub, priv = generate_vapid_keypair()
        headers = build_vapid_headers(
            "https://push.example.com/send/abc",
            subject="mailto:owner@example.com",
            public_key_b64=pub,
            private_key_b64=priv,
        )
        self.assertIn("Authorization", headers)
        self.assertTrue(headers["Authorization"].startswith("vapid t="))

        # Generate a fake UA subscription keypair and auth secret
        ua_priv = ec.generate_private_key(ec.SECP256R1())
        ua_pub_bytes = ua_priv.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        p256dh_b64 = base64.urlsafe_b64encode(ua_pub_bytes).rstrip(b"=").decode("ascii")
        auth_b64 = base64.urlsafe_b64encode(b"0123456789abcdef").rstrip(b"=").decode("ascii")
        encrypted = encrypt_webpush_payload(b'{"title":"Hi"}', p256dh_b64, auth_b64)
        self.assertGreater(len(encrypted), 86)

        with override_settings(
            WEBPUSH_VAPID_PUBLIC_KEY=pub,
            WEBPUSH_VAPID_PRIVATE_KEY=priv,
            WEBPUSH_VAPID_SUBJECT="mailto:owner@example.com",
        ):
            self.client.force_login(self.manager)
            sub_resp = self.client.post(
                reverse("api_push_subscribe"),
                data=json.dumps({
                    "endpoint": "https://push.example.com/send/sub1",
                    "keys": {"p256dh": p256dh_b64, "auth": auth_b64},
                }),
                content_type="application/json",
            )
            self.assertEqual(sub_resp.status_code, 200)
            sub = WebPushSubscription.objects.get(endpoint="https://push.example.com/send/sub1")
            self.assertTrue(sub.is_active)

            # Successful send
            ok_resp = MagicMock(status_code=201, text="")
            with patch("inventory.webpush_utils.requests.post", return_value=ok_resp) as mock_post:
                self.assertTrue(send_webpush(sub, {"title": "EOD", "body": "Done"}))
                mock_post.assert_called_once()
            sub.refresh_from_db()
            self.assertIsNotNone(sub.last_used_at)

            # Expired 410 deactivates subscription
            gone_resp = MagicMock(status_code=410, text="Gone")
            with patch("inventory.webpush_utils.requests.post", return_value=gone_resp):
                self.assertFalse(send_webpush(sub, {"title": "EOD", "body": "Done"}))
            sub.refresh_from_db()
            self.assertFalse(sub.is_active)

            # Re-subscribe and unsubscribe
            self.client.post(
                reverse("api_push_subscribe"),
                data=json.dumps({
                    "endpoint": "https://push.example.com/send/sub1",
                    "keys": {"p256dh": p256dh_b64, "auth": auth_b64},
                }),
                content_type="application/json",
            )
            unsub_resp = self.client.post(
                reverse("api_push_unsubscribe"),
                data=json.dumps({"endpoint": "https://push.example.com/send/sub1"}),
                content_type="application/json",
            )
            self.assertEqual(unsub_resp.status_code, 200)
            sub.refresh_from_db()
            self.assertFalse(sub.is_active)

    def test_reconciliation_update_notification_checkbox_and_silent_mode(self):
        store = StoreSettings.get_solo()
        store.eod_notify_email_enabled = True
        store.eod_site_base_url = "https://shop.test"
        store.save()

        midday = timezone.make_aware(datetime.datetime(2026, 12, 20, 12, 0), self.tz)
        self._sale_at(midday, self.cashier, "5000.00", items=[(self.product_a, 1, "5000.00", "5000.00")])

        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            close_business_day(self.business_date, actor=self.manager, notify=True)
            mail.outbox.clear()

            # Checkbox unchecked -> saves silently
            self.client.force_login(self.manager)
            self.client.post(
                reverse("daily_close_submit", args=[self.business_date.isoformat()]),
                {"action": "update_reconciliation", "counted_cash": "4800.00", "notes": "Recounting"},
            )
            self.assertEqual(len(mail.outbox), 0)
            dc = DailyClose.objects.get(business_date=self.business_date)
            self.assertEqual(dc.counted_cash, Decimal("4800.00"))
            self.assertEqual(dc.cash_variance, Decimal("-200.00"))

            # Checkbox checked -> sends clearly labeled Reconciliation Update
            self.client.post(
                reverse("daily_close_submit", args=[self.business_date.isoformat()]),
                {"action": "update_reconciliation", "counted_cash": "4950.00", "notes": "Final count", "notify_staff": "1"},
            )
            self.assertEqual(len(mail.outbox), 2)
            self.assertIn("Reconciliation Update", mail.outbox[0].subject)
            self.assertIn("4950.00", mail.outbox[0].body)
            self.assertTrue(
                StaffNotification.objects.filter(
                    recipient=self.manager,
                    title__startswith="Reconciliation Update:",
                ).exists()
            )

        # Detail template has the checkbox checked by default
        detail = self.client.get(reverse("daily_close_detail", args=[self.business_date.isoformat()]))
        self.assertContains(detail, 'name="notify_staff" value="1" checked')

    def test_reports_and_daily_close_visual_analytics(self):
        midday = timezone.make_aware(datetime.datetime(2026, 12, 20, 14, 0), self.tz)
        prev_day = timezone.make_aware(datetime.datetime(2026, 12, 19, 10, 0), self.tz)
        self._sale_at(prev_day, self.cashier, "2500.00", items=[(self.product_b, 1, "2500.00", "2500.00")])
        self._sale_at(midday, self.cashier, "5000.00", items=[(self.product_a, 1, "5000.00", "5000.00")])

        admin = _make_user(
            "reports_admin",
            codes=[
                "view_sales_reports", "view_daily_close", "perform_daily_close",
                "view_profit_information", "view_stock_valuation",
            ],
        )
        self.client.force_login(admin)

        list_resp = self.client.get(reverse("daily_close_list"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, "14-Day Sales Trend")

        detail_resp = self.client.get(reverse("daily_close_detail", args=[self.business_date.isoformat()]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "Sales by Category")
        self.assertContains(detail_resp, "Peak hour")
        self.assertContains(detail_resp, "+100.0% vs prev day")

        reports_resp = self.client.get(reverse("reports") + "?period=30d")
        self.assertEqual(reports_resp.status_code, 200)
        self.assertContains(reports_resp, "Daily Revenue Trend")
        self.assertContains(reports_resp, "Sales by Weekday")
        self.assertContains(reports_resp, "Peak Hours")
        self.assertContains(reports_resp, "Cashier Performance")
        self.assertContains(reports_resp, "Est. profit")

        # Without view_profit_information, profit stays hidden on reports
        no_profit = _make_user("reports_noprofit", codes=["view_sales_reports"])
        self.client.force_login(no_profit)
        np_resp = self.client.get(reverse("reports") + "?period=all")
        self.assertEqual(np_resp.status_code, 200)
        self.assertNotContains(np_resp, "Est. profit")
