"""Hold when each reading a controller's pass takes is next due, from when it was last read.

A row has a second, sooner moment, which counts only while HQ is used. Every
row is seeded from its last read, so the first boot reads nothing extra. A
kind this release no longer reads loses its row as HQ starts.
"""

from datetime import timedelta

from django.db import migrations, models
from django.utils.dateparse import parse_datetime

QUICK = timedelta(minutes=5)
HOUR = timedelta(hours=1)
SLOW = timedelta(hours=12)
DAY = timedelta(days=1)
# How soon each reading slower than the sweep is due while HQ is used.
OWN = {"calendar.feed": HOUR, "github.profile": 6 * HOUR, "github.dependency_run": DAY}
STEP = "sweep-step."
CONNECTIONS = "connections"


def forwards(apps, schema_editor):
    Due = apps.get_model("control_plane", "ReadingDue")
    Inventory = apps.get_model("control_plane", "ProviderInventory")
    Connection = apps.get_model("control_plane", "ProviderConnection")
    Reading = apps.get_model("core", "UpstreamReading")

    def row(kind, subject, read_at, soon):
        due_at = read_at + max(SLOW, soon)
        return Due(kind=kind, subject=subject, due_at=due_at, soon_at=read_at + soon, tried_at=read_at)

    rows = [
        row(kind, "", read_at, OWN.get(kind, QUICK))
        for kind, read_at in Inventory.objects.exclude(kind__startswith="registry.").values_list("kind", "read_at")
    ]
    for records in Inventory.objects.filter(kind="github.repository").values_list("records", flat=True):
        rows.extend(
            row("github.repository", record["repository"], read_at, HOUR)
            for record in records
            if record.get("repository") and (read_at := parse_datetime(record.get("read_at") or ""))
        )
    rows.extend(
        row(key.removeprefix(STEP), "", read_at, QUICK)
        for key, read_at in Reading.objects.filter(key__startswith=STEP).values_list("key", "observed_at")
    )
    logged_in = Connection.objects.filter(provider="ssh", probed=True, unreported_at=None)
    rows.extend(
        row(CONNECTIONS, ref, read_at, HOUR if reachable else QUICK)
        for ref, reachable, read_at in logged_in.values_list("connection_ref", "reachable", "observed_at")
    )
    Due.objects.bulk_create(rows, ignore_conflicts=True)


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0123_a_reading_says_when_it_is_next_due"),
        ("core", "0009_upstream_reading"),
    ]

    operations = [
        migrations.AddField("ReadingDue", "soon_at", models.DateTimeField(blank=True, null=True)),
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
