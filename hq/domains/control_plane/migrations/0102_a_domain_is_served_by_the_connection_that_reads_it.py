"""A domain's spec names no connection: the one its read comes through serves it.

Each stored spec of the kind loses its ``connection_ref``, as the spec HQ
declares now does, so it loads through its type.
"""

from django.db import migrations

from hq.domains.control_plane.provider_adapters.cloudflare import ZONE_KIND


def _rewrite(apps, _schema_editor):
    ManagedResource = apps.get_model("control_plane", "ManagedResource")
    for resource in ManagedResource.objects.filter(kind=ZONE_KIND):
        spec = dict(resource.spec or {})
        if "connection_ref" in spec:
            del spec["connection_ref"]
            resource.spec = spec
            resource.save(update_fields=["spec"])


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0101_a_pocket_id_secret_says_when_it_was_made"),
    ]

    operations = [migrations.RunPython(_rewrite)]
