from django.db import migrations


def create_granular_approval_permissions(apps, schema_editor):
    Permission = apps.get_model("auth", "Permission")
    Group = apps.get_model("auth", "Group")
    ContentType = apps.get_model("contenttypes", "ContentType")

    content_type, _ = ContentType.objects.get_or_create(
        app_label="inventory",
        model="userprofile",
    )

    definitions = {
        "manage_suppliers": "Can create and edit saved suppliers",
        "bulk_approve_stock_receipts": "Can bulk-approve stock receipt lines",
        "approve_stocktake_counts": "Can approve stocktake counts (single and bulk)",
        "resolve_stocktake_issues": "Can resolve flagged stocktake issues",
        "merge_stocktake_duplicates": "Can merge duplicate stocktake counts",
        "cancel_stocktakes": "Can cancel open stocktake sessions",
    }
    perms = {}
    for codename, name in definitions.items():
        perm, _ = Permission.objects.get_or_create(
            content_type=content_type,
            codename=codename,
            defaults={"name": name},
        )
        if perm.name != name:
            perm.name = name
            perm.save(update_fields=["name"])
        perms[codename] = perm

    group_codes = {
        "Storekeeper": {"manage_suppliers"},
        "Inventory supervisor": {
            "manage_suppliers",
            "bulk_approve_stock_receipts",
            "approve_stocktake_counts",
            "resolve_stocktake_issues",
            "merge_stocktake_duplicates",
        },
        "Manager": set(definitions.keys()),
        "Owner / system administrator": set(definitions.keys()),
    }
    for group_name, codes in group_codes.items():
        group = Group.objects.filter(name=group_name).first()
        if group:
            group.permissions.add(*(perms[code] for code in codes))


class Migration(migrations.Migration):
    dependencies = [
        ("inventory", "0020_supplier_and_receipt_link"),
    ]

    operations = [
        migrations.RunPython(create_granular_approval_permissions, migrations.RunPython.noop),
    ]
