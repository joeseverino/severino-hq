"""The release before refuses a status that says when its certificate renews, so it is kept beside it."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0149_a_servers_load_is_of_its_folder"),
    ]

    operations = [
        migrations.AddField(
            model_name="managedresource",
            name="renewal",
            field=models.JSONField(blank=True, editable=False, null=True),
        ),
    ]
