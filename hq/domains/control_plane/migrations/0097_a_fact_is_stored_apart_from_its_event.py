"""What an event's body said is stored apart from the event, so what is
derived from what was told stands when an event that tells nothing arrives.

Each fact an event holds moves to its own row.
"""

import django.db.models.deletion
import django.db.models.functions.comparison
import django.db.models.functions.text
import django.db.models.lookups
from django.db import migrations, models

import hq_sdk.rules


def _moved(apps, _schema_editor):
    events = apps.get_model("control_plane", "InboundEvent").objects
    facts = apps.get_model("control_plane", "InboundFact").objects
    told = events.exclude(about="").exclude(said_at=None).exclude(fact={})
    facts.bulk_create(
        facts.model(
            inbound_event=event,
            provider=event.provider,
            event=event.event,
            subject=event.subject,
            about=event.about,
            said_at=event.said_at,
            fact=event.fact,
        )
        for event in told.iterator()
        if event.about.strip()
    )


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0096_an_operation_keys_its_approval"),
    ]

    operations = [
        migrations.CreateModel(
            name="InboundFact",
            fields=[
                (
                    "inbound_event",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="said",
                        serialize=False,
                        to="control_plane.inboundevent",
                    ),
                ),
                ("provider", models.CharField(max_length=64)),
                ("event", models.CharField(max_length=120)),
                ("subject", models.CharField(blank=True, max_length=255)),
                ("about", models.CharField(max_length=255)),
                ("said_at", models.DateTimeField()),
                ("fact", models.JSONField()),
            ],
        ),
        migrations.RunPython(_moved, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="inboundfact",
            constraint=hq_sdk.rules.Rule(
                condition=models.Q(
                    django.db.models.lookups.GreaterThan(
                        django.db.models.functions.text.Length(
                            django.db.models.functions.comparison.Cast(
                                django.db.models.functions.text.Trim("about"), models.BinaryField()
                            )
                        ),
                        0,
                    )
                ),
                field="about",
                name="inbound_fact_says_what_it_is_about",
                pattern="[^ ]",
                violation_error_message="A fact says what it is about.",
            ),
        ),
        migrations.RemoveField(
            model_name="inboundevent",
            name="about",
        ),
        migrations.RemoveField(
            model_name="inboundevent",
            name="fact",
        ),
        migrations.RemoveField(
            model_name="inboundevent",
            name="said_at",
        ),
    ]
