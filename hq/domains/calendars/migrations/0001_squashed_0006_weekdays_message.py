import uuid

import django.db.models.deletion
import django.db.models.functions.comparison
import django.db.models.functions.text
import django.db.models.lookups
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

import hq_sdk.rules


class Migration(migrations.Migration):
    replaces = [
        ("calendars", "0001_initial"),
        ("calendars", "0002_rules"),
        ("calendars", "0003_about_reference"),
        ("calendars", "0004_title_in_bytes"),
        ("calendars", "0005_feed_events"),
        ("calendars", "0006_weekdays_message"),
    ]

    initial = True

    dependencies = [
        ("control_plane", "0001_squashed_0140_a_firewalls_path_is_saved"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Entry",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("uid", models.UUIDField(default=uuid.uuid4, editable=False, unique=True)),
                ("title", models.CharField(max_length=160)),
                ("starts_on", models.DateField()),
                ("ends_on", models.DateField(blank=True, null=True)),
                ("starts_at", models.TimeField(blank=True, null=True)),
                ("ends_at", models.TimeField(blank=True, null=True)),
                ("location", models.CharField(blank=True, max_length=200)),
                ("notes", models.TextField(blank=True)),
                (
                    "repeat",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("", "Does not repeat"),
                            ("daily", "Every day"),
                            ("weekly", "Every week"),
                            ("monthly", "Every month"),
                            ("yearly", "Every year"),
                        ],
                        default="",
                        max_length=10,
                    ),
                ),
                ("interval", models.PositiveSmallIntegerField(default=1)),
                ("weekdays", models.CharField(blank=True, max_length=20)),
                ("repeat_until", models.DateField(blank=True, null=True)),
                (
                    "about",
                    models.CharField(blank=True, db_index=True, default="", max_length=300, verbose_name="about"),
                ),
                ("about_name", models.CharField(blank=True, default="", editable=False, max_length=200)),
            ],
            options={
                "ordering": ("starts_on", "starts_at", "title"),
                "indexes": [
                    models.Index(fields=["starts_on"], name="calendars_e_starts__65d9e3_idx"),
                    models.Index(fields=["repeat"], name="calendars_e_repeat_df6b1d_idx"),
                ],
                "constraints": [
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            ("ends_on__isnull", True), ("ends_on__gte", models.F("starts_on")), _connector="OR"
                        ),
                        field="ends_on",
                        name="calendar_entry_ends_after_it_starts",
                        violation_error_message="It cannot end before it starts.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(("ends_at__isnull", True), ("starts_at__isnull", False), _connector="OR"),
                        field="ends_at",
                        name="calendar_entry_end_time_has_a_start",
                        violation_error_message="An end time needs a start time.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            ("ends_at__isnull", True),
                            ("starts_at__isnull", True),
                            models.Q(("ends_on__gt", models.F("starts_on")), ("ends_on__isnull", False)),
                            ("ends_at__gt", models.F("starts_at")),
                            _connector="OR",
                        ),
                        field="ends_at",
                        name="calendar_entry_end_time_follows_start",
                        violation_error_message="It cannot end before it starts.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(("interval__gte", 1), ("interval__lte", 366)),
                        field="interval",
                        name="calendar_entry_interval_in_range",
                        violation_error_message="Repeat every 1 to 366.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(("weekdays", ""), ("repeat", "weekly"), _connector="OR"),
                        field="weekdays",
                        name="calendar_entry_weekdays_only_weekly",
                        violation_error_message="Choose days only for a weekly entry.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            ("repeat_until__isnull", True), models.Q(("repeat", ""), _negated=True), _connector="OR"
                        ),
                        field="repeat_until",
                        name="calendar_entry_until_only_repeating",
                        violation_error_message="Only a repeating entry has an end.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            ("repeat_until__isnull", True),
                            ("repeat_until__gte", models.F("starts_on")),
                            _connector="OR",
                        ),
                        field="repeat_until",
                        name="calendar_entry_until_after_it_starts",
                        violation_error_message="It cannot stop repeating before it starts.",
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(
                            django.db.models.lookups.GreaterThan(
                                django.db.models.functions.text.Length(
                                    django.db.models.functions.comparison.Cast(
                                        django.db.models.functions.text.Trim("title"), models.BinaryField()
                                    )
                                ),
                                0,
                            )
                        ),
                        field="title",
                        name="calendar_entry_has_a_title",
                        pattern="[^ ]",
                        violation_error_message="Give the entry a title.",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="FeedEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("uid", models.CharField(max_length=255)),
                ("occurrence", models.CharField(blank=True, default="", max_length=20)),
                ("title", models.CharField(blank=True, default="", max_length=160)),
                ("starts_on", models.DateField()),
                ("ends_on", models.DateField(blank=True, null=True)),
                ("last_on", models.DateField()),
                ("starts_at", models.DateTimeField(blank=True, null=True)),
                ("ends_at", models.DateTimeField(blank=True, null=True)),
                ("location", models.CharField(blank=True, default="", max_length=200)),
                ("url", models.CharField(blank=True, default="", max_length=2048)),
                (
                    "about",
                    models.CharField(blank=True, db_index=True, default="", max_length=300, verbose_name="about"),
                ),
                ("about_name", models.CharField(blank=True, default="", editable=False, max_length=200)),
                (
                    "subscription",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="feed_events",
                        to="control_plane.managedresource",
                    ),
                ),
            ],
            options={
                "verbose_name": "event",
                "ordering": ("starts_on", "starts_at", "title"),
                "indexes": [models.Index(fields=["last_on", "starts_on"], name="calendars_f_last_on_6c8c3b_idx")],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("subscription", "uid", "occurrence"), name="one_feed_event_per_occurrence"
                    ),
                    hq_sdk.rules.Rule(
                        condition=models.Q(("last_on__gte", models.F("starts_on"))),
                        field="last_on",
                        name="feed_event_ends_after_it_starts",
                        violation_error_message="It cannot end before it starts.",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="Preference",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("choices", models.JSONField(blank=True, default=dict)),
                (
                    "user",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="calendar_preference",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "abstract": False,
            },
        ),
    ]
