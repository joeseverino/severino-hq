from django.db import migrations, models

from hq_sdk.rules import Rule


def forget_typed(apps, _schema_editor):
    """A login a sign-in claimed was typed by somebody, and nothing proved whose it is."""

    apps.get_model("core", "LinkedAccount").objects.filter(provider="github").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0005_security_checks_and_repo_rules"),
    ]

    operations = [
        migrations.RunPython(forget_typed, migrations.RunPython.noop),
        migrations.RemoveConstraint(model_name="linkedaccount", name="unique_linked_account_login"),
        migrations.AddField(
            model_name="linkedaccount",
            name="account_id",
            field=models.CharField(blank=True, db_default="", default="", max_length=40, verbose_name="account ID"),
        ),
        migrations.AddField(
            model_name="linkedaccount",
            name="grant",
            field=models.TextField(blank=True, db_default="", default=""),
        ),
        migrations.AddConstraint(
            model_name="linkedaccount",
            constraint=models.UniqueConstraint(
                condition=models.Q(("account_id", "")),
                fields=("provider", "login"),
                name="unique_linked_account_login",
            ),
        ),
        migrations.AddConstraint(
            model_name="linkedaccount",
            constraint=models.UniqueConstraint(
                condition=models.Q(("account_id", ""), _negated=True),
                fields=("provider", "account_id"),
                name="unique_linked_account_id",
            ),
        ),
        migrations.RemoveConstraint(model_name="personrole", name="person_role_is_a_known_role"),
        migrations.AlterField(
            model_name="personrole",
            name="role",
            field=models.CharField(blank=True, choices=[("viewer", "Viewer"), ("operator", "Operator")], max_length=16),
        ),
        migrations.AddConstraint(
            model_name="personrole",
            constraint=Rule(
                condition=models.Q(("role__in", ["viewer", "operator", ""])),
                field="role",
                name="person_role_is_a_known_role",
                violation_error_message="Must be one of: viewer, operator, or blank.",
            ),
        ),
    ]
