from django.db import migrations

# A rehearsal no longer names a "setup" check, so its kind's shape refuses a
# record that still holds one: each is dropped from the stored records.
KIND = "host.rehearsal"
GONE = "setup"


def drop_setup(apps, _schema_editor):
    Inventory = apps.get_model("control_plane", "ProviderInventory")
    for inventory in Inventory.objects.filter(kind=KIND):
        records = [
            {**record, "checks": [check for check in record["checks"] if check.get("name") != GONE]}
            if isinstance(record, dict) and isinstance(record.get("checks"), list)
            else record
            for record in inventory.records
        ]
        if records != inventory.records:
            Inventory.objects.filter(pk=inventory.pk).update(records=records)


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0104_a_compose_edit_can_be_proposed"),
    ]

    operations = [
        migrations.RunPython(drop_setup, migrations.RunPython.noop),
    ]
