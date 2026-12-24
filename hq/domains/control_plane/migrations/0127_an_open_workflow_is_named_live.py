"""Drop the name an open instance kept from its first work, which its way now
says as it stands, and name an ended one by its newest run where it kept an
earlier run's."""

from django.db import migrations


def forwards(apps, _schema_editor):
    Instance = apps.get_model("control_plane", "WorkflowInstance")
    unfound = Instance.objects.filter(finding="")
    unfound.filter(ended_at=None).update(title="")
    for row in unfound.exclude(ended_at=None).prefetch_related("operations").iterator(chunk_size=500):
        titles = [run.title for run in sorted(row.operations.all(), key=lambda run: run.created_at)]
        if row.title in titles and row.title != titles[-1]:
            Instance.objects.filter(pk=row.pk).update(title=titles[-1])


class Migration(migrations.Migration):
    dependencies = [("control_plane", "0126_a_run_holds_the_machines_it_delegates_to")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
