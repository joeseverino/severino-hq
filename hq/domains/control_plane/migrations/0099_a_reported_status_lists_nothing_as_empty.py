"""A status an apply reported holds an empty list or map where it held null.

The controller wrote an empty list or map as null. Its kind's
``status_type`` refuses null there, so each such member becomes the empty
value it stood for, and the status reads through that type as it is.
"""

from copy import deepcopy

from django.db import migrations
from pydantic import ValidationError

from hq.domains.control_plane.providers import PROVIDERS

# What each sequence or mapping a status type refuses null for stands for.
EMPTY = {"list_type": list, "tuple_type": list, "set_type": list, "frozen_set_type": list, "dict_type": dict}


def _emptied(status_type, stored):
    status = deepcopy(stored)
    try:
        status_type.model_validate(status)
    except ValidationError as error:
        for item in error.errors(include_url=False):
            if item["input"] is None and item["type"] in EMPTY:
                *path, last = item["loc"]
                held = status
                for part in path:
                    held = held[part]
                held[last] = EMPTY[item["type"]]()
    return status


def _rewrite(apps, _schema_editor):
    ManagedResource = apps.get_model("control_plane", "ManagedResource")
    typed = {kind: provider.status_type for kind, provider in PROVIDERS.items() if provider.status_type is not None}
    for resource in ManagedResource.objects.filter(kind__in=typed).iterator():
        if not isinstance(resource.status, dict):
            continue
        status = _emptied(typed[resource.kind], resource.status)
        if status != resource.status:
            ManagedResource.objects.filter(pk=resource.pk).update(status=status)


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0098_pocket_id_s_api_is_written_by_its_manager_client"),
    ]

    operations = [migrations.RunPython(_rewrite)]
