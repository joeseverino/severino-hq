"""Each operation of a workflow is filed under it by HQ, apart from its asker's correlation id.

The operations already queued are filed from what HQ itself wrote: an app
update's steps carry their workflow in ``then``, which no asker can send, and
named the updates they are of in their correlation; a finding's run was asked
from its finding's page, which wrote the finding's key there.
"""

import django.db.models.deletion
from django.db import migrations, models


def _filed(apps, _schema_editor):
    operations = apps.get_model("control_plane", "OperationRequest").objects
    flows = apps.get_model("control_plane", "OperationFlow")
    rows = []
    for pk, asked in operations.filter(input__then__sequence="app_update").values_list("pk", "input"):
        keys = str(asked.get("correlation") or "").split("+")
        rows += [flows(operation_id=pk, sequence="app_update", key=key) for key in dict.fromkeys(keys) if key]
    started = operations.filter(action="run", requested_interface="web", input__correlation__startswith="finding:")
    for pk, key in started.values_list("pk", "input__correlation"):
        rows.append(flows(operation_id=pk, sequence="finding_run", key=key))
    flows.objects.bulk_create(rows)


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0088_rehearsal_read_again"),
    ]

    operations = [
        migrations.CreateModel(
            name="OperationFlow",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("sequence", models.CharField(max_length=64)),
                ("key", models.CharField(max_length=253)),
                (
                    "operation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="flows",
                        to="control_plane.operationrequest",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("sequence", "key", "operation"), name="one_row_per_operation_and_flow_key"
                    )
                ],
            },
        ),
        migrations.RunPython(_filed, migrations.RunPython.noop),
    ]
