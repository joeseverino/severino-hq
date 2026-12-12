"""Each secret an apply read on a Pocket ID client is its first characters and
when it was made, where it was its first characters alone.

A stored one keeps its first characters and no day; the next apply reads the
day.
"""

from django.db import migrations

from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND


def _client(client):
    if not isinstance(client, dict):
        return client
    secrets = [{"prefix": secret} if isinstance(secret, str) else secret for secret in client.get("secrets") or ()]
    return {**client, "secrets": secrets} if "secrets" in client else client


def _rewrite(apps, _schema_editor):
    ManagedResource = apps.get_model("control_plane", "ManagedResource")
    for resource in ManagedResource.objects.filter(kind=API_KIND):
        if not isinstance(resource.status, dict):
            continue
        status = dict(resource.status)
        for name in ("sign_in_client", "manager_client"):
            if name in status:
                status[name] = _client(status[name])
        if isinstance(status.get("agents"), list):
            status["agents"] = [_client(agent) for agent in status["agents"]]
        if status != resource.status:
            ManagedResource.objects.filter(pk=resource.pk).update(status=status)


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0100_pocket_id_s_addresses_end_without_a_slash"),
    ]

    operations = [migrations.RunPython(_rewrite)]
