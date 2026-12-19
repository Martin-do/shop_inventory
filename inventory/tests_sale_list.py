from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Sale
from .tests import grant


class SaleListTests(TestCase):
    """A completed sale must be reachable again later, not just right after checkout."""

    def setUp(self):
        self.cashier_a = User.objects.create_user("list-cashier-a", password="pw-A-12345")
        self.cashier_b = User.objects.create_user("list-cashier-b", password="pw-B-12345")
        grant(self.cashier_a, "access_pos", "view_own_sales")
        grant(self.cashier_b, "access_pos", "view_own_sales")
        self.sale_a = Sale.objects.create(cashier=self.cashier_a, cashier_name="list-cashier-a", total=Decimal("500.00"), amount_paid=Decimal("500.00"))
        self.sale_b = Sale.objects.create(cashier=self.cashier_b, cashier_name="list-cashier-b", total=Decimal("700.00"), amount_paid=Decimal("700.00"))

    def test_cashier_sees_only_their_own_sales(self):
        self.client.force_login(self.cashier_a)
        response = self.client.get(reverse("sale_list"))
        receipts = [sale.pk for sale in response.context["page_obj"]]
        self.assertIn(self.sale_a.pk, receipts)
        self.assertNotIn(self.sale_b.pk, receipts)

    def test_view_all_sales_sees_everyone(self):
        manager = User.objects.create_user("list-manager", password="pw-Mgr-12345")
        grant(manager, "view_all_sales")
        self.client.force_login(manager)
        response = self.client.get(reverse("sale_list"))
        receipts = [sale.pk for sale in response.context["page_obj"]]
        self.assertIn(self.sale_a.pk, receipts)
        self.assertIn(self.sale_b.pk, receipts)

    def test_account_without_any_sales_permission_is_redirected(self):
        counter = User.objects.create_user("list-counter", password="pw-Count-12345")
        grant(counter, "view_products")
        self.client.force_login(counter)
        self.assertEqual(self.client.get(reverse("sale_list")).status_code, 302)

    def test_receipt_is_reachable_from_the_list(self):
        self.client.force_login(self.cashier_a)
        response = self.client.get(reverse("sale_list"))
        self.assertContains(response, reverse("sale_receipt", args=[self.sale_a.pk]))

    def test_search_filters_by_receipt_and_status(self):
        self.sale_b.status = Sale.STATUS_REVERTED
        self.sale_b.save(update_fields=["status"])
        manager = User.objects.create_user("list-manager-2", password="pw-Mgr-12345")
        grant(manager, "view_all_sales")
        self.client.force_login(manager)

        response = self.client.get(reverse("sale_list"), {"q": "list-cashier-a"})
        receipts = [sale.pk for sale in response.context["page_obj"]]
        self.assertEqual(receipts, [self.sale_a.pk])

        response = self.client.get(reverse("sale_list"), {"status": Sale.STATUS_REVERTED})
        receipts = [sale.pk for sale in response.context["page_obj"]]
        self.assertEqual(receipts, [self.sale_b.pk])

    def test_staff_with_reverse_sale_can_find_view_and_reverse_any_sale_without_print_hijack(self):
        from .tests import make_product
        from .models import SaleItem, StockMovement

        product = make_product(barcode="REV-900", selling_price="700.00", stock=5)
        SaleItem.objects.create(
            sale=self.sale_b,
            product=product,
            quantity=1,
            sale_unit="unit",
            sale_quantity=1,
            unit_price=Decimal("700.00"),
            line_total=Decimal("700.00"),
        )
        StockMovement.objects.create(product=product, movement_type=StockMovement.SALE, quantity=-1)

        reverser = User.objects.create_user("refund-clerk", password="pw-Rev-12345")
        grant(reverser, "access_pos", "reverse_sale")
        self.client.force_login(reverser)

        # Can open sale_list and see another cashier's sale + Refund / Reverse link
        list_res = self.client.get(reverse("sale_list"))
        self.assertEqual(list_res.status_code, 200)
        receipts = [sale.pk for sale in list_res.context["page_obj"]]
        self.assertIn(self.sale_b.pk, receipts)
        self.assertContains(list_res, f"{reverse('sale_receipt', args=[self.sale_b.pk])}?reverse=1")

        # Plain receipt view does NOT auto-trigger window.print(), and shows reversal form
        receipt_res = self.client.get(reverse("sale_receipt", args=[self.sale_b.pk]))
        self.assertEqual(receipt_res.status_code, 200)
        self.assertEqual(receipt_res.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertContains(receipt_res, 'id="reversal-form"')
        self.assertNotContains(receipt_res, "setTimeout(() => window.print()")

        # ?autoprint=1 right after POS checkout DOES auto-trigger window.print()
        autoprint_res = self.client.get(reverse("sale_receipt", args=[self.sale_b.pk]), {"autoprint": "1"})
        self.assertContains(autoprint_res, "setTimeout(() => window.print()")

        # Validation error renders right on sale_receipt instead of leaking to POS later
        bad_revert = self.client.post(
            reverse("sale_revert", args=[self.sale_b.pk]),
            {"reversal_reason": "no"},
            follow=True,
        )
        self.assertContains(bad_revert, "at least 5 characters")
        self.assertNotContains(bad_revert, "setTimeout(() => window.print()")

        # Valid reversal restores stock and renders confirmation message on sale_receipt
        good_revert = self.client.post(
            reverse("sale_revert", args=[self.sale_b.pk]),
            {"reversal_reason": "Customer returned wrong dosage"},
            follow=True,
        )
        self.sale_b.refresh_from_db()
        self.assertEqual(self.sale_b.status, Sale.STATUS_REVERTED)
        self.assertEqual(product.stock_on_hand, 5)
        self.assertContains(good_revert, "Stock levels restored.")
        self.assertContains(good_revert, "REVERTED / CANCELLED")

    def test_dashboard_sale_count_excludes_reverted_sales(self):
        owner = User.objects.create_superuser("dash-sale-owner", "", "pw-Owner-12345")
        self.sale_b.status = Sale.STATUS_REVERTED
        self.sale_b.save(update_fields=["status"])
        self.client.force_login(owner)
        res = self.client.get(reverse("dashboard"))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.context["sale_count"], 1)
