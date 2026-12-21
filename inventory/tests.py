import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .forms import ProductForm, ReceiveStockForm
from .models import Category, Product, Sale, SaleItem, StockMovement, UserProfile
from .stocktake_models import StocktakeCount, StocktakeSession, StocktakeZone


def grant(user, *codenames):
    """Give a user specific inventory permissions."""
    from django.contrib.auth.models import Permission
    user.user_permissions.add(*Permission.objects.filter(
        content_type__app_label="inventory", codename__in=codenames
    ))
    return User.objects.get(pk=user.pk)


def make_product(barcode="1001", selling_price="10.00", reorder_level=5, stock=0):
    product = Product.objects.create(
        name=f"Item {barcode}",
        barcode=barcode,
        selling_price=Decimal(selling_price),
        reorder_level=reorder_level,
    )
    if stock:
        StockMovement.objects.create(
            product=product,
            movement_type=StockMovement.RECEIVE,
            quantity=stock,
            note="Setup",
        )
    return product


class StockModelTests(TestCase):
    def test_stock_on_hand_sums_signed_movements(self):
        product = make_product(stock=10)
        StockMovement.objects.create(
            product=product, movement_type=StockMovement.SALE, quantity=-3
        )
        self.assertEqual(product.stock_on_hand, 7)

    def test_stock_on_hand_uses_annotation_without_extra_query(self):
        make_product(stock=4)
        annotated = Product.objects.with_stock().get()
        with self.assertNumQueries(0):
            self.assertEqual(annotated.stock_on_hand, 4)

    def test_is_low_stock(self):
        product = make_product(reorder_level=5, stock=5)
        self.assertTrue(product.is_low_stock)
        StockMovement.objects.create(
            product=product, movement_type=StockMovement.RECEIVE, quantity=1
        )
        self.assertFalse(Product.objects.with_stock().get().is_low_stock)

    def test_stock_valuation_uses_pack_selling_price_for_full_packs(self):
        product = Product.objects.create(
            name="Syringe",
            barcode="PACK-VAL-1",
            selling_price=Decimal("100.00"),
            units_per_pack=10,
            pack_selling_price=Decimal("900.00"),
        )
        StockMovement.objects.create(
            product=product, movement_type=StockMovement.RECEIVE, quantity=23, note="Initial"
        )
        annotated = Product.objects.with_stock().get(pk=product.pk)
        # 2 full packs * 900 + 3 loose units * 100 = 2100.00
        self.assertEqual(annotated.stock_valuation, Decimal("2100.00"))


class AuthTests(TestCase):
    def test_protected_views_redirect_anonymous(self):
        for name in ["dashboard", "product_list", "pos", "reports"]:
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse("login"), response.url)

    def test_authenticated_access(self):
        user = User.objects.create_user("cashier", password="pw")
        self.client.force_login(user)
        response = self.client.get(reverse("dashboard"))
        self.assertRedirects(response, reverse("pos"))

        admin = User.objects.create_user("admin", password="pw", is_staff=True)
        self.client.force_login(admin)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)


