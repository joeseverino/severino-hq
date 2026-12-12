"""HQ's API in Pocket ID names its issuer and resource without a trailing slash.

The spec refuses one now, since Pocket ID stores neither with it, so each
stored spec of the kind loses it.
"""

from django.db import migrations

from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND

ADDRESSES = ("issuer", "resource")


def _rewrite(apps, _schema_editor):
    ManagedResource = apps.get_model("control_plane", "ManagedResource")
    for resource in ManagedResource.objects.filter(kind=API_KIND):
        spec = dict(resource.spec or {})
        spec.update({name: spec[name].rstrip("/") for name in ADDRESSES if isinstance(spec.get(name), str)})
        if spec != resource.spec:
            resource.spec = spec
            resource.save(update_fields=["spec"])


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0099_a_reported_status_lists_nothing_as_empty"),
    ]

    operations = [migrations.RunPython(_rewrite)]
