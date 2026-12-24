from django.db import migrations, models


def deployed(apps, _schema_editor):
    """Each kept release's deployment, as its snapshot said it: when it went
    live, its subject, and whether it did."""

    for snapshot in apps.get_model("core", "ReleaseSnapshot").objects.all():
        kept = snapshot.readings
        live, subject = kept.pop("deployed", True), kept.pop("subject", "")
        if went_live := kept.get("went_live_at"):
            snapshot.deployments = [
                {
                    "environment": "production",
                    "sha": snapshot.commit,
                    "subject": subject,
                    "state": "inactive",
                    "outcome": "live" if live else "not-deployed",
                    "created_at": went_live,
                    "ended_at": went_live,
                }
            ]
        snapshot.save(update_fields=["readings", "deployments"])


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0051_session_grant"),
    ]

    operations = [
        migrations.AddField(
            model_name="releasesnapshot",
            name="deployments",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.RunPython(deployed, migrations.RunPython.noop),
    ]
