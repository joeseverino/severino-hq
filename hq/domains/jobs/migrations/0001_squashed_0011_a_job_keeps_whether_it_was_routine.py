import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

import hq.platform.core.attribution
import hq_sdk.rules


class Migration(migrations.Migration):
    replaces = [
        ("jobs", "0001_initial"),
        ("jobs", "0002_rules"),
        ("jobs", "0003_interrupted_state_label"),
        ("jobs", "0004_state_words"),
        ("jobs", "0005_ids_are_time_ordered"),
        ("jobs", "0006_failures_hold_no_fault_text"),
        ("jobs", "0007_acronym_names"),
        ("jobs", "0008_jobs_carry_their_chain"),
        ("jobs", "0009_cancelled_is_its_own_state"),
        ("jobs", "0010_jobs_are_read_newest_first_by_index"),
        ("jobs", "0011_a_job_keeps_whether_it_was_routine"),
    ]

    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Job",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid7, editable=False, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("kind", models.CharField(max_length=64)),
                ("label", models.CharField(max_length=200)),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("queued", "Waiting"),
                            ("running", "Running"),
                            ("succeeded", "Done"),
                            ("failed", "Failed"),
                            ("lost", "Stopped early"),
                            ("cancelled", "Cancelled"),
                        ],
                        db_index=True,
                        default="queued",
                        max_length=16,
                    ),
                ),
                ("percent", models.PositiveSmallIntegerField(blank=True, null=True)),
                ("note", models.CharField(blank=True, max_length=200)),
                ("actor", models.CharField(blank=True, max_length=160)),
                ("request", models.JSONField(blank=True, default=dict)),
                ("result", models.JSONField(blank=True, default=dict)),
                ("error", models.TextField(blank=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                ("heartbeat_at", models.DateTimeField(blank=True, null=True)),
                (
                    "requested_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="jobs",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "traceparent",
                    models.CharField(
                        blank=True, default=hq.platform.core.attribution.queued_in, editable=False, max_length=55
                    ),
                ),
                ("routine", models.BooleanField(default=False, editable=False)),
            ],
            options={
                "ordering": ("-created_at",),
                "indexes": [
                    models.Index(fields=["kind", "created_at"], name="jobs_job_kind_fbc839_idx"),
                    models.Index(fields=["created_at", "id"], name="jobs_job_created_45443d_idx"),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("state__in", ("queued", "running"))),
                        fields=("kind",),
                        name="one_live_job_per_kind",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(("percent__isnull", True), ("percent__lte", 100), _connector="OR"),
                        field="percent",
                        name="job_percent_at_most_100",
                        violation_error_message="Progress is 0 to 100.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            ("state__in", ["queued", "running", "succeeded", "failed", "lost", "cancelled"])
                        ),
                        field="state",
                        name="job_state_is_declared",
                        violation_error_message="Must be one of: queued, running, succeeded, failed, lost, cancelled.",
                    ),
                ],
            },
        ),
    ]
