from decimal import Decimal

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from .models import AuditLog, Product, Sale, StockMovement, UserProfile


class AuditHistoryTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username="admin", password="pass", is_staff=True)
        UserProfile.objects.create(user=self.admin, role=UserProfile.ROLE_ADMIN)
        self.cashier = User.objects.create_user(username="cashier", password="pass")
        UserProfile.objects.create(user=self.cashier, role=UserProfile.ROLE_CASHIER)

    def test_product_create_and_update_capture_before_after(self):
        self.client.force_login(self.admin)
        create_response = self.client.post(
            reverse("product_create"),
            {
                "name": "Milk",
                "barcode": "111",
                "selling_price": "1000.00",
                "cost_price": "0.00",
                "reorder_level": 5,
                "opening_stock": 0,
                "is_active": True,
            },
        )
        self.assertEqual(create_response.status_code, 302)
        product = Product.objects.get(barcode="111")

        update_response = self.client.post(
            reverse("product_update", args=[product.pk]),
            {
                "name": "Milk",
                "barcode": "111",
                "selling_price": "1200.00",
                "cost_price": "0.00",
                "reorder_level": 5,
                "is_active": True,
                "stock_adjustment_reason": "Price-only update",
            },
        )
        self.assertEqual(update_response.status_code, 302)

        create_log = AuditLog.objects.filter(
            object_type="inventory.product", object_id=str(product.pk), action="create"
        ).first()
        update_log = AuditLog.objects.filter(
            object_type="inventory.product", object_id=str(product.pk), action="update"
        ).first()
        self.assertIsNotNone(create_log)
        self.assertEqual(create_log.actor, self.admin)
        self.assertIsNotNone(update_log)
        self.assertEqual(update_log.before["selling_price"], "1000.00")
        self.assertEqual(update_log.after["selling_price"], "1200.00")

    def test_sale_and_stock_movement_receive_authenticated_actor(self):
        self.client.force_login(self.cashier)
        product = Product.objects.create(
            name="Bread", barcode="222", selling_price=Decimal("500.00")
        )
        StockMovement.objects.create(
            product=product,
            movement_type=StockMovement.RECEIVE,
            quantity=2,
            note="Opening stock",
        )

        self.client.post(reverse("pos_add"), {"barcode": "222", "quantity": 1})
        response = self.client.post(
            reverse("pos_checkout"),
            {"amount_paid": "500.00", "cashier_name": "Ignored client value"},
        )
        self.assertEqual(response.status_code, 302)

        sale = Sale.objects.get()
        movement = StockMovement.objects.filter(
            product=product, movement_type=StockMovement.SALE
        ).latest("id")
        self.assertEqual(sale.cashier, self.cashier)
        self.assertEqual(movement.actor, self.cashier)

    def test_receipt_number_uses_primary_key_and_is_unique(self):
        first = Sale.objects.create(total=1, amount_paid=1)
        second = Sale.objects.create(total=1, amount_paid=1)
        self.assertNotEqual(first.receipt_number, second.receipt_number)
        self.assertTrue(first.receipt_number.endswith(f"{first.pk:06d}"))

    def test_client_reference_is_unique(self):
        Sale.objects.create(total=1, amount_paid=1, client_reference="OFFLINE-1")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Sale.objects.create(total=1, amount_paid=1, client_reference="OFFLINE-1")

    def test_only_admin_can_view_history(self):
        self.client.force_login(self.cashier)
        response = self.client.get(reverse("audit_history"))
        self.assertEqual(response.status_code, 302)

        self.client.force_login(self.admin)
        response = self.client.get(reverse("audit_history"))
        self.assertEqual(response.status_code, 200)

    def test_history_export_available_to_admin(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("audit_export_csv"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("staff_action_history.csv", response["Content-Disposition"])

    def test_audit_detail_renders_human_friendly_product_diff(self):
        self.client.force_login(self.admin)
        product = Product.objects.create(
            name="Paracetamol",
            barcode="PARA-001",
            selling_price=Decimal("1000.00"),
        )
        self.client.post(
            reverse("product_update", args=[product.pk]),
            {
                "name": "Paracetamol",
                "barcode": "PARA-001",
                "selling_price": "1200.00",
                "cost_price": "0.00",
                "reorder_level": 5,
                "is_active": True,
                "stock_adjustment_reason": "Price update",
            },
        )
        update_log = AuditLog.objects.filter(
            object_type="inventory.product",
            object_id=str(product.pk),
            action="update",
        ).latest("id")

        response = self.client.get(reverse("audit_detail", args=[update_log.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "What Changed")
        self.assertContains(response, "Selling Price")
        self.assertContains(response, "₦1,000.00")
        self.assertContains(response, "₦1,200.00")
        self.assertNotContains(response, "{'changes':")

    def test_audit_detail_resolves_stock_movement_references_and_related_actions(self):
        self.client.force_login(self.admin)
        product = Product.objects.create(
            name="Chloramphenicol",
            barcode="6154000077280",
            selling_price=Decimal("500.00"),
        )
        StockMovement.objects.create(
            product=product,
            movement_type=StockMovement.RECEIVE,
            quantity=5,
            note="Initial stock",
        )
        self.client.post(reverse("pos_add"), {"barcode": "6154000077280", "quantity": 1})
        self.client.post(
            reverse("pos_checkout"),
            {"amount_paid": "500.00"},
        )

        movement_log = AuditLog.objects.filter(
            object_type="inventory.stockmovement",
            action="create",
        ).latest("id")

        response = self.client.get(reverse("audit_detail", args=[movement_log.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sold 1 unit of Chloramphenicol (6154000077280)")
        self.assertContains(response, "Recorded Details")
        self.assertContains(response, "Other Changes in This Same Action")
        self.assertContains(response, "Point of Sale")
        self.assertNotContains(response, "{'actor':")

    def test_audit_history_groups_operations_and_filters_by_date(self):
        from datetime import timedelta
        from django.utils import timezone

        self.client.force_login(self.admin)
        product = Product.objects.create(
            name="Savoflox",
            barcode="8906078105819",
            selling_price=Decimal("1600.00"),
        )
        StockMovement.objects.create(
            product=product,
            movement_type=StockMovement.RECEIVE,
            quantity=10,
            note="Opening stock",
        )
        self.client.post(reverse("pos_add"), {"barcode": "8906078105819", "quantity": 1})
        self.client.post(reverse("pos_checkout"), {"amount_paid": "1600.00"})

        sale_log = AuditLog.objects.filter(object_type="inventory.sale", action="create").latest("id")
        old_log = AuditLog.objects.create(
            actor=self.admin,
            actor_name="admin",
            action=AuditLog.ACTION_LOGIN,
            summary="Old archived login event",
        )
        yesterday = timezone.now() - timedelta(days=3)
        AuditLog.objects.filter(pk=old_log.pk).update(created_at=yesterday)

        today_str = timezone.localdate().isoformat()
        response = self.client.get(
            reverse("audit_history"),
            {"date_from": today_str, "date_to": today_str},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sale")
        self.assertContains(response, "Stock Movement")
        self.assertContains(response, "audit-subitems")
        self.assertNotContains(response, "Old archived login event")
        self.assertContains(response, f"/history/{sale_log.pk}/")

    def test_audit_export_csv_respects_filters(self):
        self.client.force_login(self.admin)
        AuditLog.objects.create(
            actor=self.admin,
            actor_name="admin",
            action=AuditLog.ACTION_LOGIN,
            summary="Admin login event",
        )
        AuditLog.objects.create(
            actor=self.cashier,
            actor_name="cashier",
            action=AuditLog.ACTION_LOGOUT,
            summary="Cashier logout event",
        )

        response = self.client.get(reverse("audit_export_csv"), {"action": "login"})
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        self.assertIn("Admin login event", content)
        self.assertNotIn("Cashier logout event", content)
