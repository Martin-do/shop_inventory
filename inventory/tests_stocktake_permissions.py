from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.urls import reverse

from .models import Product, UserProfile
from .permission_forms import StaffAccessForm
from .stocktake_models import StocktakeCount, StocktakeSession, StocktakeZone


class GranularStocktakeEntryTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_superuser("owner", "owner@example.com", "pw")
        self.counter = User.objects.create_user("counter_only", password="pw", is_staff=True)
        UserProfile.objects.create(user=self.counter, role=UserProfile.ROLE_ADMIN)
        self.count_permission = Permission.objects.get(
            content_type__app_label="inventory",
            codename="count_assigned_zones",
        )
        self.view_permission = Permission.objects.get(
            content_type__app_label="inventory",
            codename="view_assigned_stocktakes",
        )
        self.complete_permission = Permission.objects.get(
            content_type__app_label="inventory",
            codename="complete_stocktake_zones",
        )
        self.counter.user_permissions.add(self.count_permission, self.view_permission, self.complete_permission)
        self.session = StocktakeSession.objects.create(
            name="Opening Count",
            created_by=self.owner,
            status=StocktakeSession.STATUS_COUNTING,
        )
        self.zone = StocktakeZone.objects.create(session=self.session, name="Main shelf")
        self.zone.assigned_users.add(self.counter)
        self.client.force_login(self.counter)

    def test_assigned_counter_may_count_by_packs_without_editing_product_pack_setup(self):
        product = Product.objects.create(
            name="Pack Test", barcode="TEST-123", selling_price="100.00",
        )
        response = self.client.post(reverse("stocktake_save_count", args=[self.zone.pk]), {
            "barcode": product.barcode,
            "units_per_pack": "12",
            "pack_count": "2",
            "loose_units": "3",
            "count_entry_mode": "packs",
            "good_quantity": "27",
        })
        self.assertEqual(response.status_code, 200)
        count = StocktakeCount.objects.get(product=product, zone=self.zone)
        self.assertEqual(count.good_quantity, 27)
        self.assertEqual(count.pack_count_entered, 2)
        self.assertEqual(count.loose_units_entered, 3)
        self.assertEqual(count.units_per_pack_snapshot, 12)
        product.refresh_from_db()
        self.assertIsNone(product.units_per_pack)

    def test_assigned_counter_may_correct_count_pack_size_without_product_edit_access(self):
        product = Product.objects.create(
            name="Pack Correction", barcode="TEST-456", selling_price="100.00",
        )
        count = StocktakeCount.objects.create(
            session=self.session, zone=self.zone, product=product,
            good_quantity=4, approved_good_quantity=4, counted_by=self.counter,
        )
        response = self.client.post(reverse("stocktake_edit_record", args=[count.pk]), {
            "units_per_pack": "10",
            "pack_count": "3",
            "loose_units": "2",
            "count_entry_mode": "packs",
            "good_quantity": "32",
        })
        self.assertEqual(response.status_code, 200)
        count.refresh_from_db()
        self.assertEqual(count.good_quantity, 32)
        self.assertEqual(count.units_per_pack_snapshot, 10)
        product.refresh_from_db()
        self.assertIsNone(product.units_per_pack)

    def test_counter_permission_can_open_stocktake_list_detail_and_count_page(self):
        self.assertEqual(self.client.get(reverse("stocktake_list")).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("stocktake_detail", args=[self.session.pk])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("stocktake_count_zone", args=[self.zone.pk])).status_code,
            200,
        )

    def test_anonymous_stocktake_request_redirects_to_login(self):
        self.client.logout()
        response = self.client.get(reverse("stocktake_detail", args=[self.session.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse("login")))
        self.assertIn("next=", response.url)

    def test_counter_cannot_open_unassigned_zone(self):
        other_zone = StocktakeZone.objects.create(session=self.session, name="Store room")
        response = self.client.get(reverse("stocktake_count_zone", args=[other_zone.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("stocktake_list"))

    def test_counter_still_cannot_create_stocktake_session(self):
        response = self.client.get(reverse("stocktake_create"))
        self.assertEqual(response.status_code, 302)
        self.assertNotEqual(response.url, reverse("stocktake_create"))

    def test_saved_permissions_remain_selected_when_editor_reopens(self):
        form = StaffAccessForm(
            data={
                "username": self.counter.username,
                "first_name": "Test",
                "last_name": "Counter",
                "email": "",
                "is_active": "on",
                "preset": "inventory_counter",
                "permissions": [
                    self.view_permission.pk,
                    self.count_permission.pk,
                    self.complete_permission.pk,
                ],
            },
            instance=self.counter,
            actor=self.owner,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        reopened = StaffAccessForm(instance=User.objects.get(pk=self.counter.pk), actor=self.owner)
        checked_codes = {
            entry["codename"]
            for _, entries in reopened.permission_sections
            for entry in entries
            if entry["checked"]
        }
        self.assertEqual(
            checked_codes,
            {"view_assigned_stocktakes", "count_assigned_zones", "complete_stocktake_zones"},
        )
        self.assertEqual(reopened.fields["preset"].initial, "custom")

        self.client.force_login(self.owner)
        response = self.client.get(reverse("settings_staff_update", args=[self.counter.pk]))
        self.assertEqual(response.status_code, 200)
        for permission in (
            self.view_permission,
            self.count_permission,
            self.complete_permission,
        ):
            self.assertContains(
                response,
                f'value="{permission.pk}" data-code="{permission.codename}" checked',
                html=False,
            )

    def test_counter_with_legacy_admin_profile_cannot_see_or_run_review_apply_cancel(self):
        self.session.status = StocktakeSession.STATUS_REVIEW
        self.session.save(update_fields=["status"])
        product = Product.objects.create(name="Sugar", barcode="SUG-1", selling_price="250.00")
        StocktakeCount.objects.create(
            session=self.session, zone=self.zone, product=product,
            good_quantity=5, approved_good_quantity=5, counted_by=self.counter,
        )
        # self.counter has UserProfile.role == ROLE_ADMIN but only counter permissions
        response = self.client.get(reverse("stocktake_detail", args=[self.session.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Apply opening inventory")
        self.assertNotContains(response, "Approve all priced counts")
        self.assertNotContains(response, "Cancel stocktake")

        approve_res = self.client.post(reverse("stocktake_approve_all", args=[self.session.pk]))
        self.assertIn(approve_res.status_code, [302, 403])
        cancel_res = self.client.post(reverse("stocktake_cancel", args=[self.session.pk]), {"reason": "Not allowed"})
        self.assertIn(cancel_res.status_code, [302, 403])
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, StocktakeSession.STATUS_REVIEW)
