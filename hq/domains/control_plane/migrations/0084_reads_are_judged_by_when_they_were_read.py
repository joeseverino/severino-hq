"""Judge a read by when its provider was asked (``ProviderInventory.read_at``).

A request is answered by readings read after it, so it no longer notes the
pass that took it. Each stored reading's last try was when it was stored,
which is where its read time starts.
"""

from django.db import migrations, models

import hq.platform.application.derivations


def _tried(apps, schema_editor):
    ProviderInventory = apps.get_model("control_plane", "ProviderInventory")
    ProviderInventory.objects.update(read_at=models.F("updated_at"))


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0083_swept_status_is_what_its_sweep_read"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="readrequest",
            name="taken_at",
        ),
        migrations.AddField(
            model_name="providerinventory",
            name="read_at",
            field=models.DateTimeField(default=hq.platform.application.derivations._now),
        ),
        migrations.RunPython(_tried, migrations.RunPython.noop),
    ]