class ProductFormTests(TestCase):
    def test_duplicate_barcode_rejected(self):
        make_product(barcode="555")
        form = ProductForm(data={
            "name": "Another",
            "barcode": "555",
            "selling_price": "5.00",
            "reorder_level": 5,
            "opening_stock": 0,
        })
        self.assertFalse(form.is_valid())
        self.assertIn("barcode", form.errors)

    def test_new_category_creates_and_assigns(self):
        form = ProductForm(data={
            "name": "Soda",
            "barcode": "8001",
            "selling_price": "3.00",
            "reorder_level": 5,
            "opening_stock": 0,
            "new_category": "Drinks",
        })
        self.assertTrue(form.is_valid(), form.errors)
        product = form.save()
        self.assertEqual(Category.objects.filter(name="Drinks").count(), 1)
        self.assertEqual(product.category.name, "Drinks")

    def test_new_category_reuses_existing_name(self):
        existing = Category.objects.create(name="Snacks")
        form = ProductForm(data={
            "name": "Chips",
            "barcode": "8002",
            "selling_price": "2.00",
            "reorder_level": 5,
            "opening_stock": 0,
            "new_category": "Snacks",
        })
        self.assertTrue(form.is_valid(), form.errors)
        product = form.save()
        self.assertEqual(Category.objects.filter(name="Snacks").count(), 1)
        self.assertEqual(product.category, existing)

    def test_invalid_submit_does_not_create_category(self):
        make_product(barcode="8003")
        form = ProductForm(data={
            "name": "Dup",
            "barcode": "8003",
            "selling_price": "2.00",
            "reorder_level": 5,
            "opening_stock": 0,
            "new_category": "Ghost",
        })
        self.assertFalse(form.is_valid())
        self.assertFalse(Category.objects.filter(name="Ghost").exists())

    def test_edit_keeps_same_barcode(self):
        product = make_product(barcode="777")
        form = ProductForm(
            data={
                "name": "Renamed",
                "barcode": "777",
                "selling_price": "9.00",
                "reorder_level": 3,
                "is_active": True,
            },
            instance=product,
        )
        self.assertTrue(form.is_valid(), form.errors)


class ProductViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("cashier", password="pw", is_staff=True)
        self.client.force_login(self.user)

    def test_create_ignores_opening_stock_and_starts_at_zero(self):
        response = self.client.post(reverse("product_create"), {
            "name": "Widget",
            "barcode": "9001",
            "selling_price": "12.50",
            "reorder_level": 5,
            "opening_stock": 8,
        })
        self.assertRedirects(response, reverse("product_list"))
        product = Product.objects.get(barcode="9001")
        self.assertEqual(product.stock_on_hand, 0)
        self.assertFalse(StockMovement.objects.filter(product=product).exists())

    def test_update_changes_price(self):
        product = make_product(barcode="9002", selling_price="10.00")
        response = self.client.post(reverse("product_update", args=[product.pk]), {
            "name": product.name,
            "barcode": "9002",
            "selling_price": "15.00",
            "reorder_level": 5,
            "is_active": True,
        })
        self.assertRedirects(response, reverse("product_list"))
        product.refresh_from_db()
        self.assertEqual(product.selling_price, Decimal("15.00"))

    def test_toggle_active(self):
        product = make_product(barcode="9003")
        self.assertTrue(product.is_active)
        self.client.post(reverse("product_toggle_active", args=[product.pk]))
        product.refresh_from_db()
        self.assertFalse(product.is_active)


    def test_product_list_exposes_pending_stocktake_quantity_without_changing_live_stock(self):
        product = make_product(barcode="9004", stock=0)
        session = StocktakeSession.objects.create(
            name="Opening Count",
            created_by=self.user,
            status=StocktakeSession.STATUS_COUNTING,
        )
        zone = StocktakeZone.objects.create(session=session, name="Shelf A")
        StocktakeCount.objects.create(
            session=session,
            zone=zone,
            product=product,
            good_quantity=14,
            approved_good_quantity=14,
            counted_by=self.user,
        )

        response = self.client.get(reverse("product_list"))

        self.assertEqual(response.status_code, 200)
        listed_product = next(item for item in response.context["products"] if item.pk == product.pk)
        self.assertEqual(listed_product.stock_on_hand, 0)
        self.assertEqual(listed_product.pending_stocktake_quantity, 14)
        self.assertEqual(response.context["pending_stocktake_session"], session)

class CheckoutTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("cashier", password="pw")
        grant(self.user, "access_pos", "create_sale", "sync_offline_sales",
              "view_own_sales", "view_all_sales", "apply_discount", "reverse_sale")
        self.client.force_login(self.user)
        self.product = make_product(barcode="4001", selling_price="10.00", stock=5)

    def _add_to_cart(self, quantity):
        return self.client.post(reverse("pos_add"), {"barcode": "4001", "quantity": quantity})

    def test_successful_checkout_decrements_stock(self):
        self._add_to_cart(2)
        response = self.client.post(reverse("pos_checkout"), {"amount_paid": "20.00", "cashier_name": "Sam"})
        sale = Sale.objects.get()
        self.assertRedirects(response, reverse("sale_receipt", args=[sale.pk]))
        self.assertEqual(sale.total, Decimal("20.00"))
        self.assertEqual(SaleItem.objects.count(), 1)
        self.assertEqual(self.product.stock_on_hand, 3)

    def test_add_to_cart_rejects_oversell(self):
        self._add_to_cart(99)
        self.assertEqual(self.client.session.get("cart", {}), {})

    def test_checkout_rejects_underpayment(self):
        self._add_to_cart(2)
        response = self.client.post(reverse("pos_checkout"), {"amount_paid": "5.00", "cashier_name": ""})
        self.assertRedirects(response, reverse("pos"))
        self.assertEqual(Sale.objects.count(), 0)
        self.assertEqual(self.product.stock_on_hand, 5)

    def test_checkout_rejects_when_stock_drops(self):
        self._add_to_cart(4)
        # Stock is removed after the item is already in the cart.
        StockMovement.objects.create(
            product=self.product, movement_type=StockMovement.ADJUSTMENT, quantity=-3
        )
        response = self.client.post(reverse("pos_checkout"), {"amount_paid": "40.00", "cashier_name": ""})
        self.assertRedirects(response, reverse("pos"))
        self.assertEqual(Sale.objects.count(), 0)

    def test_checkout_with_discount_and_tax(self):
        # Cart total: 2 items * 10.00 = 20.00
        # Discount: 5.00
        # Tax rate: 10%
        # Taxable amount: 20.00 - 5.00 = 15.00
        # Tax amount: 15.00 * 0.10 = 1.50
        # Final total: 15.00 + 1.50 = 16.50
        self._add_to_cart(2)
        response = self.client.post(reverse("pos_checkout"), {
            "amount_paid": "16.50",
            "cashier_name": "Sam",
            "discount_amount": "5.00",
            "tax_rate": "10.00",
        })
        sale = Sale.objects.get()
        self.assertRedirects(response, reverse("sale_receipt", args=[sale.pk]))
        self.assertEqual(sale.total, Decimal("16.50"))
        self.assertEqual(sale.discount_amount, Decimal("5.00"))
        self.assertEqual(sale.tax_amount, Decimal("1.50"))

    def test_checkout_with_customer(self):
        from .models import Customer
        customer = Customer.objects.create(name="Alice", phone="1234567890")
        self._add_to_cart(1)
        response = self.client.post(reverse("pos_checkout"), {
            "amount_paid": "10.00",
            "cashier_name": "Sam",
            "customer": customer.id,
        })
        sale = Sale.objects.get()
        self.assertEqual(sale.customer, customer)

    def test_revert_sale_restores_stock(self):
        self._add_to_cart(2)
        self.client.post(reverse("pos_checkout"), {"amount_paid": "20.00", "cashier_name": "Sam"})
        sale = Sale.objects.get()
        self.assertEqual(self.product.stock_on_hand, 3)
        self.assertEqual(sale.status, Sale.STATUS_COMPLETED)

        # Revert the sale
        response = self.client.post(reverse("sale_revert", args=[sale.pk]), {"reversal_reason": "Customer returned goods"})
        self.assertRedirects(response, reverse("sale_receipt", args=[sale.pk]))
        sale.refresh_from_db()
        self.assertEqual(sale.status, Sale.STATUS_REVERTED)
        self.assertEqual(self.product.stock_on_hand, 5)

    def test_legacy_checkout_can_sell_full_packs_and_deduct_base_units(self):
        self.product.units_per_pack = 2
        self.product.pack_selling_price = Decimal("18.00")
        self.product.save(update_fields=["units_per_pack", "pack_selling_price"])

        response = self.client.post(reverse("pos_add"), {
            "barcode": "4001",
            "sale_unit": "pack",
            "quantity": 2,
        })
        self.assertRedirects(response, reverse("pos"))

        response = self.client.post(reverse("pos_checkout"), {
            "amount_paid": "36.00",
            "cashier_name": "Sam",
        })
        sale = Sale.objects.get()
        item = sale.items.get()
        self.assertRedirects(response, reverse("sale_receipt", args=[sale.pk]))
        self.assertEqual(sale.total, Decimal("36.00"))
        self.assertEqual(item.sale_unit, "pack")
        self.assertEqual(item.sale_quantity, 2)
        self.assertEqual(item.quantity, 4)
        self.assertEqual(item.units_per_pack_snapshot, 2)
        self.assertEqual(item.unit_price, Decimal("18.00"))
        self.assertEqual(self.product.stock_on_hand, 1)

    def test_legacy_cart_checks_combined_pack_and_unit_stock(self):
        self.product.units_per_pack = 2
        self.product.save(update_fields=["units_per_pack"])
        self.client.post(reverse("pos_add"), {
            "barcode": "4001", "sale_unit": "pack", "quantity": 2,
        })
        self.client.post(reverse("pos_add"), {
            "barcode": "4001", "sale_unit": "unit", "quantity": 2,
        })
        lines, _total = __import__("inventory.views", fromlist=["_cart_lines"])._cart_lines(self.client.session["cart"])
        self.assertEqual(sum(line["quantity"] for line in lines), 4)

    def test_cannot_revert_already_reverted_sale(self):
        self._add_to_cart(1)
        self.client.post(reverse("pos_checkout"), {"amount_paid": "10.00", "cashier_name": "Sam"})
        sale = Sale.objects.get()
        self.client.post(reverse("sale_revert", args=[sale.pk]), {"reversal_reason": "Customer returned goods"})
        
        # Try reverting again
        response = self.client.post(reverse("sale_revert", args=[sale.pk]), {"reversal_reason": "Customer returned goods"})
        self.assertRedirects(response, reverse("sale_receipt", args=[sale.pk]))
        # Ensure it didn't add stock again
        self.assertEqual(self.product.stock_on_hand, 5)


