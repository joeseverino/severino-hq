"""The table keeps both columns for the release before this one, which names
them in its every query. They are dropped in the release after."""

from django.db import migrations, models


def forget_who(apps, _schema_editor):
    """An undeclared reference would refuse its person's deletion, which no longer clears it."""

    apps.get_model("control_plane", "CapabilityRule").objects.update(changed_by=None)


class Migration(migrations.Migration):
    dependencies = [("control_plane", "0147_a_proposal_names_no_mounts_source")]

    operations = [
        migrations.RunPython(forget_who, migrations.RunPython.noop),
        migrations.AlterField("capabilityrule", "changed_at", models.DateTimeField(null=True)),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField("capabilityrule", "changed_at"),
                migrations.RemoveField("capabilityrule", "changed_by"),
            ]
        ),
    ]
