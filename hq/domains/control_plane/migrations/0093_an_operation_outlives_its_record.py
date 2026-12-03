import django.db.models.deletion
from django.db import migrations, models

# A pull request's record exists only as its merge's target (``ends_with``).
PULL_REQUEST = "github.pull_request"


def forget_merged(apps, _schema_editor):
    """Delete each pull request's record whose merge was made, leaving the
    merge with its record unset, as the controller now does when one ends."""

    Resource = apps.get_model("control_plane", "ManagedResource")
    Resource.objects.filter(kind=PULL_REQUEST, operations__action="merge", operations__state="succeeded").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0092_cancelled_is_its_own_state"),
    ]

    operations = [
        migrations.AlterField(
            model_name="operationrequest",
            name="resource",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="operations",
                to="control_plane.managedresource",
            ),
        ),
        migrations.RunPython(forget_merged, migrations.RunPython.noop),
    ]
