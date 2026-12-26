from django.db import migrations
from django.utils import timezone

# A site is its line in git: a record of this kind stands only while a publish runs.
ROUTE = "caddy.route"
TARGET = "tls.delivery_target"


def forget(apps, _schema_editor):
    """Delete each stored route, its past operations kept with their record
    unset, those that wait ended, and any call held for one settled, since
    none could be made. A delivery target loses the directory only the
    route file read. What HQ reads live stays."""

    now = timezone.now()
    routes = apps.get_model("control_plane", "ManagedResource").objects.filter(kind=ROUTE)
    apps.get_model("control_plane", "OperationRequest").objects.filter(resource__in=routes, state="queued").update(
        state="cancelled", completed_at=now
    )
    routes.delete()
    apps.get_model("control_plane", "ApprovalRequest").objects.filter(resource_kind=ROUTE, state="pending").update(
        state="stale", decided_at=now
    )
    for target in apps.get_model("control_plane", "ManagedResource").objects.filter(kind=TARGET):
        if target.spec.pop("certificate_directory", None) is not None:
            target.save(update_fields=["spec"])


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0134_a_site_is_published"),
    ]

    operations = [
        migrations.RunPython(forget, migrations.RunPython.noop),
    ]
