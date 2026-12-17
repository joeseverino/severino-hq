from django.db import migrations

# The webhook's record holds each attempt in the delivery log's newest page,
# by the guid HQ stores its event under, which no record stored before held,
# so its kind's shape refuses them. Dropped here, the next sweep reads the
# log again.
KIND = "github.webhook"


def read_again(apps, _schema_editor):
    apps.get_model("control_plane", "ProviderInventory").objects.filter(kind=KIND).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0109_a_commit_is_named_by_its_author"),
    ]

    operations = [
        migrations.RunPython(read_again, migrations.RunPython.noop),
    ]
