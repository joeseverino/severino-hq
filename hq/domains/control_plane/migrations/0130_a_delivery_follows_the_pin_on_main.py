"""A delivery names no workflow: production is held to the commit main pins.

Each stored spec of the kind loses its ``workflow`` and says what HQ now holds
production to, so it loads through its type.
"""

from django.db import migrations

KIND = "github.delivery"
CURRENT = "Every extension at the commit main pins, confirmed on GitHub"


def _follow_the_pin(apps, _schema_editor):
    ManagedResource = apps.get_model("control_plane", "ManagedResource")
    for resource in ManagedResource.objects.filter(kind=KIND):
        spec = {key: value for key, value in (resource.spec or {}).items() if key != "workflow"}
        ManagedResource.objects.filter(pk=resource.pk).update(spec={**spec, "production": CURRENT})


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0129_a_run_is_found_by_the_workflow_it_is_a_step_of"),
    ]

    operations = [migrations.RunPython(_follow_the_pin, migrations.RunPython.noop)]
