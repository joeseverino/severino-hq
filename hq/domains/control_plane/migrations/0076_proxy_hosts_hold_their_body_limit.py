"""Move a proxy host's body limit out of its advanced config into its own field.

The spec refuses ``client_max_body_size`` in the advanced config, since the
controller now writes the field as that directive. The comment lines just
above a moved directive say what it was for, so they go with it.
"""

import math
import re

from django.db import migrations

KIND = "npm.proxy_host"
DIRECTIVE = re.compile(
    r"(?:^[ \t]*#.*\n)*^[ \t]*client_max_body_size[ \t]+(\d+)([kmg]?)[ \t]*;[ \t]*(?:\n|\Z)",
    re.IGNORECASE | re.MULTILINE,
)
# Bytes in each of nginx's units.
UNITS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def _move(apps, schema_editor):
    ManagedResource = apps.get_model("control_plane", "ManagedResource")
    for resource in ManagedResource.objects.filter(kind=KIND):
        spec = dict(resource.spec or {})
        config = str(spec.get("advanced_config") or "")
        found = DIRECTIVE.search(config)
        if found is None:
            continue
        # In MiB, rounded up.
        spec["client_max_body_size"] = math.ceil(int(found[1]) * UNITS[found[2].lower()] / 1024**2)
        spec["advanced_config"] = (config[: found.start()] + config[found.end() :]).strip("\n")
        resource.spec = spec
        resource.save(update_fields=["spec"])


def _restore(apps, schema_editor):
    ManagedResource = apps.get_model("control_plane", "ManagedResource")
    for resource in ManagedResource.objects.filter(kind=KIND):
        spec = dict(resource.spec or {})
        limit = spec.pop("client_max_body_size", None)
        if limit is not None:
            advanced = str(spec.get("advanced_config") or "")
            spec["advanced_config"] = "\n".join(filter(None, (f"client_max_body_size {limit}m;", advanced)))
        resource.spec = spec
        resource.save(update_fields=["spec"])


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0075_digests_name_their_main_modules"),
    ]

    operations = [migrations.RunPython(_move, _restore)]