from unittest.mock import patch
import os
from .models import BackupLog, StoreSettings
from .backup_utils import create_backup_zip, run_backup_job

class BackupTests(TestCase):
    def setUp(self):
        import contextlib
        import shutil
        import sqlite3
        import tempfile
        from types import SimpleNamespace

        self.staff_user = User.objects.create_user("admin", password="pw", is_staff=True)
        self.cashier_user = User.objects.create_user("cashier", password="pw", is_staff=False)
        self.product = make_product(barcode="4001", selling_price="10.00", stock=5)

        # Back up a small throwaway database file, not the test database: inside a
        # test that one is held open by the test's own transaction, and SQLite's
        # backup would wait on that lock forever.
        self.workdir = tempfile.mkdtemp(prefix="backup-test-")
        self.addCleanup(shutil.rmtree, self.workdir, ignore_errors=True)
        self.source_db = os.path.join(self.workdir, "source.sqlite3")
        with contextlib.closing(sqlite3.connect(self.source_db)) as conn:
            conn.execute("CREATE TABLE marker (value TEXT)")
            conn.execute("INSERT INTO marker VALUES ('backup-me')")
            conn.commit()
        media_dir = os.path.join(self.workdir, "media", "products")
        os.makedirs(media_dir)
        with open(os.path.join(media_dir, "item.jpg"), "wb") as handle:
            handle.write(b"image-bytes")

        fake_settings = SimpleNamespace(
            DATABASES={"default": {"NAME": self.source_db}},
            MEDIA_ROOT=os.path.join(self.workdir, "media"),
        )
        patcher = patch("inventory.backup_utils.settings", fake_settings)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_create_backup_zip(self):
        import contextlib
        import sqlite3
        import zipfile

        zip_path, filename = create_backup_zip()
        self.addCleanup(lambda: os.path.exists(zip_path) and os.remove(zip_path))
        self.assertTrue(os.path.exists(zip_path))
        self.assertTrue(filename.startswith("backup_"))
        self.assertTrue(filename.endswith(".zip"))

        with zipfile.ZipFile(zip_path) as archive:
            names = archive.namelist()
            self.assertIn("shop_inventory.sqlite3", names)
            self.assertIn("media/products/item.jpg", names)
            archive.extract("shop_inventory.sqlite3", self.workdir)

        with contextlib.closing(sqlite3.connect(os.path.join(self.workdir, "shop_inventory.sqlite3"))) as restored:
            self.assertEqual(restored.execute("SELECT value FROM marker").fetchone()[0], "backup-me")

    def test_backup_gives_up_instead_of_hanging_when_database_is_locked(self):
        import contextlib
        import sqlite3
        import threading

        from .backup_utils import backup_sqlite

        outcome = {}

        def attempt():
            try:
                backup_sqlite(os.path.join(self.workdir, "copy.sqlite3"), timeout_seconds=0.5)
            except Exception as error:  # noqa: BLE001 - the type is asserted below
                outcome["error"] = error

        # Another connection holds an exclusive lock on the database being backed up.
        with contextlib.closing(sqlite3.connect(self.source_db, isolation_level=None)) as blocker:
            blocker.execute("BEGIN EXCLUSIVE")
            worker = threading.Thread(target=attempt, daemon=True)
            worker.start()
            worker.join(timeout=20)
            self.assertFalse(worker.is_alive(), "backup_sqlite hung instead of giving up")
        self.assertIsInstance(outcome.get("error"), (TimeoutError, sqlite3.OperationalError))

    def test_backup_views_permissions(self):
        response = self.client.post(reverse("trigger_manual_backup"))
        self.assertEqual(response.status_code, 302)

        self.client.force_login(self.cashier_user)
        response = self.client.post(reverse("trigger_manual_backup"))
        self.assertEqual(response.status_code, 302)

        self.client.force_login(self.staff_user)
        response = self.client.post(reverse("trigger_manual_backup"))
        self.assertRedirects(response, reverse("settings_dashboard"))

    def test_run_backup_job_unconfigured(self):
        settings = StoreSettings.get_solo()
        settings.google_service_account_json = ""
        settings.google_drive_folder_id = ""
        settings.save()

        success, message = run_backup_job()
        self.assertFalse(success)
        self.assertIn("not configured", message)

        last_log = BackupLog.objects.first()
        self.assertIsNotNone(last_log)
        self.assertEqual(last_log.status, "failed")
        self.assertIn("not configured", last_log.error_message)

    @patch("inventory.backup_utils.upload_to_google_drive")
    def test_run_backup_job_configured_mocked(self, mock_upload):
        mock_upload.return_value = "mock_drive_file_id"

        settings = StoreSettings.get_solo()
        settings.google_service_account_json = '{"type": "service_account"}'
        settings.google_drive_folder_id = "mock_folder_id"
        settings.save()

        success, message = run_backup_job()
        self.assertTrue(success)
        self.assertIn("mock_drive_file_id", message)

        last_log = BackupLog.objects.first()
        self.assertEqual(last_log.status, "success")
        self.assertTrue(last_log.file_name.startswith("backup_"))


