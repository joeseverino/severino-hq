from django.db import migrations

# A rehearsal's record names the image it rehearsed and how it stands, which
# the one stored before held neither of, so its kind's shape refuses it. The
# snapshot is a copy of the host's own file: dropped here, the next sweep
# stores the file the new host binary wrote.
KIND = "host.rehearsal"


def read_again(apps, _schema_editor):
    apps.get_model("control_plane", "ProviderInventory").objects.filter(kind=KIND).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0087_held_runs_are_not_read"),
    ]

    operations = [
        migrations.RunPython(read_again, migrations.RunPython.noop),
    ]
