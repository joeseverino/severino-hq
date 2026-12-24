"""Keep, beside the machines a run acts on, those only its delegated tasks do.

A run still waiting or working gets its own, so the next one claimed waits for it.
"""

from django.db import migrations, models


def forwards(apps, schema_editor):
    Request = apps.get_model("control_plane", "OperationRequest")
    Host = apps.get_model("control_plane", "OperationHost")
    unended = Request.objects.filter(action="run", state__in=("queued", "claimed"), resource__isnull=False)
    rows = [
        Host(operation=run, host=host, delegated=True)
        for run in unended.select_related("resource")
        for host in run.resource.spec.get("delegates_to") or ()
    ]
    # One it also acts on has its row.
    Host.objects.bulk_create(rows, ignore_conflicts=True)


class Migration(migrations.Migration):
    dependencies = [("control_plane", "0125_runs_of_one_playbook_wait_side_by_side")]

    operations = [
        migrations.AddField("operationhost", "delegated", models.BooleanField(default=False)),
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
