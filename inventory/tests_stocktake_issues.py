from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Product, UserProfile
from .stocktake_issues import analyze_session_issues
from .stocktake_models import StocktakeCount, StocktakeRemovedCount, StocktakeSession, StocktakeZone
from .tests import grant


class StocktakeIssuesWorkflowTests(TestCase):
    def setUp(self):
        self.reviewer = User.objects.create_superuser("reviewer", "rev@example.com", "pw")
        self.jaden = User.objects.create_user("Jaden", password="pw", is_staff=True)
        UserProfile.objects.create(user=self.jaden, role=UserProfile.ROLE_ADMIN)
        grant(self.jaden, "view_assigned_stocktakes", "count_assigned_zones")
        self.jaden = User.objects.get(pk=self.jaden.pk)

        self.lekepee = User.objects.create_user("lekepee", password="pw", is_staff=True)
        UserProfile.objects.create(user=self.lekepee, role=UserProfile.ROLE_ADMIN)
        grant(self.lekepee, "view_assigned_stocktakes", "count_assigned_zones")
        self.lekepee = User.objects.get(pk=self.lekepee.pk)

        self.outsider = User.objects.create_user("outsider", password="pw", is_staff=True)
        grant(self.outsider, "view_assigned_stocktakes", "count_assigned_zones")
        self.outsider = User.objects.get(pk=self.outsider.pk)

        self.session = StocktakeSession.objects.create(
            name="First", created_by=self.reviewer, status=StocktakeSession.STATUS_COUNTING
        )
        self.zone = StocktakeZone.objects.create(session=self.session, name="Inner")
        self.zone.assigned_users.add(self.jaden, self.lekepee)

    def test_analyze_session_issues_detects_discrepancies_without_variant_false_positives(self):
        junk = Product.objects.create(name="6154000056186", barcode="JUNK-1", selling_price="0.00")
        url_junk = Product.objects.create(name="http://fidson.com/products", barcode="JUNK-2", selling_price="0.00")
        dup_a = Product.objects.create(name="ABF cream", barcode="MANUAL-1", selling_price="800.00")
        dup_b = Product.objects.create(name="ABF cream", barcode="6971161600306", selling_price="800.00")
        accu_a = Product.objects.create(name="Accu-check", barcode="ACC-1", selling_price="350.00")
        accu_b = Product.objects.create(name="Accu-Chek", barcode="ACC-2", selling_price="0.00")
        rufedol_bad = Product.objects.create(
            name="Rufedol Plus", variant="0108902292605524", barcode="MANUAL-RUF", selling_price="800.00"
        )
        rufedol_good = Product.objects.create(
            name="Rufedol Plus", variant="", barcode="0108902292605524", selling_price="800.00"
        )

        # Distinct variants must NOT be flagged as duplicates
        amox_500 = Product.objects.create(name="Amoxycillin", variant="500mg", barcode="AMX-500", selling_price="800.00")
        amox_125 = Product.objects.create(name="Amoxycillin", variant="125mg", barcode="AMX-125", selling_price="1000.00")

        pack_mismatch = Product.objects.create(name="Panadol", barcode="PAN-1", selling_price="500.00", units_per_pack=10)
        pack_low_price = Product.objects.create(
            name="Multichris", barcode="MUL-1", selling_price="900.00", units_per_pack=2, pack_selling_price="500.00"
        )
        pack_high_implied = Product.objects.create(
            name="Daravit", barcode="DAR-1", selling_price="5500.00", units_per_pack=3
        )
        clean = Product.objects.create(name="Clean Item", barcode="CLN-1", selling_price="500.00")

        c_junk = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=junk, good_quantity=0, counted_by=self.jaden)
        c_url = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=url_junk, good_quantity=0, counted_by=self.jaden)
        c_dup_a = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=dup_a, good_quantity=8, counted_by=self.lekepee)
        c_dup_b = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=dup_b, good_quantity=8, counted_by=self.lekepee)
        c_accu_a = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=accu_a, good_quantity=50, counted_by=self.lekepee)
        c_accu_b = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=accu_b, good_quantity=400, counted_by=self.jaden)
        c_ruf_bad = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=rufedol_bad, good_quantity=0, counted_by=self.jaden)
        c_ruf_good = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=rufedol_good, good_quantity=11, counted_by=self.jaden)
        StocktakeCount.objects.create(session=self.session, zone=self.zone, product=amox_500, good_quantity=20, counted_by=self.lekepee)
        StocktakeCount.objects.create(session=self.session, zone=self.zone, product=amox_125, good_quantity=7, counted_by=self.lekepee)
        c_pm = StocktakeCount.objects.create(
            session=self.session, zone=self.zone, product=pack_mismatch, good_quantity=5,
            count_entry_mode="packs", pack_count_entered=1, loose_units_entered=1, units_per_pack_snapshot=10,
            counted_by=self.lekepee,
        )
        c_plp = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=pack_low_price, good_quantity=3, counted_by=self.jaden)
        c_phi = StocktakeCount.objects.create(
            session=self.session, zone=self.zone, product=pack_high_implied, good_quantity=8,
            count_entry_mode="packs", pack_count_entered=2, loose_units_entered=2, units_per_pack_snapshot=3,
            counted_by=self.jaden,
        )
        c_clean = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=clean, good_quantity=5, counted_by=self.jaden)

        result = analyze_session_issues(self.session)
        by_id = {row["count"].pk: row["codes"] for row in result["items"]}

        self.assertNotIn(c_clean.pk, by_id)
        self.assertEqual(len(result["duplicate_groups"]), 3)
        self.assertIn("junk_name", by_id[c_junk.pk])
        self.assertIn("zero_qty", by_id[c_junk.pk])
        self.assertIn("unpriced", by_id[c_junk.pk])
        self.assertIn("junk_name", by_id[c_url.pk])
        self.assertIn("duplicate", by_id[c_dup_a.pk])
        self.assertIn("duplicate", by_id[c_dup_b.pk])
        self.assertIn("duplicate", by_id[c_accu_a.pk])
        self.assertIn("duplicate", by_id[c_accu_b.pk])
        self.assertIn("junk_name", by_id[c_ruf_bad.pk])
        self.assertIn("duplicate", by_id[c_ruf_bad.pk])
        self.assertIn("duplicate", by_id[c_ruf_good.pk])
        self.assertIn("pack_qty_mismatch", by_id[c_pm.pk])
        self.assertIn("pack_price_error", by_id[c_plp.pk])
        self.assertIn("pack_price_high", by_id[c_phi.pk])

    def test_flag_all_and_single_requires_review_permission(self):
        p_bad = Product.objects.create(name="999999", barcode="BAD-1", selling_price="0.00")
        p_ok = Product.objects.create(name="Good Item", barcode="OK-1", selling_price="100.00")
        c_bad = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=p_bad, good_quantity=0, counted_by=self.jaden)
        c_ok = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=p_ok, good_quantity=5, counted_by=self.jaden)

        self.client.force_login(self.jaden)
        self.client.post(reverse("stocktake_flag_issue", args=[self.session.pk]), {"mode": "all_detected"})
        c_bad.refresh_from_db()
        self.assertEqual(c_bad.status, StocktakeCount.STATUS_COUNTED)

        self.client.force_login(self.reviewer)
        self.client.post(reverse("stocktake_flag_issue", args=[self.session.pk]), {"mode": "all_detected"})
        c_bad.refresh_from_db()
        c_ok.refresh_from_db()
        self.assertEqual(c_bad.status, StocktakeCount.STATUS_RECOUNT)
        self.assertEqual(c_ok.status, StocktakeCount.STATUS_COUNTED)

        self.client.post(reverse("stocktake_flag_issue", args=[self.session.pk]), {
            "count_id": c_ok.pk, "note": "Check shelf bottom",
        })
        c_ok.refresh_from_db()
        self.assertEqual(c_ok.status, StocktakeCount.STATUS_RECOUNT)
        self.assertEqual(c_ok.note, "Check shelf bottom")

    def test_clerk_defaults_to_own_issues_resolves_pack_math_and_cannot_bypass_price_perms(self):
        p_jaden = Product.objects.create(name="Panadol", barcode="PAN-J", selling_price="500.00", units_per_pack=10)
        p_leke = Product.objects.create(name="Zero Leke", barcode="LEK-0", selling_price="100.00")
        c_jaden = StocktakeCount.objects.create(
            session=self.session, zone=self.zone, product=p_jaden, good_quantity=5,
            count_entry_mode="packs", pack_count_entered=1, loose_units_entered=1, units_per_pack_snapshot=10,
            status=StocktakeCount.STATUS_RECOUNT, note="Fix 1x10+1", counted_by=self.jaden,
        )
        c_leke = StocktakeCount.objects.create(
            session=self.session, zone=self.zone, product=p_leke, good_quantity=0,
            status=StocktakeCount.STATUS_RECOUNT, counted_by=self.lekepee,
        )

        # Outsider is blocked
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(reverse("stocktake_issues", args=[self.session.pk])).status_code, 302)

        # Jaden defaults to his own items
        self.client.force_login(self.jaden)
        res = self.client.get(reverse("stocktake_issues", args=[self.session.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertEqual([row["count"].pk for row in res.context["page_obj"]], [c_jaden.pk])
        self.assertNotContains(res, "Flag for Jaden")
        self.assertNotContains(res, "Flag all detected")

        # Jaden resolves pack math; attempted unauthorized product/price fields are ignored
        self.client.post(reverse("stocktake_resolve_issue", args=[c_jaden.pk]), {
            "action": "resolve",
            "count_entry_mode": "packs",
            "units_per_pack": "10",
            "pack_count": "1",
            "loose_units": "1",
            "product_name": "Hacked Name",
            "selling_price": "1.00",
            "note": "Verified 1 pack + 1 loose",
        })
        c_jaden.refresh_from_db()
        p_jaden.refresh_from_db()
        self.assertEqual(c_jaden.good_quantity, 11)
        self.assertEqual(c_jaden.approved_good_quantity, 11)
        self.assertEqual(c_jaden.status, StocktakeCount.STATUS_COUNTED)
        self.assertEqual(p_jaden.name, "Panadol")
        self.assertEqual(p_jaden.selling_price, Decimal("500.00"))
        self.assertEqual(c_leke.status, StocktakeCount.STATUS_RECOUNT)

    def test_remove_junk_issue_creates_audit_and_deactivates_unused_product(self):
        junk = Product.objects.create(name="6154000056186", barcode="JUNK-REM", selling_price="0.00")
        c_junk = StocktakeCount.objects.create(
            session=self.session, zone=self.zone, product=junk, good_quantity=0, counted_by=self.jaden
        )
        self.client.force_login(self.reviewer)
        self.client.post(reverse("stocktake_resolve_issue", args=[c_junk.pk]), {
            "action": "remove",
            "reason": "Scanned barcode into product name",
            "deactivate_product": "1",
        })
        self.assertFalse(StocktakeCount.objects.filter(pk=c_junk.pk).exists())
        self.assertTrue(StocktakeRemovedCount.objects.filter(product=junk, original_count_id=c_junk.pk).exists())
        junk.refresh_from_db()
        self.assertFalse(junk.is_active)

    def test_merge_duplicate_keep_and_sum_modes(self):
        keep_a = Product.objects.create(name="ABF cream", barcode="6971161600306", selling_price="800.00")
        drop_a = Product.objects.create(name="ABF cream", barcode="MANUAL-ABF", selling_price="800.00")
        c_keep_a = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=keep_a, good_quantity=8, counted_by=self.lekepee)
        c_drop_a = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=drop_a, good_quantity=8, counted_by=self.lekepee)

        keep_b = Product.objects.create(name="Diamet tablet", variant="500mg", barcode="6151006000090", selling_price="300.00")
        drop_b = Product.objects.create(name="Diamet tablet", variant="500mg", barcode="MANUAL-DIA", selling_price="300.00")
        c_keep_b = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=keep_b, good_quantity=30, counted_by=self.lekepee)
        c_drop_b = StocktakeCount.objects.create(session=self.session, zone=self.zone, product=drop_b, good_quantity=51, counted_by=self.jaden)

        self.client.force_login(self.reviewer)
        self.client.post(reverse("stocktake_merge_duplicate", args=[self.session.pk]), {
            "keep_count_id": c_keep_a.pk, "drop_count_id": c_drop_a.pk, "qty_mode": "keep",
        })
        c_keep_a.refresh_from_db()
        drop_a.refresh_from_db()
        self.assertEqual(c_keep_a.good_quantity, 8)
        self.assertFalse(StocktakeCount.objects.filter(pk=c_drop_a.pk).exists())
        self.assertTrue(StocktakeRemovedCount.objects.filter(product=drop_a).exists())
        self.assertFalse(drop_a.is_active)

        self.client.post(reverse("stocktake_merge_duplicate", args=[self.session.pk]), {
            "keep_count_id": c_keep_b.pk, "drop_count_id": c_drop_b.pk, "qty_mode": "sum",
        })
        c_keep_b.refresh_from_db()
        drop_b.refresh_from_db()
        self.assertEqual(c_keep_b.good_quantity, 81)
        self.assertFalse(StocktakeCount.objects.filter(pk=c_drop_b.pk).exists())
        self.assertFalse(drop_b.is_active)

    def test_split_and_apply_applies_approved_priced_and_moves_unresolved_to_followup(self):
        approved_prod = Product.objects.create(name="Ready Item", barcode="RDY-1", selling_price="500.00")
        unpriced_prod = Product.objects.create(name="Unpriced Item", barcode="UNP-1", selling_price="0.00")
        flagged_prod = Product.objects.create(name="Flagged Item", barcode="FLG-1", selling_price="200.00")

        StocktakeCount.objects.create(
            session=self.session, zone=self.zone, product=approved_prod,
            good_quantity=12, approved_good_quantity=12,
            status=StocktakeCount.STATUS_APPROVED, counted_by=self.jaden, approved_by=self.reviewer,
        )
        c_unpriced = StocktakeCount.objects.create(
            session=self.session, zone=self.zone, product=unpriced_prod,
            good_quantity=40, approved_good_quantity=40,
            status=StocktakeCount.STATUS_COUNTED, counted_by=self.lekepee,
        )
        c_flagged = StocktakeCount.objects.create(
            session=self.session, zone=self.zone, product=flagged_prod,
            good_quantity=8, approved_good_quantity=8,
            status=StocktakeCount.STATUS_RECOUNT, note="Check pack", counted_by=self.jaden,
        )
        self.zone.is_complete = True
        self.zone.save(update_fields=["is_complete"])
        self.session.status = StocktakeSession.STATUS_REVIEW
        self.session.save(update_fields=["status"])

        # Counter without apply_stocktakes cannot split-and-apply
        self.client.force_login(self.jaden)
        self.client.post(reverse("stocktake_split_and_apply", args=[self.session.pk]))
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, StocktakeSession.STATUS_REVIEW)

        # Reviewer/admin splits and applies
        self.client.force_login(self.reviewer)
        detail_res = self.client.get(reverse("stocktake_detail", args=[self.session.pk]))
        self.assertContains(detail_res, "Move 2 unresolved to follow-up")

        res = self.client.post(reverse("stocktake_split_and_apply", args=[self.session.pk]))
        self.assertRedirects(res, reverse("stocktake_detail", args=[self.session.pk]))

        self.session.refresh_from_db()
        self.assertEqual(self.session.status, StocktakeSession.STATUS_APPLIED)
        self.assertEqual(approved_prod.stock_on_hand, 12)
        self.assertEqual(unpriced_prod.stock_on_hand, 0)
        self.assertEqual(flagged_prod.stock_on_hand, 0)

        follow_up = StocktakeSession.objects.get(name="First (Follow-up)")
        self.assertEqual(follow_up.status, StocktakeSession.STATUS_COUNTING)
        follow_zone = follow_up.zones.get(name="Inner")
        self.assertFalse(follow_zone.is_complete)
        self.assertTrue(follow_zone.assigned_users.filter(pk=self.jaden.pk).exists())
        self.assertTrue(follow_zone.assigned_users.filter(pk=self.lekepee.pk).exists())

        c_unpriced.refresh_from_db()
        c_flagged.refresh_from_db()
        self.assertEqual(c_unpriced.session_id, follow_up.pk)
        self.assertEqual(c_unpriced.status, StocktakeCount.STATUS_COUNTED)
        self.assertEqual(c_flagged.session_id, follow_up.pk)
        self.assertEqual(c_flagged.status, StocktakeCount.STATUS_RECOUNT)
        self.assertEqual(c_flagged.note, "Check pack")

    def test_resolving_pack_price_high_clears_it_from_issues_queue(self):
        andrews = Product.objects.create(
            name="Andrews liver salt", barcode="6161105660286", selling_price="400.00", units_per_pack=50
        )
        c = StocktakeCount.objects.create(
            session=self.session, zone=self.zone, product=andrews, good_quantity=7,
            count_entry_mode="packs", pack_count_entered=0, loose_units_entered=7, units_per_pack_snapshot=50,
            counted_by=self.jaden,
        )
        self.assertEqual(analyze_session_issues(self.session)["total_issues"], 1)

        self.client.force_login(self.jaden)
        self.client.post(reverse("stocktake_resolve_issue", args=[c.pk]), {
            "action": "resolve",
            "count_entry_mode": "packs",
            "units_per_pack": "50",
            "pack_count": "0",
            "loose_units": "7",
        })
        c.refresh_from_db()
        self.assertEqual(c.note, "Resolved by Jaden")
        self.assertEqual(analyze_session_issues(self.session)["total_issues"], 0)
