from django.db import migrations

# HQ keeps a connection only for a provider it declares, and these are no
# longer declared: their rows are what a report kept before that held.
RETIRED = ("cloudflare_dns",)


def drop_retired(apps, _schema_editor):
    apps.get_model("control_plane", "ProviderConnection").objects.filter(provider__in=RETIRED).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0107_what_was_told_is_read_by_subject"),
    ]

    operations = [
        migrations.RunPython(drop_retired, migrations.RunPython.noop),
    ]
