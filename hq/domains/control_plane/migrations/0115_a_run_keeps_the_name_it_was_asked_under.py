"""A run holds the name it was asked under; each one already asked is named once, by what it reads as now."""

from django.db import migrations, models

_BATCH = 500


def _named(apps, _schema_editor):
    Operation = apps.get_model("control_plane", "OperationRequest")
    asked = Operation.objects.select_related("resource").order_by("pk")
    if not asked.exists():
        return
    from hq.platform.application.work_runs import operation_name

    batch = []
    for operation in asked.iterator(chunk_size=_BATCH):
        operation.title = operation_name(operation)
        batch.append(operation)
        if len(batch) == _BATCH:
            Operation.objects.bulk_update(batch, ["title"])
            batch = []
    Operation.objects.bulk_update(batch, ["title"])


class Migration(migrations.Migration):
    dependencies = [("control_plane", "0114_a_workflow_instance_is_a_row")]

    operations = [
        migrations.AddField(
            model_name="operationrequest",
            name="title",
            field=models.TextField(blank=True, db_collation="NOCASE", default="", editable=False),
            preserve_default=False,
        ),
        migrations.RunPython(_named, migrations.RunPython.noop),
    ]
