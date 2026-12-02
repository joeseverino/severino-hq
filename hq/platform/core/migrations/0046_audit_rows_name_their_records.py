"""A row already written names its object as a row written now does: a
declaration's rows by the name its declaration stands for, a connection's by
the name its pages give it, where each held a key its readers named again on
every read. The append-only guard is lifted for the rename alone, as for any
historical migration run against live rows.
"""

from django.db import migrations

# The object_type the rows to rename were written under.
RESOURCE_LABEL = "Managed resource"
CONNECTION_LABEL = "Connection"


def named(apps, schema_editor):
    from hq.domains.control_plane.connection_kinds import CONNECTION_LABELS
    from hq.platform.application.entity_links import record_name
    from hq.platform.core import append_only

    log = apps.get_model("core", "AuditLog")
    resources = apps.get_model("control_plane", "ManagedResource")
    connections = apps.get_model("control_plane", "ProviderConnection")
    with append_only.lifted(schema_editor.connection):
        for key, kind, spec in resources.objects.values_list("key", "kind", "spec"):
            name = record_name(kind, spec or {}, key)[:200]
            if name != key:
                log.objects.filter(object_type=RESOURCE_LABEL, object_repr=key).update(object_repr=name)
        # connection_names() words these, but reads the live model, whose
        # columns a later migration may add before this one runs on a new database.
        shared: dict[str, set[str]] = {}
        for provider, ref in connections.objects.values_list("provider", "connection_ref"):
            if provider in CONNECTION_LABELS:
                shared.setdefault(provider, set()).add(ref)
        for provider, refs in shared.items():
            for ref in refs:
                name = CONNECTION_LABELS[provider] if len(refs) == 1 else f"{CONNECTION_LABELS[provider]} ({ref})"
                log.objects.filter(object_type=CONNECTION_LABEL, connection=ref).update(object_repr=name[:200])


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0045_release_measurements"),
        ("control_plane", "0091_a_try_of_the_logins_is_its_own_action"),
    ]

    operations = [migrations.RunPython(named, migrations.RunPython.noop)]
