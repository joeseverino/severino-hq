from django.db import migrations, models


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
            field=models.CharField(blank=True, default="", max_length=40, verbose_name="account ID"),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="linkedaccount",
            name="grant",
            field=models.TextField(blank=True, default=""),
            preserve_default=False,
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
    ]
