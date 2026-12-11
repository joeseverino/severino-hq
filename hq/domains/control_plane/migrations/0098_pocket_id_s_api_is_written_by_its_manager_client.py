"""HQ's API in Pocket ID is written by HQ's manager client, never a connection.

Each stored spec of the kind loses its ``connection_ref`` and names the
manager client, as the spec HQ declares now does, so the first sweep finds
nothing to rewrite.
"""

from django.db import migrations

from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND, MANAGER_ID


def _rewrite(apps, _schema_editor):
    ManagedResource = apps.get_model("control_plane", "ManagedResource")
    for resource in ManagedResource.objects.filter(kind=API_KIND):
        spec = dict(resource.spec or {})
        spec.pop("connection_ref", None)
        spec.setdefault("manager", MANAGER_ID)
        if spec != resource.spec:
            resource.spec = spec
            resource.save(update_fields=["spec"])


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0097_a_fact_is_stored_apart_from_its_event"),
    ]

    operations = [migrations.RunPython(_rewrite)]