class RoleAndOfflineTests(TestCase):
    def setUp(self):
        from .models import UserProfile
        self.admin = User.objects.create_superuser(username="admin_user", email="admin@test.com", password="pw")
        
        self.cashier = User.objects.create_user(username="cashier_user", password="pw")
        UserProfile.objects.create(user=self.cashier, role=UserProfile.ROLE_CASHIER)

        self.stock_clerk = User.objects.create_user(username="stock_clerk_user", password="pw", is_staff=True)
        UserProfile.objects.create(user=self.stock_clerk, role=UserProfile.ROLE_STOCK_CLERK)

        self.product = make_product(barcode="7001", selling_price="25.00", stock=10)

    def test_role_access_permissions(self):
        # Cashier
        self.client.login(username="cashier_user", password="pw")
        self.assertEqual(self.client.get(reverse("pos")).status_code, 200)
        self.assertRedirects(self.client.get(reverse("dashboard")), reverse("pos"))
        self.assertRedirects(self.client.get(reverse("reports")), reverse("pos"))

        # Stock Clerk
        self.client.login(username="stock_clerk_user", password="pw")
        self.assertEqual(self.client.get(reverse("receive_stock")).status_code, 200)
        self.assertEqual(self.client.get(reverse("product_list")).status_code, 200)
        self.assertRedirects(self.client.get(reverse("pos")), reverse("receive_stock"))
        self.assertRedirects(self.client.get(reverse("dashboard")), reverse("receive_stock"))

        # Admin
        self.client.login(username="admin_user", password="pw")
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)
        self.assertEqual(self.client.get(reverse("pos")).status_code, 200)
        self.assertEqual(self.client.get(reverse("reports")).status_code, 200)

    def test_edit_product_form_is_catalogue_only(self):
        self.client.login(username="admin_user", password="pw")
        form = ProductForm(
            data={
                "name": self.product.name,
                "barcode": self.product.barcode,
                "selling_price": "25.00",
                "reorder_level": 5,
                "total_stock": 25,
                "adjustment_note": "Audit correction",
                "is_active": True,
            },
            instance=self.product,
        )
        self.assertNotIn("total_stock", form.fields)
        self.assertNotIn("adjustment_note", form.fields)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(self.product.stock_on_hand, 10)
        self.assertFalse(StockMovement.objects.filter(movement_type=StockMovement.ADJUSTMENT).exists())

    def test_receive_stock_uses_pending_receipt_workflow(self):
        from .models import StockReceipt

        self.client.login(username="stock_clerk_user", password="pw")
        response = self.client.post(reverse("stock_receipt_create"), {
            "reference": "Initial delivery",
        })
        receipt = StockReceipt.objects.get()
        self.assertRedirects(response, reverse("stock_receipt_detail", args=[receipt.pk]))

        response = self.client.post(reverse("stock_receipt_add_line", args=[receipt.pk]), {
            "barcode": "9999",
            "quantity": 20,
            "name": "Fresh Orange Juice",
            "selling_price": "15.00",
            "cost_price": "10.00",
            "reorder_level": 5,
            "note": "Initial delivery",
        })
        self.assertRedirects(response, reverse("stock_receipt_detail", args=[receipt.pk]))

        new_prod = Product.objects.get(barcode="9999")
        self.assertEqual(new_prod.name, "Fresh Orange Juice")
        self.assertEqual(new_prod.stock_on_hand, 0)
        self.assertEqual(receipt.lines.get(product=new_prod).quantity_received, 20)

    def test_api_active_catalog(self):
        self.product.units_per_pack = 12
        self.product.pack_selling_price = Decimal("270.00")
        self.product.save(update_fields=["units_per_pack", "pack_selling_price"])
        self.client.login(username="cashier_user", password="pw")
        response = self.client.get(reverse("api_active_catalog"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("products", data)
        item = next(p for p in data["products"] if p["barcode"] == "7001")
        self.assertEqual(item["units_per_pack"], 12)
        self.assertEqual(item["pack_price"], 270.0)

    def test_api_sync_offline_sales(self):
        self.client.login(username="cashier_user", password="pw")
        payload = {
            "sales": [
                {
                    "temp_receipt": "OFFLINE-101",
                    "cashier_name": "cashier_user",
                    "discount_amount": "2.00",
                    "tax_rate": "0.00",
                    "amount_paid": "50.00",
                    "items": [
                        {"barcode": "7001", "quantity": 2, "unit_price": "25.00"}
                    ]
                }
            ]
        }
        response = self.client.post(
            reverse("api_sync_offline"),
            data=json.dumps(payload),
            content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        res_data = response.json()
        self.assertEqual(len(res_data["synced"]), 1)
        self.assertEqual(res_data["synced"][0]["temp_receipt"], "OFFLINE-101")

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_on_hand, 8)
        sale = Sale.objects.get(pk=res_data["synced"][0]["sale_id"])
        self.assertEqual(sale.cashier_name, "cashier_user")
        self.assertEqual(sale.total, Decimal("48.00"))

    def test_pos_renders_manual_cart_quantity_input(self):
        self.client.login(username="cashier_user", password="pw")
        response = self.client.get(reverse("pos"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "cart-qty-input")
        self.assertContains(response, "setCartQty")
        self.assertContains(response, "parsed > 9999")

