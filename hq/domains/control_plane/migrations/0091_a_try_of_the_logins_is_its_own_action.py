from django.db import migrations, models

# A try of a playbook's logins was a scan of its record, so each one already
# kept is moved to its own action: a waiting one is claimed by the claim that
# now names it, and every one reads as what it was.
RECORD_KIND = "automation.operation"


def move_tries(apps, _schema_editor):
    operations = apps.get_model("control_plane", "OperationRequest").objects
    operations.filter(action="scan", resource__kind=RECORD_KIND).update(action="try-logins")


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0090_inbound_event_traceparent"),
    ]

    operations = [
        migrations.AlterField(
            model_name="operationrequest",
            name="action",
            field=models.CharField(
                choices=[
                    ("reconcile", "Apply HQ's config"),
                    ("renew", "Renew certificate"),
                    ("delete", "Remove"),
                    ("restart", "Restart"),
                    ("start", "Start"),
                    ("stop", "Stop"),
                    ("reset-failed", "Clear failure"),
                    ("enable", "Enable"),
                    ("approve-routes", "Approve routes"),
                    ("run", "Run"),
                    ("scan", "Scan playbooks"),
                    ("try-logins", "Check logins"),
                    ("merge", "Merge"),
                ],
                max_length=20,
            ),
        ),
        migrations.RunPython(move_tries, migrations.RunPython.noop),
    ]
