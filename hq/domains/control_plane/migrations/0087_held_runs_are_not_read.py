from django.db import migrations

# A run ends when its playbook ends, so no reading of held runs is declared,
# and a request for one would wait for a read that never comes.
RETIRED = "automation.held"


def forget(apps, _schema_editor):
    apps.get_model("control_plane", "ReadRequest").objects.filter(kind=RETIRED).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0086_dashboard_boxes_retired"),
    ]

    operations = [
        migrations.RunPython(forget, migrations.RunPython.noop),
    ]
