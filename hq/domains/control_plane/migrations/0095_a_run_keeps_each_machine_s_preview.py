"""A run keeps what its playbook wrote of each machine's changes on that
machine's row, whole, never in its result.

A preview stated before then sits in the result's ``stated`` as lines, which
nothing reads any more: its lines move to their machine's row.
"""

from django.db import migrations, models


def _moved(apps, _schema_editor):
    operations = apps.get_model("control_plane", "OperationRequest").objects
    hosts = apps.get_model("control_plane", "OperationHost").objects
    for operation in operations.filter(action="run", result__stated__has_key="preview"):
        stated = dict(operation.result["stated"])
        for host, lines in (stated.pop("preview") or {}).items():
            hosts.filter(operation=operation, host=host).update(preview="".join(f"{line}\n" for line in lines))
        result = {**operation.result, "stated": stated}
        if not stated:
            del result["stated"]
        operations.filter(pk=operation.pk).update(result=result)


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0094_every_refused_part_says_its_detail"),
    ]

    operations = [
        migrations.AddField(
            model_name="operationhost",
            name="preview",
            field=models.TextField(blank=True),
        ),
        migrations.RunPython(_moved, migrations.RunPython.noop),
    ]
