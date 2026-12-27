from django.db import migrations, models
from django.utils import timezone

import hq_sdk.rules
from hq.platform.application.inventory import declared_identity


def tell_apart(apps, _schema_editor):
    """Say what makes each declaration its record, and stop tracking all but
    the oldest of those that say the same. The record stays as it is at its
    provider: what waited to be done through a younger one is cancelled, and
    what was done through it is kept with its record unset."""

    resources = apps.get_model("control_plane", "ManagedResource").objects
    seen, younger = set(), []
    for resource in resources.order_by("created_at", "pk"):
        if (identity := declared_identity(resource)) is None:
            continue
        if (resource.kind, *identity) in seen:
            younger.append(resource.pk)
            continue
        seen.add((resource.kind, *identity))
        resources.filter(pk=resource.pk).update(identity=identity)
    apps.get_model("control_plane", "OperationRequest").objects.filter(resource__in=younger, state="queued").update(
        state="cancelled", completed_at=timezone.now()
    )
    resources.filter(pk__in=younger).delete()


class Migration(migrations.Migration):
    dependencies = [("control_plane", "0137_a_container_says_only_what_nothing_reads")]

    operations = [
        migrations.AddField("managedresource", "identity", models.JSONField(editable=False, null=True)),
        migrations.RunPython(tell_apart, migrations.RunPython.noop),
        migrations.AddConstraint(
            "managedresource",
            hq_sdk.rules.UniqueRule(
                fields=("kind", "identity"),
                name="resource_one_per_provider_record",
                violation_error_message="HQ already manages that record.",
            ),
        ),
    ]
