import json
from decimal import Decimal

from django.contrib.auth.models import Group, Permission, User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from .access_control import PRESETS
from .models import (
    AuditLog,
    PosPriceFlagRequest,
    Product,
    StockReceipt,
    StockReceiptLine,
    UserProfile,
)
from .stocktake_models import StocktakeCount, StocktakeSession, StocktakeZone


def _grant_custom(user, codenames):
    group, _ = Group.objects.get_or_create(name=PRESETS["custom"]["label"])
    group.permissions.clear()
    user.groups.add(group)
    perms = Permission.objects.filter(
        content_type__app_label="inventory",
        codename__in=codenames,
    )
    user.user_permissions.set(perms)


class PosPriceFlagAndQuickPriceTests(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_superuser("pf-owner", "pf@example.com", "pw-Owner-12345")
        self.owner_profile, _ = UserProfile.objects.get_or_create(
            user=self.owner, defaults={"role": UserProfile.ROLE_ADMIN}
        )
        self.owner_profile.set_approval_pin("2468")
        self.owner_profile.save()

        self.manager = User.objects.create_user("pf-manager", password="pw-Manager-12345")
        self.manager_profile = UserProfile.objects.create(user=self.manager, role=UserProfile.ROLE_ADMIN)
        self.manager_profile.set_approval_pin("9753")
        self.manager_profile.save()
        _grant_custom(self.manager, {"access_pos", "create_sale", "sync_offline_sales", "change_selling_price"})

        self.cashier = User.objects.create_user("pf-cashier", password="pw-Cashier-12345")
        UserProfile.objects.create(user=self.cashier, role=UserProfile.ROLE_CASHIER)
        _grant_custom(self.cashier, {"access_pos", "create_sale", "sync_offline_sales", "view_products"})

        self.product = Product.objects.create(
            name="Ibuprofen",
            variant="400mg",
            barcode="PF-001",
            selling_price=Decimal("300.00"),
            units_per_pack=10,
            pack_selling_price=Decimal("2800.00"),
        )

    def test_remote_price_flag_update_and_audit(self):
        self.client.force_login(self.cashier)
        create_res = self.client.post(
            reverse("api_pos_price_flag_create"),
            data=json.dumps({
                "barcode": self.product.barcode,
                "suggested_selling_price": "400.00",
                "note": "Shelf tag reads 400",
            }),
            content_type="application/json",
        )
        self.assertEqual(create_res.status_code, 201)
        token = create_res.json()["token"]

        # Cashier cannot view pending queue or decide price flags
        self.assertEqual(self.client.get(reverse("api_pos_price_flag_pending")).status_code, 403)
        self.assertEqual(
            self.client.post(
                reverse("api_pos_price_flag_decide", args=[token]),
                data=json.dumps({"decision": "approve", "selling_price": "400.00"}),
                content_type="application/json",
            ).status_code,
            403,
        )

        # Manager sees pending flag and approves with edited price
        self.client.force_login(self.manager)
        pending = self.client.get(reverse("api_pos_price_flag_pending"))
        self.assertEqual(pending.status_code, 200)
        self.assertEqual(len(pending.json()["requests"]), 1)

        decide = self.client.post(
            reverse("api_pos_price_flag_decide", args=[token]),
            data=json.dumps({
                "decision": "approve",
                "selling_price": "450.00",
                "pack_selling_price": "4200.00",
            }),
            content_type="application/json",
        )
        self.assertEqual(decide.status_code, 200)
        self.product.refresh_from_db()
        self.assertEqual(self.product.selling_price, Decimal("450.00"))
        self.assertEqual(self.product.pack_selling_price, Decimal("4200.00"))

        # Cashier polls status and gets updated prices
        self.client.force_login(self.cashier)
        status = self.client.get(reverse("api_pos_price_flag_status", args=[token]))
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["status"], "approved")
        self.assertEqual(status.json()["selling_price"], "450.00")
        self.assertEqual(status.json()["effective_pack_selling_price"], "4200.00")

        audit = AuditLog.objects.filter(object_type="inventory.product", object_id=str(self.product.pk)).latest("id")
        self.assertEqual(audit.before["selling_price"], "300.00")
        self.assertEqual(audit.after["selling_price"], "450.00")
        self.assertEqual(audit.actor, self.manager)

    def test_price_flag_pin_fallback_locks_after_five_failures(self):
        self.client.force_login(self.cashier)
        create_res = self.client.post(
            reverse("api_pos_price_flag_create"),
            data=json.dumps({"barcode": self.product.barcode, "suggested_selling_price": "350.00"}),
            content_type="application/json",
        )
        token = create_res.json()["token"]
        pin_url = reverse("api_pos_price_flag_pin", args=[token])

        for i in range(5):
            bad = self.client.post(
                pin_url,
                data=json.dumps({"approver_id": self.manager.pk, "pin": "0000", "selling_price": "350.00"}),
                content_type="application/json",
            )
            self.assertEqual(bad.status_code, 403 if i < 4 else 429)

        cache.clear()
        ok = self.client.post(
            pin_url,
            data=json.dumps({"approver_id": self.manager.pk, "pin": "9753", "selling_price": "380.00"}),
            content_type="application/json",
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["approval_method"], "pin")
        self.product.refresh_from_db()
        self.assertEqual(self.product.selling_price, Decimal("380.00"))
        flag = PosPriceFlagRequest.objects.get(token=token)
        self.assertEqual(flag.decided_by, self.manager)

    def test_quick_price_permission_and_validation(self):
        url = reverse("api_product_quick_price", args=[self.product.pk])

        # Cashier denied
        self.client.force_login(self.cashier)
        self.assertEqual(
            self.client.post(url, data=json.dumps({"selling_price": "500.00"}), content_type="application/json").status_code,
            403,
        )

        # Manager blocked on negative and barcode-length prices
        self.client.force_login(self.manager)
        self.assertEqual(
            self.client.post(url, data=json.dumps({"selling_price": "-10"}), content_type="application/json").status_code,
            400,
        )
        self.assertEqual(
            self.client.post(url, data=json.dumps({"selling_price": "6154000372989"}), content_type="application/json").status_code,
            400,
        )

        # Valid update
        ok = self.client.post(
            url,
            data=json.dumps({"selling_price": "520.00", "pack_selling_price": "5000.00"}),
            content_type="application/json",
        )
        self.assertEqual(ok.status_code, 200)
        self.product.refresh_from_db()
        self.assertEqual(self.product.selling_price, Decimal("520.00"))
        self.assertEqual(self.product.pack_selling_price, Decimal("5000.00"))

    def test_receipt_and_stocktake_render_inline_price_edit_and_top_actions(self):
        self.client.force_login(self.owner)
        receipt = StockReceipt.objects.create(reference="Top Actions Test", created_by=self.owner)
        StockReceiptLine.objects.create(
            receipt=receipt, product=self.product, quantity_received=5, entered_by=self.owner,
        )
        rcpt_res = self.client.get(reverse("stock_receipt_detail", args=[receipt.pk]))
        self.assertEqual(rcpt_res.status_code, 200)
        self.assertContains(rcpt_res, "receipt-edit-price-btn")
        self.assertContains(rcpt_res, "Save &amp; Apply Directly")

        session = StocktakeSession.objects.create(
            name="Inline Price ST", created_by=self.owner, status=StocktakeSession.STATUS_REVIEW,
        )
        zone = StocktakeZone.objects.create(session=session, name="Main", is_complete=True)
        StocktakeCount.objects.create(
            session=session, zone=zone, product=self.product, good_quantity=4, counted_by=self.owner,
        )
        st_res = self.client.get(reverse("stocktake_detail", args=[session.pk]))
        self.assertEqual(st_res.status_code, 200)
        self.assertContains(st_res, "st-edit-price-btn")

        pos_res = self.client.get(reverse("pos"))
        self.assertEqual(pos_res.status_code, 200)
        self.assertContains(pos_res, "openPriceFlagModal")
        self.assertContains(pos_res, "price-flag-modal")
        self.assertContains(pos_res, "pf-pack-details")
        self.assertContains(pos_res, "pf-upp-input")

    def test_units_per_pack_update_requires_edit_products_and_blocks_barcode_scan(self):
        url = reverse("api_product_quick_price", args=[self.product.pk])

        # Manager with ONLY change_selling_price cannot change units_per_pack
        self.client.force_login(self.manager)
        denied = self.client.post(
            url,
            data=json.dumps({"selling_price": "300.00", "units_per_pack": "12"}),
            content_type="application/json",
        )
        self.assertEqual(denied.status_code, 403)
        self.product.refresh_from_db()
        self.assertEqual(self.product.units_per_pack, 10)

        # Barcode scan rejected as units_per_pack
        bad = self.client.post(
            url,
            data=json.dumps({"selling_price": "300.00", "units_per_pack": "6154000372989"}),
            content_type="application/json",
        )
        self.assertEqual(bad.status_code, 400)

        # Owner (has edit_products) updates units_per_pack and pack price cleanly
        self.client.force_login(self.owner)
        ok = self.client.post(
            url,
            data=json.dumps({"selling_price": "320.00", "units_per_pack": "12", "pack_selling_price": "3600.00"}),
            content_type="application/json",
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["units_per_pack"], 12)
        self.product.refresh_from_db()
        self.assertEqual(self.product.units_per_pack, 12)
        self.assertEqual(self.product.pack_selling_price, Decimal("3600.00"))

        # Remote price flag carrying suggested_units_per_pack
        self.client.force_login(self.cashier)
        flag_res = self.client.post(
            reverse("api_pos_price_flag_create"),
            data=json.dumps({
                "barcode": self.product.barcode,
                "suggested_selling_price": "350.00",
                "suggested_units_per_pack": "24",
                "suggested_pack_selling_price": "8000.00",
            }),
            content_type="application/json",
        )
        self.assertEqual(flag_res.status_code, 201)
        token = flag_res.json()["token"]
        self.assertEqual(flag_res.json()["suggested_units_per_pack"], 24)

        self.client.force_login(self.owner)
        decide = self.client.post(
            reverse("api_pos_price_flag_decide", args=[token]),
            data=json.dumps({
                "decision": "approve",
                "selling_price": "350.00",
                "units_per_pack": "24",
                "pack_selling_price": "8000.00",
            }),
            content_type="application/json",
        )
        self.assertEqual(decide.status_code, 200)
        self.assertEqual(decide.json()["units_per_pack"], 24)
        self.product.refresh_from_db()
        self.assertEqual(self.product.units_per_pack, 24)
        self.assertEqual(self.product.pack_selling_price, Decimal("8000.00"))
