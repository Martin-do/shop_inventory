from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Product, StockMovement, StockReceipt, StockReceiptLine, UserProfile
from .stocktake_models import StocktakeCount, StocktakeSession, StocktakeZone


class StockReceiptWorkflowTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("owner_receipts", "owner@example.com", "pw")
        self.clerk = User.objects.create_user("receipt_clerk", password="pw")
        UserProfile.objects.create(user=self.clerk, role=UserProfile.ROLE_STOCK_CLERK)
        self.product = Product.objects.create(
            name="Paracetamol Syrup",
            barcode="RCPT-001",
            selling_price=Decimal("1200.00"),
        )

    def _draft_receipt(self):
        self.client.force_login(self.clerk)
        response = self.client.post(reverse("stock_receipt_create"), {
            "reference": "Supplier delivery A",
            "supplier": "Health Supplier",
            "invoice_reference": "INV-100",
        })
        receipt = StockReceipt.objects.get()
        self.assertRedirects(response, reverse("stock_receipt_detail", args=[receipt.pk]))
        return receipt

    def test_entry_and_submission_do_not_change_live_stock(self):
        receipt = self._draft_receipt()

        response = self.client.post(reverse("stock_receipt_add_line", args=[receipt.pk]), {
            "barcode": self.product.barcode,
            "quantity": "7",
            "note": "One carton opened",
        })
        self.assertRedirects(response, reverse("stock_receipt_detail", args=[receipt.pk]))
        line = receipt.lines.get(product=self.product)
        self.assertEqual(line.quantity_received, 7)
        self.assertEqual(self.product.stock_on_hand, 0)

        self.client.post(reverse("stock_receipt_submit", args=[receipt.pk]))
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, StockReceipt.STATUS_SUBMITTED)
        self.assertEqual(self.product.stock_on_hand, 0)

    def test_approved_receipt_adds_delta_to_existing_stock(self):
        StockMovement.objects.create(
            product=self.product,
            movement_type=StockMovement.RECEIVE,
            quantity=13,
            note="Existing balance",
        )
        receipt = self._draft_receipt()
        self.client.post(reverse("stock_receipt_add_line", args=[receipt.pk]), {
            "barcode": self.product.barcode,
            "quantity": "24",
        })
        self.client.post(reverse("stock_receipt_submit", args=[receipt.pk]))

        self.client.force_login(self.owner)
        line = receipt.lines.get()
        self.client.post(reverse("stock_receipt_review_line", args=[receipt.pk, line.pk]), {
            "approved_quantity": "24",
        })
        response = self.client.post(reverse("stock_receipt_apply", args=[receipt.pk]))

        self.assertRedirects(response, reverse("stock_receipt_detail", args=[receipt.pk]))
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, StockReceipt.STATUS_APPLIED)
        self.assertEqual(self.product.stock_on_hand, 37)
        movement = self.product.movements.filter(movement_type=StockMovement.RECEIVE).order_by("-id").first()
        self.assertEqual(movement.quantity, 24)
        self.assertEqual(movement.actor, self.owner)

    def test_reviewer_can_correct_quantity_before_apply(self):
        receipt = self._draft_receipt()
        self.client.post(reverse("stock_receipt_add_line", args=[receipt.pk]), {
            "barcode": self.product.barcode,
            "quantity": "10",
        })
        self.client.post(reverse("stock_receipt_submit", args=[receipt.pk]))

        self.client.force_login(self.owner)
        line = receipt.lines.get()
        self.client.post(reverse("stock_receipt_review_line", args=[receipt.pk, line.pk]), {
            "approved_quantity": "8",
        })
        self.client.post(reverse("stock_receipt_apply", args=[receipt.pk]))

        line.refresh_from_db()
        self.assertEqual(line.approved_quantity, 8)
        self.assertEqual(self.product.stock_on_hand, 8)

    def test_apply_is_blocked_while_product_is_in_active_stocktake(self):
        receipt = self._draft_receipt()
        self.client.post(reverse("stock_receipt_add_line", args=[receipt.pk]), {
            "barcode": self.product.barcode,
            "quantity": "5",
        })
        self.client.post(reverse("stock_receipt_submit", args=[receipt.pk]))

        session = StocktakeSession.objects.create(
            name="Still counting",
            created_by=self.owner,
            status=StocktakeSession.STATUS_COUNTING,
        )
        zone = StocktakeZone.objects.create(session=session, name="Main")
        StocktakeCount.objects.create(
            session=session,
            zone=zone,
            product=self.product,
            good_quantity=3,
            approved_good_quantity=3,
            counted_by=self.owner,
        )

        self.client.force_login(self.owner)
        line = receipt.lines.get()
        self.client.post(reverse("stock_receipt_review_line", args=[receipt.pk, line.pk]), {
            "approved_quantity": "5",
        })
        self.client.post(reverse("stock_receipt_apply", args=[receipt.pk]))

        receipt.refresh_from_db()
        self.assertEqual(receipt.status, StockReceipt.STATUS_SUBMITTED)
        self.assertEqual(self.product.stock_on_hand, 0)

    def test_new_product_can_be_registered_without_immediate_stock(self):
        receipt = self._draft_receipt()
        self.client.post(reverse("stock_receipt_add_line", args=[receipt.pk]), {
            "barcode": "NEW-RCPT-001",
            "name": "New Medicine",
            "quantity": "6",
            "selling_price": "2500.00",
            "cost_price": "1800.00",
            "reorder_level": "3",
        })

        product = Product.objects.get(barcode="NEW-RCPT-001")
        self.assertEqual(product.stock_on_hand, 0)
        self.assertEqual(receipt.lines.get(product=product).quantity_received, 6)


    def test_receipt_can_be_entered_as_packs_plus_loose_units(self):
        self.product.units_per_pack = 12
        self.product.save(update_fields=["units_per_pack"])
        receipt = self._draft_receipt()

        response = self.client.post(reverse("stock_receipt_add_line", args=[receipt.pk]), {
            "barcode": self.product.barcode,
            "count_entry_mode": "packs",
            "units_per_pack": "12",
            "pack_count": "2",
            "loose_units": "5",
            "quantity": "",
        })

        self.assertRedirects(response, reverse("stock_receipt_detail", args=[receipt.pk]))
        line = receipt.lines.get(product=self.product)
        self.assertEqual(line.quantity_received, 29)
        self.assertEqual(line.count_entry_mode, "packs")
        self.assertEqual(line.pack_count_entered, 2)
        self.assertEqual(line.loose_units_entered, 5)
        self.assertEqual(line.units_per_pack_snapshot, 12)
        self.assertEqual(self.product.stock_on_hand, 0)

    def test_pack_receipt_applies_base_units_after_approval(self):
        self.product.units_per_pack = 10
        self.product.save(update_fields=["units_per_pack"])
        receipt = self._draft_receipt()
        self.client.post(reverse("stock_receipt_add_line", args=[receipt.pk]), {
            "barcode": self.product.barcode,
            "count_entry_mode": "packs",
            "units_per_pack": "10",
            "pack_count": "3",
            "loose_units": "4",
        })
        self.client.post(reverse("stock_receipt_submit", args=[receipt.pk]))

        self.client.force_login(self.owner)
        line = receipt.lines.get()
        self.client.post(reverse("stock_receipt_review_line", args=[receipt.pk, line.pk]), {
            "approved_quantity": "34",
        })
        self.client.post(reverse("stock_receipt_apply", args=[receipt.pk]))

        self.assertEqual(self.product.stock_on_hand, 34)

    def test_repeated_pack_entries_normalize_loose_units(self):
        self.product.units_per_pack = 12
        self.product.save(update_fields=["units_per_pack"])
        receipt = self._draft_receipt()
        url = reverse("stock_receipt_add_line", args=[receipt.pk])
        self.client.post(url, {
            "barcode": self.product.barcode,
            "count_entry_mode": "packs",
            "units_per_pack": "12",
            "pack_count": "1",
            "loose_units": "8",
        })
        self.client.post(url, {
            "barcode": self.product.barcode,
            "count_entry_mode": "packs",
            "units_per_pack": "12",
            "pack_count": "2",
            "loose_units": "7",
        })

        line = receipt.lines.get(product=self.product)
        self.assertEqual(line.quantity_received, 51)
        self.assertEqual(line.pack_count_entered, 4)
        self.assertEqual(line.loose_units_entered, 3)

    def test_receipt_rejects_invalid_loose_units(self):
        self.product.units_per_pack = 10
        self.product.save(update_fields=["units_per_pack"])
        receipt = self._draft_receipt()

        self.client.post(reverse("stock_receipt_add_line", args=[receipt.pk]), {
            "barcode": self.product.barcode,
            "count_entry_mode": "packs",
            "units_per_pack": "10",
            "pack_count": "1",
            "loose_units": "10",
        })

        self.assertFalse(receipt.lines.exists())

    def test_new_receipt_product_can_store_pack_configuration(self):
        receipt = self._draft_receipt()
        self.client.post(reverse("stock_receipt_add_line", args=[receipt.pk]), {
            "barcode": "NEW-PACK-001",
            "name": "Pack Medicine",
            "selling_price": "100.00",
            "pack_selling_price": "950.00",
            "units_per_pack": "10",
            "count_entry_mode": "packs",
            "pack_count": "2",
            "loose_units": "1",
        })

        product = Product.objects.get(barcode="NEW-PACK-001")
        line = receipt.lines.get(product=product)
        self.assertEqual(product.units_per_pack, 10)
        self.assertEqual(product.pack_selling_price, Decimal("950.00"))
        self.assertEqual(line.quantity_received, 21)


class SafeProductDeleteTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("owner_delete", "delete@example.com", "pw")
        self.client.force_login(self.owner)

    def test_unused_product_can_be_deleted(self):
        product = Product.objects.create(
            name="Mistake Product",
            barcode="DELETE-ME",
            selling_price=Decimal("100.00"),
        )
        response = self.client.post(reverse("product_delete", args=[product.pk]))
        self.assertRedirects(response, reverse("product_list"))
        self.assertFalse(Product.objects.filter(pk=product.pk).exists())

    def test_product_with_stock_history_cannot_be_deleted(self):
        product = Product.objects.create(
            name="Historical Product",
            barcode="KEEP-ME",
            selling_price=Decimal("100.00"),
        )
        StockMovement.objects.create(
            product=product,
            movement_type=StockMovement.RECEIVE,
            quantity=1,
            note="History",
        )
        response = self.client.post(reverse("product_delete", args=[product.pk]))
        self.assertRedirects(response, reverse("product_list"))
        self.assertTrue(Product.objects.filter(pk=product.pk).exists())

    def test_product_with_removed_stocktake_audit_cannot_be_deleted(self):
        from .stocktake_models import StocktakeRemovedCount
        product = Product.objects.create(
            name="Removed Junk Scan",
            barcode="6154000056186",
            selling_price=Decimal("0.00"),
        )
        session = StocktakeSession.objects.create(name="First", created_by=self.owner)
        zone = StocktakeZone.objects.create(session=session, name="Inner")
        StocktakeRemovedCount.objects.create(
            session=session,
            zone=zone,
            product=product,
            original_count_id=1,
            snapshot={"good_quantity": 0},
            reason="Junk scan",
            removed_by=self.owner,
        )
        response = self.client.post(reverse("product_delete", args=[product.pk]))
        self.assertRedirects(response, reverse("product_list"))
        self.assertTrue(Product.objects.filter(pk=product.pk).exists())


class StockReceiptBulkApprovalTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("owner_bulk_rcpt", "bulk@example.com", "pw")
        self.clerk = User.objects.create_user("bulk_rcpt_clerk", password="pw")
        UserProfile.objects.create(user=self.clerk, role=UserProfile.ROLE_STOCK_CLERK)
        self.priced = Product.objects.create(name="Priced Syrup", barcode="BR-1", selling_price=Decimal("500.00"))
        self.unpriced = Product.objects.create(name="Unpriced Tablet", barcode="BR-2", selling_price=Decimal("0.00"))

    def test_bulk_approve_approves_priced_lines_skips_unpriced_and_logs_audit(self):
        from .models import AuditLog
        receipt = StockReceipt.objects.create(
            reference="DEL-BULK-1", created_by=self.clerk, status=StockReceipt.STATUS_SUBMITTED
        )
        line_priced = StockReceiptLine.objects.create(
            receipt=receipt, product=self.priced, quantity_received=12, entered_by=self.clerk
        )
        line_unpriced = StockReceiptLine.objects.create(
            receipt=receipt, product=self.unpriced, quantity_received=4, entered_by=self.clerk
        )

        self.client.force_login(self.owner)
        response = self.client.post(reverse("stock_receipt_approve_all", args=[receipt.pk]))
        self.assertRedirects(response, reverse("stock_receipt_detail", args=[receipt.pk]))

        line_priced.refresh_from_db()
        line_unpriced.refresh_from_db()
        self.assertEqual(line_priced.status, StockReceiptLine.STATUS_APPROVED)
        self.assertEqual(line_priced.approved_quantity, 12)
        self.assertEqual(line_unpriced.status, StockReceiptLine.STATUS_PENDING)
        self.assertTrue(
            AuditLog.objects.filter(
                object_type="inventory.stockreceiptline",
                object_id=str(line_priced.pk),
                action=AuditLog.ACTION_UPDATE,
            ).exists()
        )


class PersistentSupplierReceiptTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("sup-owner", "sup@example.com", "pw")
        self.clerk = User.objects.create_user("sup-clerk", password="pw")
        UserProfile.objects.create(user=self.clerk, role=UserProfile.ROLE_STOCK_CLERK)
        self.product = Product.objects.create(
            name="Amoxil Syrup", barcode="SUP-P1", selling_price=Decimal("1200.00")
        )

    def test_create_persistent_supplier_and_start_dated_delivery_in_one_click(self):
        from .models import Supplier
        self.client.force_login(self.clerk)
        res = self.client.post(reverse("stock_supplier_create"), {
            "name": "Fidson Healthcare",
            "phone": "08012345678",
            "notes": "Tuesdays",
        })
        self.assertRedirects(res, reverse("receive_stock"))
        supplier = Supplier.objects.get(name="Fidson Healthcare")

        list_res = self.client.get(reverse("receive_stock"))
        self.assertContains(list_res, "Fidson Healthcare")
        self.assertContains(list_res, "Receive stock")

        rec_res = self.client.post(reverse("stock_supplier_receive", args=[supplier.pk]), {
            "invoice_reference": "INV-99",
        })
        receipt = StockReceipt.objects.get(supplier_record=supplier)
        self.assertRedirects(rec_res, reverse("stock_receipt_detail", args=[receipt.pk]))
        self.assertEqual(receipt.supplier, "Fidson Healthcare")
        self.assertEqual(receipt.invoice_reference, "INV-99")
        self.assertTrue(receipt.reference.startswith("Fidson Healthcare — "))

    def test_supplier_detail_lists_only_its_deliveries_and_allows_updating_details(self):
        from .models import Supplier
        sup_a = Supplier.objects.create(name="Emzor Pharma")
        sup_b = Supplier.objects.create(name="May & Baker")
        r_a = StockReceipt.objects.create(
            reference="Emzor Batch 1", supplier=sup_a.name, supplier_record=sup_a, created_by=self.clerk
        )
        StockReceipt.objects.create(
            reference="M&B Batch 1", supplier=sup_b.name, supplier_record=sup_b, created_by=self.clerk
        )

        self.client.force_login(self.clerk)
        detail = self.client.get(reverse("stock_supplier_detail", args=[sup_a.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, r_a.reference)
        self.assertNotContains(detail, "M&B Batch 1")

        self.client.post(reverse("stock_supplier_detail", args=[sup_a.pk]), {
            "name": "Emzor Pharmaceuticals",
            "phone": "08099999999",
            "notes": "Updated",
        })
        sup_a.refresh_from_db()
        r_a.refresh_from_db()
        self.assertEqual(sup_a.name, "Emzor Pharmaceuticals")
        self.assertEqual(r_a.supplier, "Emzor Pharmaceuticals")

    def test_receipt_create_auto_creates_and_reuses_supplier_case_insensitively(self):
        from .models import Supplier
        self.client.force_login(self.clerk)
        self.client.post(reverse("stock_receipt_create"), {
            "supplier": "Orange Drugs",
        })
        self.assertEqual(Supplier.objects.count(), 1)
        sup = Supplier.objects.get()
        self.assertEqual(sup.name, "Orange Drugs")

        self.client.post(reverse("stock_receipt_create"), {
            "supplier": "orange drugs",
            "reference": "Orange Delivery #2",
        })
        self.assertEqual(Supplier.objects.count(), 1)
        self.assertEqual(StockReceipt.objects.filter(supplier_record=sup).count(), 2)

    def test_supplier_and_receipt_list_search_filters_both_sections(self):
        from .models import Supplier
        sup_fidson = Supplier.objects.create(name="Fidson Pharma", phone="08011112222", notes="Monday deliveries")
        sup_emzor = Supplier.objects.create(name="Emzor Labs", phone="08033334444", notes="Friday route")
        StockReceipt.objects.create(
            reference="Batch Alpha", supplier=sup_fidson.name, supplier_record=sup_fidson,
            invoice_reference="INV-ALPHA", created_by=self.clerk,
        )
        StockReceipt.objects.create(
            reference="Batch Beta", supplier=sup_emzor.name, supplier_record=sup_emzor,
            invoice_reference="INV-BETA", created_by=self.clerk,
        )

        self.client.force_login(self.clerk)
        by_name = self.client.get(reverse("receive_stock"), {"q": "Fidson"})
        self.assertContains(by_name, "Fidson Pharma")
        self.assertContains(by_name, "Batch Alpha")
        self.assertNotContains(by_name, "Emzor Labs")
        self.assertNotContains(by_name, "Batch Beta")

        by_phone = self.client.get(reverse("receive_stock"), {"q": "0803333"})
        self.assertContains(by_phone, "Emzor Labs")
        self.assertContains(by_phone, "Batch Beta")
        self.assertNotContains(by_phone, "Fidson Pharma")

        by_notes = self.client.get(reverse("receive_stock"), {"q": "Monday"})
        self.assertContains(by_notes, "Fidson Pharma")
        self.assertNotContains(by_notes, "Emzor Labs")

        by_invoice = self.client.get(reverse("receive_stock"), {"q": "INV-BETA"})
        self.assertContains(by_invoice, "Batch Beta")
        self.assertNotContains(by_invoice, "Batch Alpha")

    def test_supplier_detail_shows_resume_open_draft_link(self):
        from .models import Supplier
        supplier = Supplier.objects.create(name="May & Baker")
        draft = StockReceipt.objects.create(
            reference="M&B Draft 1", supplier=supplier.name, supplier_record=supplier, created_by=self.clerk
        )
        self.client.force_login(self.clerk)
        detail = self.client.get(reverse("stock_supplier_detail", args=[supplier.pk]))
        self.assertContains(detail, "Resume open draft (M&amp;B Draft 1)")
        self.assertContains(detail, reverse("stock_receipt_detail", args=[draft.pk]))

    def test_receipt_add_line_set_mode_replaces_units_and_packs(self):
        self.product.units_per_pack = 10
        self.product.save(update_fields=["units_per_pack"])
        receipt = StockReceipt.objects.create(reference="Edit Test", created_by=self.clerk)
        url = reverse("stock_receipt_add_line", args=[receipt.pk])
        self.client.force_login(self.clerk)

        self.client.post(url, {"barcode": self.product.barcode, "quantity": "8"})
        line = receipt.lines.get(product=self.product)
        self.assertEqual(line.quantity_received, 8)

        # Replace quantity in units mode using loose_units fallback
        self.client.post(url, {
            "barcode": self.product.barcode,
            "line_action": "set",
            "count_entry_mode": "units",
            "loose_units": "5",
            "quantity": "",
            "note": "Corrected count",
        })
        line.refresh_from_db()
        self.assertEqual(line.quantity_received, 5)
        self.assertEqual(line.count_entry_mode, "units")
        self.assertEqual(line.note, "Corrected count")

        # Replace quantity in packs mode
        self.client.post(url, {
            "barcode": self.product.barcode,
            "line_action": "set",
            "count_entry_mode": "packs",
            "units_per_pack": "10",
            "pack_count": "2",
            "loose_units": "3",
        })
        line.refresh_from_db()
        self.assertEqual(line.quantity_received, 23)
        self.assertEqual(line.count_entry_mode, "packs")
        self.assertEqual(line.pack_count_entered, 2)
        self.assertEqual(line.loose_units_entered, 3)

    def test_receipt_detail_renders_unified_entry_workspace(self):
        receipt = StockReceipt.objects.create(reference="Unified UI", created_by=self.clerk)
        self.client.force_login(self.clerk)
        res = self.client.get(reverse("stock_receipt_detail", args=[receipt.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "data-pack-counter")
        self.assertContains(res, "Single units")
        self.assertContains(res, "Packs + loose")
        self.assertContains(res, 'id="start-camera"')
        self.assertContains(res, 'data-suggest-field="name"')
        self.assertContains(res, "inventory/inventory_entry.css")
        self.assertContains(res, "inventory/inventory_entry.js")

    def test_api_product_search_enriches_metadata_and_gates_cost_price(self):
        from .models import Category

        cat = Category.objects.create(name="Antibiotics")
        product = Product.objects.create(
            name="Cefuroxime",
            variant="500mg",
            category=cat,
            barcode="MANUAL-TEST1234",
            cost_price=Decimal("450.00"),
            selling_price=Decimal("700.00"),
            units_per_pack=10,
            pack_selling_price=Decimal("6800.00"),
            reorder_level=4,
        )

        # User without cost permission does not receive cost_price
        cashier = User.objects.create_user("search-cashier", password="pw")
        UserProfile.objects.create(user=cashier, role=UserProfile.ROLE_CASHIER)
        self.client.force_login(cashier)
        res_cashier = self.client.get(reverse("api_product_search"), {"q": "Antibiotics"})
        self.assertEqual(res_cashier.status_code, 200)
        results = res_cashier.json()["results"]
        self.assertEqual(len(results), 1)
        row = results[0]
        self.assertEqual(row["id"], product.pk)
        self.assertEqual(row["barcode_display"], "No barcode")
        self.assertEqual(row["category"], "Antibiotics")
        self.assertEqual(row["selling_price"], "700.00")
        self.assertEqual(row["reorder_level"], 4)
        self.assertEqual(row["pack_selling_price"], "6800.00")
        self.assertNotIn("cost_price", row)

        # Variant search matches and cost permission unlocks cost_price
        owner = self.owner
        self.client.force_login(owner)
        res_owner = self.client.get(reverse("api_product_search"), {"q": "500mg"})
        self.assertEqual(res_owner.status_code, 200)
        owner_row = res_owner.json()["results"][0]
        self.assertEqual(owner_row["cost_price"], "450.00")

    def test_receipt_quick_apply_approves_and_applies_draft_in_one_click(self):
        receipt = StockReceipt.objects.create(reference="Quick Apply 1", created_by=self.clerk)
        StockReceiptLine.objects.create(
            receipt=receipt, product=self.product, quantity_received=15, entered_by=self.clerk,
        )

        # Clerk without apply permission is blocked
        self.client.force_login(self.clerk)
        self.client.post(reverse("stock_receipt_quick_apply", args=[receipt.pk]))
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, StockReceipt.STATUS_DRAFT)
        self.assertEqual(self.product.stock_on_hand, 0)

        # Owner applies draft directly in one click
        self.client.force_login(self.owner)
        res = self.client.post(reverse("stock_receipt_quick_apply", args=[receipt.pk]))
        self.assertRedirects(res, reverse("stock_receipt_detail", args=[receipt.pk]))
        receipt.refresh_from_db()
        line = receipt.lines.get()
        self.assertEqual(receipt.status, StockReceipt.STATUS_APPLIED)
        self.assertIsNotNone(receipt.submitted_at)
        self.assertEqual(line.status, StockReceiptLine.STATUS_APPROVED)
        self.assertEqual(line.approved_quantity, 15)
        self.assertEqual(self.product.stock_on_hand, 15)

    def test_receipt_quick_apply_blocks_unpriced_and_active_stocktake(self):
        unpriced = Product.objects.create(
            name="No Price Item", barcode="NP-QA-1", selling_price=Decimal("0.00"),
        )
        receipt = StockReceipt.objects.create(reference="Blocked QA", created_by=self.clerk)
        StockReceiptLine.objects.create(
            receipt=receipt, product=unpriced, quantity_received=4, entered_by=self.clerk,
        )
        self.client.force_login(self.owner)
        self.client.post(reverse("stock_receipt_quick_apply", args=[receipt.pk]))
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, StockReceipt.STATUS_DRAFT)
        self.assertEqual(unpriced.stock_on_hand, 0)

        # Now test active stocktake conflict
        receipt2 = StockReceipt.objects.create(reference="Conflict QA", created_by=self.clerk)
        StockReceiptLine.objects.create(
            receipt=receipt2, product=self.product, quantity_received=5, entered_by=self.clerk,
        )
        session = StocktakeSession.objects.create(
            name="Open Count", created_by=self.owner, status=StocktakeSession.STATUS_COUNTING,
        )
        zone = StocktakeZone.objects.create(session=session, name="Main")
        StocktakeCount.objects.create(
            session=session, zone=zone, product=self.product, good_quantity=2, counted_by=self.owner,
        )
        self.client.post(reverse("stock_receipt_quick_apply", args=[receipt2.pk]))
        receipt2.refresh_from_db()
        self.assertEqual(receipt2.status, StockReceipt.STATUS_DRAFT)
        self.assertEqual(self.product.stock_on_hand, 0)

    def test_supplier_list_counts_only_applied_deliveries(self):
        from .models import Supplier
        supplier = Supplier.objects.create(name="Delta Pharma")
        StockReceipt.objects.create(
            reference="Open Draft Only", supplier=supplier.name, supplier_record=supplier, created_by=self.clerk,
        )
        self.client.force_login(self.clerk)
        res = self.client.get(reverse("receive_stock"))
        sup_ctx = next(s for s in res.context["suppliers"] if s.pk == supplier.pk)
        self.assertEqual(sup_ctx.receipt_count, 0)
        self.assertIsNone(sup_ctx.last_receipt_at)
        self.assertIsNotNone(sup_ctx.open_draft)
        self.assertContains(res, "No deliveries recorded yet")
        self.assertContains(res, "button primary\" href=\"" + reverse("stock_receipt_detail", args=[sup_ctx.open_draft.pk]) + "\"")

        # After applying, count and last_receipt_at reflect the applied delivery
        draft = sup_ctx.open_draft
        StockReceiptLine.objects.create(
            receipt=draft, product=self.product, quantity_received=3, entered_by=self.clerk,
        )
        self.client.force_login(self.owner)
        self.client.post(reverse("stock_receipt_quick_apply", args=[draft.pk]))
        res_after = self.client.get(reverse("receive_stock"))
        sup_after = next(s for s in res_after.context["suppliers"] if s.pk == supplier.pk)
        self.assertEqual(sup_after.receipt_count, 1)
        self.assertIsNotNone(sup_after.last_receipt_at)

    def test_supplier_receive_reuses_empty_draft_unless_force_new(self):
        from .models import Supplier
        supplier = Supplier.objects.create(name="Alpha Meds")
        self.client.force_login(self.clerk)

        self.client.post(reverse("stock_supplier_receive", args=[supplier.pk]))
        self.assertEqual(StockReceipt.objects.filter(supplier_record=supplier).count(), 1)
        first = StockReceipt.objects.get(supplier_record=supplier)

        # Accidental second click without force_new reuses the empty draft
        res = self.client.post(reverse("stock_supplier_receive", args=[supplier.pk]))
        self.assertRedirects(res, reverse("stock_receipt_detail", args=[first.pk]))
        self.assertEqual(StockReceipt.objects.filter(supplier_record=supplier).count(), 1)

        # Explicit force_new=1 starts a second draft
        self.client.post(reverse("stock_supplier_receive", args=[supplier.pk]), {"force_new": "1"})
        self.assertEqual(StockReceipt.objects.filter(supplier_record=supplier).count(), 2)

    def test_receipt_discard_deletes_only_drafts(self):
        from .models import Supplier
        supplier = Supplier.objects.create(name="Discard Supplier")
        draft = StockReceipt.objects.create(
            reference="Discard Me", supplier=supplier.name, supplier_record=supplier, created_by=self.clerk,
        )
        self.client.force_login(self.clerk)
        res = self.client.post(reverse("stock_receipt_discard", args=[draft.pk]))
        self.assertRedirects(res, reverse("stock_supplier_detail", args=[supplier.pk]))
        self.assertFalse(StockReceipt.objects.filter(pk=draft.pk).exists())

        submitted = StockReceipt.objects.create(
            reference="Keep Me", supplier=supplier.name, supplier_record=supplier,
            created_by=self.clerk, status=StockReceipt.STATUS_SUBMITTED,
        )
        self.client.post(reverse("stock_receipt_discard", args=[submitted.pk]))
        self.assertTrue(StockReceipt.objects.filter(pk=submitted.pk).exists())
