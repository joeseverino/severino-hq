"""The tables keep each column undeclared here for the release before this one,
which names them in its every query. Each is dropped in the release after."""

from django.db import migrations, models


def forget_who(apps, _schema_editor):
    """An undeclared reference would refuse its person's deletion, which no longer clears it."""

    apps.get_model("core", "AgentAccess").objects.update(changed_by=None)


class Migration(migrations.Migration):
    dependencies = [("core", "0006_a_github_account_is_proven")]

    operations = [
        migrations.RunPython(forget_who, migrations.RunPython.noop),
        migrations.RemoveConstraint(model_name="agentidentity", name="agent_identity_signs_in_a_known_way"),
        migrations.AlterField("agentidentity", "signs_in", models.CharField(max_length=16, null=True)),
        migrations.AlterField("appearance", "changed_at", models.DateTimeField(null=True)),
        migrations.AlterField("pin", "created_at", models.DateTimeField(null=True)),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField("agentaccess", "changed_at"),
                migrations.RemoveField("agentaccess", "changed_by"),
                migrations.RemoveField("agentidentity", "signs_in"),
                migrations.RemoveField("appearance", "changed_at"),
                migrations.RemoveField("pin", "created_at"),
            ]
        ),
        migrations.RemoveConstraint(model_name="idempotencyrecord", name="unique_api_idempotency_key_per_actor"),
        migrations.AddConstraint(
            model_name="idempotencyrecord",
            constraint=models.UniqueConstraint(fields=("actor", "key"), name="unique_api_idempotency_key_per_actor"),
        ),
    ]
