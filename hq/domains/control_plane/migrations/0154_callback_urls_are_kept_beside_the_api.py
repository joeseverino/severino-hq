"""The release before refuses a spec or a status that says a client's callback URLs, so they are kept beside them."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0153_a_workflow_writes_a_change"),
    ]

    operations = [
        migrations.AddField(
            model_name="managedresource",
            name="callbacks",
            field=models.JSONField(blank=True, null=True, verbose_name="sign-in addresses"),
        ),
    ]
