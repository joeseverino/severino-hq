"""Let runs of one playbook wait side by side, with one of them claimed at a time."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("control_plane", "0124_a_swept_reading_says_when_it_is_next_due")]

    operations = [
        migrations.RemoveConstraint("operationrequest", "one_active_operation_per_resource_action"),
        migrations.AddConstraint(
            "operationrequest",
            models.UniqueConstraint(
                fields=("resource", "action"),
                condition=models.Q(state="claimed") | (models.Q(state="queued") & ~models.Q(action="run")),
                name="one_active_operation_per_resource_action",
            ),
        ),
    ]
