"""A delivery names no workflow: production is held to the commit main pins.

Each stored spec of the kind, and the status its last sweep left, loses its
``workflow`` and says what HQ now holds production to, so both load through the
kind's type.
"""

from typing import Any

from django.db import migrations

KIND = "github.delivery"
BEFORE = "Every extension's latest admission, confirmed on GitHub"
CURRENT = "Every extension at the commit main pins, confirmed on GitHub"


def _pinned(held: dict[str, Any]) -> dict[str, Any]:
    """``held`` as the kind now has it: no workflow, and each commit admitted is the one pinned."""

    said = {key: value for key, value in held.items() if key != "workflow"}
    if said.get("production") == BEFORE:
        said["production"] = CURRENT
    if "extensions" in said:
        said["extensions"] = [
            {"pinned" if key == "admitted" else key: value for key, value in each.items()}
            for each in said["extensions"] or ()
        ]
    return said


def _follow_the_pin(apps, _schema_editor):
    ManagedResource = apps.get_model("control_plane", "ManagedResource")
    for resource in ManagedResource.objects.filter(kind=KIND):
        ManagedResource.objects.filter(pk=resource.pk).update(
            spec={**_pinned(resource.spec or {}), "production": CURRENT}, status=_pinned(resource.status or {})
        )


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0129_a_run_is_found_by_the_workflow_it_is_a_step_of"),
    ]

    operations = [migrations.RunPython(_follow_the_pin, migrations.RunPython.noop)]
