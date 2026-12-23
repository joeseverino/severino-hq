"""Hold when each public registry reading is next due, from when it was last read.

What a digest carries never changes, so one that answered is not due again.
"""

from datetime import timedelta

import django.db.models.functions.comparison
import django.db.models.functions.text
import django.db.models.lookups
from django.db import migrations, models
from django.utils import timezone
from django.utils.dateparse import parse_datetime

import hq_sdk.rules

DIGEST = "registry.digest"
DAY = timedelta(days=1)
# The field each kind's records name their subject by, and how often it is read.
KINDS = {
    "registry.address": ("address", 7 * DAY),
    "registry.domain": ("domain", 7 * DAY),
    "registry.image": ("image", DAY),
    "registry.upstream": ("repository", DAY),
    "registry.vulnerabilities": ("digest", DAY),
    DIGEST: ("digest", DAY),
}
RETRY = timedelta(hours=1)


def forwards(apps, schema_editor):
    Due = apps.get_model("control_plane", "ReadingDue")
    Inventory = apps.get_model("control_plane", "ProviderInventory")

    rows = []
    for reading in Inventory.objects.filter(kind__in=KINDS):
        key, every = KINDS[reading.kind]
        for record in reading.records:
            refused_at = parse_datetime(record.get("refused_at") or "")
            read_at = parse_datetime(record.get("read_at") or "")
            again = refused_at or record.get("unread") or record.get("unresolved")
            due_at = (refused_at or read_at or timezone.now()) + (RETRY if again else every)
            if reading.kind == DIGEST and not again:
                due_at = None
            rows.append(Due(kind=reading.kind, subject=record[key], due_at=due_at, tried_at=refused_at or read_at))
    Due.objects.bulk_create(rows, ignore_conflicts=True)


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0122_a_tailnet_device_is_told_apart_by_its_id"),
    ]

    operations = [
        migrations.CreateModel(
            name="ReadingDue",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("kind", models.CharField(max_length=64)),
                ("subject", models.CharField(blank=True, max_length=512)),
                ("due_at", models.DateTimeField(blank=True, null=True)),
                ("tried_at", models.DateTimeField(blank=True, null=True)),
                ("asked_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={"verbose_name_plural": "readings due"},
        ),
        migrations.AddIndex("ReadingDue", models.Index(fields=["kind", "due_at"], name="reading_due_by_kind")),
        migrations.AddConstraint(
            "ReadingDue", models.UniqueConstraint(fields=("kind", "subject"), name="one_reading_due_per_subject")
        ),
        migrations.AddConstraint(
            "ReadingDue",
            hq_sdk.rules.Rule(
                condition=models.Q(
                    django.db.models.lookups.GreaterThan(
                        django.db.models.functions.text.Length(
                            django.db.models.functions.comparison.Cast(
                                django.db.models.functions.text.Trim("kind"), models.BinaryField()
                            )
                        ),
                        0,
                    )
                ),
                field="kind",
                name="reading_due_names_its_kind",
                pattern="[^ ]",
                violation_error_message="Name the kind of reading.",
            ),
        ),
        migrations.AddConstraint(
            "ReadingDue",
            hq_sdk.rules.Rule(
                condition=models.Q(("asked_at", None), ("due_at__isnull", False), _connector="OR"),
                field="due_at",
                name="an_asked_reading_is_due",
                violation_error_message="A reading that was asked for is due.",
            ),
        ),
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
