"""A request keeps each of its failures, each by an id of its own: a row
already kept was its request's only error, so it goes by its request's id."""

from django.db import migrations, models


def addressed(apps, schema_editor):
    apps.get_model("core", "ServerError").objects.update(error_id=models.F("request_id"))


class Migration(migrations.Migration):
    dependencies = [("core", "0046_audit_rows_name_their_records")]

    operations = [
        migrations.AddField(
            model_name="servererror",
            name="error_id",
            field=models.CharField(max_length=64, null=True, verbose_name="error ID"),
        ),
        migrations.RunPython(addressed, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="servererror",
            name="error_id",
            field=models.CharField(max_length=64, unique=True, verbose_name="error ID"),
        ),
        migrations.AlterField(
            model_name="servererror",
            name="request_id",
            field=models.CharField(db_index=True, max_length=64, verbose_name="request ID"),
        ),
        migrations.AddConstraint(
            model_name="servererror",
            constraint=models.UniqueConstraint(
                fields=("request_id", "exception", "message"), name="core_server_error_once"
            ),
        ),
    ]
