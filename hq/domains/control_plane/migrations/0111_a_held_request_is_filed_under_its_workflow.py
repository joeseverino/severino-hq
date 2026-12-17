"""A workflow's filing names an operation or a held request, so a request held
for a person belongs to its instance from the moment it is asked.

The rows already filed each name an operation and no request, so the rule of
one target holds for every one of them. Each request already held is filed as
the change it was asked as, under its own id, with the work its approval
queued where that work is filed nowhere, as a request held from now on in no
workflow is (``approvals.hold_for_approval``).
"""

import django.db.models.deletion
from django.db import migrations, models

import hq_sdk.rules


def _file_held_as_changes(apps, _schema_editor):
    Filing = apps.get_model("control_plane", "Filing")
    held = apps.get_model("control_plane", "ApprovalRequest").objects.values_list("pk", flat=True)
    work = apps.get_model("control_plane", "OperationRequest").objects.filter(
        approval__isnull=False, filings__isnull=True
    )
    Filing.objects.bulk_create(
        [
            *(Filing(approval_id=pk, sequence="change", key=str(pk)) for pk in held),
            *(
                Filing(operation_id=pk, sequence="change", key=str(approval))
                for pk, approval in work.values_list("pk", "approval_id")
            ),
        ]
    )


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0110_the_webhook_reading_is_read_again"),
    ]

    operations = [
        migrations.RenameModel("OperationFlow", "Filing"),
        migrations.AlterField(
            model_name="filing",
            name="operation",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="filings",
                to="control_plane.operationrequest",
            ),
        ),
        migrations.AddField(
            model_name="filing",
            name="approval",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="filings",
                to="control_plane.approvalrequest",
            ),
        ),
        migrations.AddConstraint(
            model_name="filing",
            constraint=hq_sdk.rules.Rule(
                condition=models.Q(("approval__isnull", True), ("operation__isnull", False))
                | models.Q(("approval__isnull", False), ("operation__isnull", True)),
                field="operation",
                name="filing_has_one_target",
                violation_error_message="A filing files one operation or one held request.",
            ),
        ),
        migrations.AddConstraint(
            model_name="filing",
            constraint=models.UniqueConstraint(
                condition=models.Q(("approval__isnull", False)),
                fields=("sequence", "key", "approval"),
                name="one_row_per_approval_and_flow_key",
            ),
        ),
        migrations.RunPython(_file_held_as_changes, migrations.RunPython.noop),
    ]
