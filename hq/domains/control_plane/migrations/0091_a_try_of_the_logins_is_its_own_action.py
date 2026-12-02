from django.db import migrations, models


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
    ]
