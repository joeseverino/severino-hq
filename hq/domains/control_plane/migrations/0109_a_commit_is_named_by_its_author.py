from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0108_a_connection_of_a_retired_provider_is_dropped"),
    ]

    operations = [
        migrations.RenameField(model_name="sourceproposal", old_name="committer", new_name="author"),
        migrations.RenameField(model_name="adoptedcatalog", old_name="committer", new_name="author"),
    ]
