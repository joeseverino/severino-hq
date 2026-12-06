"""Every stored refused part holds ``detail``, which ``StoredPart`` requires.

A snapshot read before refused parts carried their detail has none, and its
column would then refuse to load; such a part had no detail to say.
"""

from django.db import migrations


def _detailed(apps, _schema_editor):
    snapshots = apps.get_model("control_plane", "ProviderInventory").objects
    for snapshot in snapshots.exclude(refused_parts=[]):
        parts = [{"detail": "", **part} for part in snapshot.refused_parts or ()]
        if parts != snapshot.refused_parts:
            snapshots.filter(pk=snapshot.pk).update(refused_parts=parts)


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0093_an_operation_outlives_its_record"),
    ]

    operations = [
        migrations.RunPython(_detailed, migrations.RunPython.noop),
    ]
