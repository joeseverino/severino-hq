"""An operation keys the held change whose approval queued it.

An approval decided before then named its work in its answer, as
``operation`` or ``applying``; each one named there is keyed now.
"""

from django.db import migrations, models


def _keyed(apps, _schema_editor):
    approvals = apps.get_model("control_plane", "ApprovalRequest").objects
    operations = apps.get_model("control_plane", "OperationRequest").objects
    for held in approvals.filter(state="approved").exclude(result={}):
        named = [held.result.get(field) for field in ("operation", "applying")]
        keys = [str(each["id"]) for each in named if isinstance(each, dict) and each.get("id")]
        operations.filter(pk__in=keys).update(approval=held)


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0095_a_run_keeps_each_machine_s_preview"),
    ]

    operations = [
        migrations.AddField(
            model_name="operationrequest",
            name="approval",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=models.deletion.SET_NULL,
                related_name="operations",
                to="control_plane.approvalrequest",
            ),
        ),
        migrations.RunPython(_keyed, migrations.RunPython.noop),
    ]
