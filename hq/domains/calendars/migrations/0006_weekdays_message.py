"""A new message for the rule that only a weekly entry names its days."""

from django.db import migrations, models

import hq_sdk.rules


class Migration(migrations.Migration):
    dependencies = [
        ("calendars", "0005_feed_events"),
    ]

    operations = [
        migrations.AlterConstraint(
            model_name="entry",
            name="calendar_entry_weekdays_only_weekly",
            constraint=hq_sdk.rules.Rule(
                condition=models.Q(("weekdays", ""), ("repeat", "weekly"), _connector="OR"),
                field="weekdays",
                name="calendar_entry_weekdays_only_weekly",
                violation_error_message="Choose days only for a weekly entry.",
            ),
        ),
    ]
