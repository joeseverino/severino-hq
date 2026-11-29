from django.db import migrations
from django.utils import timezone

# HQ ticks no Renovate Dependency Dashboard box, so it declares no kind for
# one, and a declaration of it cannot be read.
RETIRED = "github.dashboard_box"


def forget(apps, _schema_editor):
    """Delete every declaration of the retired kind with the operations asked
    of it, which hold it, and settle any call held for one.

    A held call could never be replayed, so it is stale. A settled approval is
    history and keeps the key it was decided under.
    """

    Resource = apps.get_model("control_plane", "ManagedResource")
    retired = Resource.objects.filter(kind=RETIRED)
    apps.get_model("control_plane", "OperationRequest").objects.filter(resource__in=retired).delete()
    retired.delete()
    apps.get_model("control_plane", "ApprovalRequest").objects.filter(resource_kind=RETIRED, state="pending").update(
        state="stale", decided_at=timezone.now()
    )


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0085_adopted_procedures_drop_settled_by"),
    ]

    operations = [
        migrations.RunPython(forget, migrations.RunPython.noop),
    ]
