"""Make a swept kind's status what its last sweep read (``providers.observation``).

Its sweep stored the spec its record reproduces, its reconcile its own
report and a reported difference the record whole, so a row holds any of
three shapes. Each now holds the observation of the record its kind's last
sweep holds for it, or nothing until the next sweep reads one.
"""

from django.db import migrations

from hq.domains.control_plane.observations import admitted
from hq.domains.control_plane.providers import observation, observed_by_sweep, record_spec
from hq.platform.application.inventory import record_identity


def _observed(apps, schema_editor):
    ManagedResource = apps.get_model("control_plane", "ManagedResource")
    ProviderInventory = apps.get_model("control_plane", "ProviderInventory")
    swept = {
        snapshot.kind: admitted(snapshot.kind, snapshot.records)[0]
        for snapshot in ProviderInventory.objects.all()
        if observed_by_sweep(snapshot.kind)
    }
    for resource in ManagedResource.objects.all().iterator():
        if not observed_by_sweep(resource.kind):
            continue
        identity = record_identity(resource.kind, resource.spec)
        found = next(
            (
                observation(resource.kind, spec, record.stored())
                for record in swept.get(resource.kind, ())
                if identity
                and (spec := record_spec(resource.kind, record)) is not None
                and record_identity(resource.kind, spec) == identity
            ),
            {},
        )
        if found != resource.status:
            ManagedResource.objects.filter(pk=resource.pk).update(status=found)


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0082_inventory_keeps_the_cause_apart"),
    ]

    operations = [migrations.RunPython(_observed, migrations.RunPython.noop)]
