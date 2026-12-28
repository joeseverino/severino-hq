"""Which of HQ's optional sections are on.

An install that has an account chose none of this and keeps every section it has; a new one starts without them.
"""

from django.conf import settings
from django.db import migrations, models


def keep_what_is_there(apps, _schema_editor):
    if apps.get_model(settings.AUTH_USER_MODEL).objects.exists():
        choice = apps.get_model("core", "SectionChoice")
        choice.objects.bulk_create(choice(section=section, on=True) for section in ("Projects", "Web", "Business"))


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0001_squashed_0055_an_arrival_is_a_row"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="SectionChoice",
            fields=[
                ("section", models.CharField(max_length=40, primary_key=True, serialize=False)),
                ("on", models.BooleanField(default=False)),
            ],
        ),
        migrations.RunPython(keep_what_is_there, migrations.RunPython.noop),
    ]
