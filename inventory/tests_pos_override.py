import json
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Group, Permission, User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .access_control import PRESETS
from .models import (
    AuditLog,
    PosStockOverrideRequest,
    Product,
    StockMovement,
    StockReceipt,
    StockReceiptLine,
    StoreSettings,
    UserProfile,
)
from .permission_forms import StaffAccessForm


def _grant_custom(user, codenames):
    group, _ = Group.objects.get_or_create(name=PRESETS["custom"]["label"])
    group.permissions.clear()
    user.groups.add(group)
    perms = Permission.objects.filter(
        content_type__app_label="inventory",
        codename__in=codenames,
    )
    user.user_permissions.set(perms)


class PosStockOverrideTests(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_superuser("ovr-owner", "owner@example.com", "pw-Owner-12345")
        self.owner_profile, _ = UserProfile.objects.get_or_create(
            user=self.owner, defaults={"role": UserProfile.ROLE_ADMIN}
        )
        self.owner_profile.set_approval_pin("4829")
        self.owner_profile.save()

        self.manager = User.objects.create_user("ovr-manager", password="pw-Manager-12345")
        self.manager_profile = UserProfile.objects.create(user=self.manager, role=UserProfile.ROLE_ADMIN)
        self.manager_profile.set_approval_pin("7391")
        self.manager_profile.save()
        _grant_custom(self.manager, {"access_pos", "create_sale", "sync_offline_sales", "override_insufficient_stock"})

        self.cashier = User.objects.create_user("ovr-cashier", password="pw-Cashier-12345")
        UserProfile.objects.create(user=self.cashier, role=UserProfile.ROLE_CASHIER)
        _grant_custom(self.cashier, {"access_pos", "create_sale", "sync_offline_sales", "view_products"})

        self.product = Product.objects.create(
            name="Tetracycline",
            barcode="OVR-001",
            selling_price=Decimal("350.00"),
            units_per_pack=10,
        )
        self.settings = StoreSettings.get_solo()
        self.settings.pos_stock_override_mode = StoreSettings.OVERRIDE_STRICT
        self.settings.save()

    def _sale_payload(self, qty=3, ref="OVR-REF-1", **extra):
        payload = {
            "temp_receipt": ref,
            "cashier_name": "ovr-cashier",
            "discount_amount": "0.00",
            "tax_rate": "0.00",
            "amount_paid": str(Decimal("350.00") * qty),
            "items": [{"barcode": self.product.barcode, "sale_unit": "unit", "sale_quantity": qty}],
        }
        payload.update(extra)
        return payload

    def _sync_sale(self, payload):
        return self.client.post(
            reverse("api_sync_offline"),
            data=json.dumps({"sales": [payload]}),
            content_type="application/json",
        )

    def test_strict_mode_blocks_insufficient_stock(self):
        self.client.force_login(self.cashier)
        res = self._sync_sale(self._sale_payload(qty=3))
        self.assertEqual(res.status_code, 400)
        self.assertIn("Insufficient stock", res.json()["errors"][0]["error"])
        self.assertEqual(self.product.stock_on_hand, 0)
        self.assertFalse(StockMovement.objects.filter(product=self.product).exists())

    def test_remote_approval_reconciles_to_zero_and_logs_audit(self):
        self.settings.pos_stock_override_mode = StoreSettings.OVERRIDE_APPROVAL
        self.settings.save()

        self.client.force_login(self.cashier)
        req_res = self.client.post(
            reverse("api_pos_override_request"),
            data=json.dumps({"items": [{"barcode": self.product.barcode, "sale_unit": "unit", "sale_quantity": 3}]}),
            content_type="application/json",
        )
        self.assertEqual(req_res.status_code, 201)
        token = req_res.json()["token"]

        # Cashier cannot approve their own request remotely
        self.assertEqual(
            self.client.post(
                reverse("api_pos_override_decide", args=[token]),
                data=json.dumps({"decision": "approve"}),
                content_type="application/json",
            ).status_code,
            403,
        )

        # Manager sees it in pending queue and approves remotely
        self.client.force_login(self.manager)
        pending_res = self.client.get(reverse("api_pos_override_pending"))
        self.assertEqual(pending_res.status_code, 200)
        self.assertEqual(len(pending_res.json()["requests"]), 1)

        decide_res = self.client.post(
            reverse("api_pos_override_decide", args=[token]),
            data=json.dumps({"decision": "approve", "note": "Shelf has full tray"}),
            content_type="application/json",
        )
        self.assertEqual(decide_res.status_code, 200)
        self.assertEqual(decide_res.json()["status"], "approved")

        # Cashier completes sale using token
        self.client.force_login(self.cashier)
        sync_res = self._sync_sale(self._sale_payload(qty=3, ref="OVR-REMOTE-1", override_token=token))
        self.assertEqual(sync_res.status_code, 200)
        self.assertEqual(len(sync_res.json()["synced"]), 1)

        # Stock stays at 0 (never -3)
        self.assertEqual(self.product.stock_on_hand, 0)
        adj = StockMovement.objects.get(product=self.product, movement_type=StockMovement.ADJUSTMENT)
        self.assertEqual(adj.quantity, 3)
        self.assertEqual(adj.actor, self.manager)

        sale_mov = StockMovement.objects.get(product=self.product, movement_type=StockMovement.SALE)
        self.assertEqual(sale_mov.quantity, -3)

        audit = AuditLog.objects.get(object_type="inventory.posstockoverride")
        self.assertEqual(audit.metadata["method"], "remote")
        self.assertEqual(audit.metadata["cashier"], "ovr-cashier")
        self.assertEqual(audit.metadata["approver"], "ovr-manager")
        self.assertEqual(audit.metadata["items"][0]["shortfall"], 3)

        # Token is marked used and cannot be reused
        ovr = PosStockOverrideRequest.objects.get(token=token)
        self.assertEqual(ovr.status, PosStockOverrideRequest.STATUS_USED)
        reuse_res = self._sync_sale(self._sale_payload(qty=1, ref="OVR-REMOTE-2", override_token=token))
        self.assertEqual(reuse_res.status_code, 400)

        # Restock of +10 leaves stock at 10 (not 7)
        self.client.force_login(self.owner)
        receipt = StockReceipt.objects.create(reference="Post-Override Restock", created_by=self.owner, status=StockReceipt.STATUS_SUBMITTED)
        line = StockReceiptLine.objects.create(
            receipt=receipt, product=self.product, quantity_received=10,
            approved_quantity=10, status=StockReceiptLine.STATUS_APPROVED, entered_by=self.owner, approved_by=self.owner,
        )
        self.client.post(reverse("stock_receipt_apply", args=[receipt.pk]))
        self.assertEqual(self.product.stock_on_hand, 10)

    def test_pin_fallback_locks_after_five_failures_and_identifies_approver(self):
        self.settings.pos_stock_override_mode = StoreSettings.OVERRIDE_APPROVAL
        self.settings.save()

        self.client.force_login(self.cashier)
        req_res = self.client.post(
            reverse("api_pos_override_request"),
            data=json.dumps({"items": [{"barcode": self.product.barcode, "sale_unit": "unit", "sale_quantity": 2}]}),
            content_type="application/json",
        )
        token = req_res.json()["token"]
        pin_url = reverse("api_pos_override_pin", args=[token])

        # 5 wrong attempts lock out
        for i in range(5):
            bad = self.client.post(
                pin_url,
                data=json.dumps({"approver_id": self.manager.pk, "pin": "0000"}),
                content_type="application/json",
            )
            self.assertEqual(bad.status_code, 403 if i < 4 else 429)

        # Even valid PIN is blocked during lockout
        locked = self.client.post(
            pin_url,
            data=json.dumps({"approver_id": self.manager.pk, "pin": "7391"}),
            content_type="application/json",
        )
        self.assertEqual(locked.status_code, 429)

        # Clear cache lockout and verify valid PIN succeeds and records manager
        cache.clear()
        ok = self.client.post(
            pin_url,
            data=json.dumps({"approver_id": self.manager.pk, "pin": "7391"}),
            content_type="application/json",
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["approval_method"], "pin")

        sync_res = self._sync_sale(self._sale_payload(qty=2, ref="OVR-PIN-1", override_token=token))
        self.assertEqual(sync_res.status_code, 200)
        self.assertEqual(self.product.stock_on_hand, 0)
        audit = AuditLog.objects.get(object_type="inventory.posstockoverride")
        self.assertEqual(audit.metadata["method"], "pin")
        self.assertEqual(audit.metadata["approver"], "ovr-manager")

    def test_rejected_cancelled_expired_and_under_approved_tokens_are_blocked(self):
        self.settings.pos_stock_override_mode = StoreSettings.OVERRIDE_APPROVAL
        self.settings.save()
        self.client.force_login(self.cashier)

        # Create request for 2 units, approve, then try selling 5 -> rejected
        r1 = self.client.post(
            reverse("api_pos_override_request"),
            data=json.dumps({"items": [{"barcode": self.product.barcode, "sale_unit": "unit", "sale_quantity": 2}]}),
            content_type="application/json",
        )
        t1 = r1.json()["token"]
        PosStockOverrideRequest.objects.filter(token=t1).update(
            status=PosStockOverrideRequest.STATUS_APPROVED, decided_by=self.manager, approval_method="remote",
        )
        too_many = self._sync_sale(self._sale_payload(qty=5, ref="OVR-EXCESS", override_token=t1))
        self.assertEqual(too_many.status_code, 400)

        # Expired token
        r2 = PosStockOverrideRequest.objects.create(
            token="expiredtok123",
            cashier=self.cashier,
            items=[{"barcode": self.product.barcode, "name": self.product.name, "available_stock": 0, "requested_base": 2, "shortfall": 2}],
            status=PosStockOverrideRequest.STATUS_APPROVED,
            decided_by=self.manager,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        exp_res = self._sync_sale(self._sale_payload(qty=2, ref="OVR-EXP", override_token=r2.token))
        self.assertEqual(exp_res.status_code, 400)

        # Rejected token
        r3 = PosStockOverrideRequest.objects.create(
            token="rejectedtok123",
            cashier=self.cashier,
            items=[{"barcode": self.product.barcode, "name": self.product.name, "available_stock": 0, "requested_base": 2, "shortfall": 2}],
            status=PosStockOverrideRequest.STATUS_REJECTED,
            decided_by=self.manager,
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        rej_res = self._sync_sale(self._sale_payload(qty=2, ref="OVR-REJ", override_token=r3.token))
        self.assertEqual(rej_res.status_code, 400)

        # Cancel flow
        r4 = self.client.post(
            reverse("api_pos_override_request"),
            data=json.dumps({"items": [{"barcode": self.product.barcode, "sale_unit": "unit", "sale_quantity": 2}]}),
            content_type="application/json",
        )
        t4 = r4.json()["token"]
        cancel_res = self.client.post(reverse("api_pos_override_cancel", args=[t4]))
        self.assertEqual(cancel_res.status_code, 200)
        self.assertEqual(cancel_res.json()["status"], "cancelled")

    def test_direct_approver_in_approval_mode_skips_queue(self):
        self.settings.pos_stock_override_mode = StoreSettings.OVERRIDE_APPROVAL
        self.settings.save()
        self.client.force_login(self.manager)
        res = self._sync_sale(self._sale_payload(qty=4, ref="OVR-DIRECT-MGR", stock_override_confirmed=True))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.product.stock_on_hand, 0)
        audit = AuditLog.objects.get(object_type="inventory.posstockoverride")
        self.assertEqual(audit.metadata["method"], "direct_approver")
        self.assertEqual(audit.metadata["approver"], "ovr-manager")

    def test_direct_unsupervised_mode_and_dashboard_banner(self):
        self.settings.pos_stock_override_mode = StoreSettings.OVERRIDE_DIRECT
        self.settings.save()

        # Without confirmation checkbox/flag, server asks to confirm
        self.client.force_login(self.cashier)
        unconfirmed = self._sync_sale(self._sale_payload(qty=2, ref="OVR-UNCONF"))
        self.assertEqual(unconfirmed.status_code, 400)

        # With confirmation, sale completes and logs unsupervised override
        res = self._sync_sale(self._sale_payload(qty=2, ref="OVR-DIRECT-CASH", stock_override_confirmed=True))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.product.stock_on_hand, 0)
        audit = AuditLog.objects.get(object_type="inventory.posstockoverride")
        self.assertEqual(audit.metadata["method"], "direct_unsupervised")
        self.assertIsNone(audit.metadata["approver"])

        # Dashboard shows persistent warning banner and override summary
        self.client.force_login(self.owner)
        dash = self.client.get(reverse("dashboard"))
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, "Unsupervised POS stock override is ON.")
        self.assertContains(dash, "Recent POS stock overrides (items to count)")
        self.assertContains(dash, "Tetracycline")

    def test_staff_access_form_hashes_and_clears_approval_pin(self):
        form = StaffAccessForm(
            data={
                "username": self.manager.username,
                "first_name": "",
                "last_name": "",
                "email": "",
                "is_active": "on",
                "preset": "custom",
                "approval_pin": "5588",
            },
            instance=self.manager,
            actor=self.owner,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.manager_profile.refresh_from_db()
        self.assertNotEqual(self.manager_profile.approval_pin_hash, "5588")
        self.assertTrue(self.manager_profile.check_approval_pin("5588"))

        clear_form = StaffAccessForm(
            data={
                "username": self.manager.username,
                "first_name": "",
                "last_name": "",
                "email": "",
                "is_active": "on",
                "preset": "custom",
                "clear_approval_pin": "on",
            },
            instance=self.manager,
            actor=self.owner,
        )
        self.assertTrue(clear_form.is_valid(), clear_form.errors)
        clear_form.save()
        self.manager_profile.refresh_from_db()
        self.assertFalse(self.manager_profile.has_approval_pin)
