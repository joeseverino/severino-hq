"""A read somebody asked for stands on the row that says when it is next read.

Each pending ask moved that row as it was made, so none is lost with its
request, and what a pass used to note of itself for the rules goes.
"""

from django.db import migrations, models


def forget_notes(apps, schema_editor):
    readings = apps.get_model("core", "UpstreamReading").objects
    for prefix in ("sweep-step.", "sweep-whole.", "sweep-unchanged."):
        readings.filter(key__startswith=prefix).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0131_a_claims_lease_is_a_row_of_its_own"),
        ("core", "0009_upstream_reading"),
    ]

    operations = [
        migrations.AddField(
            "ReadingDue",
            "traceparent",
            models.CharField(blank=True, editable=False, max_length=55),
        ),
        migrations.AddField("ReadingDue", "failing_since", models.DateTimeField(blank=True, null=True)),
        migrations.AddField("ReadingDue", "awaited", models.BooleanField(default=False)),
        migrations.DeleteModel("ReadRequest"),
        # A panel asked for as HQ stops is asked for again as the dashboard opens.
        migrations.DeleteModel("DashboardRefreshRequest"),
        migrations.RunPython(forget_notes, migrations.RunPython.noop),
    ]
