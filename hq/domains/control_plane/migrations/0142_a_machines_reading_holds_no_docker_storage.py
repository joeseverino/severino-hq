"""A machine's stored reading no longer says what Docker holds on disk, and its shape admits no field it does not name."""

from django.db import migrations


def drop_storage(apps, _schema_editor):
    for row in apps.get_model("control_plane", "ProviderInventory").objects.filter(kind="machine.telemetry"):
        for record in row.records:
            record.get("docker", {}).pop("storage", None)
        row.save(update_fields=["records"])


class Migration(migrations.Migration):
    dependencies = [("control_plane", "0141_alter_capabilityrule_rule_and_more")]

    operations = [migrations.RunPython(drop_storage, migrations.RunPython.noop)]
