from django.db import migrations, models

# What the schedule ran that its ending audit row says changed nothing. That
# row is the only kind ``prune_routine`` deletes, so a job whose row is gone was
# routine, and one filed as done was not.
ROUTINE = """
UPDATE jobs_job SET routine = 1
WHERE state = 'succeeded' AND actor = 'timer' AND requested_by_id IS NULL
AND id NOT IN (
    SELECT replace(object_id, '-', '') FROM core_auditlog
    WHERE object_type = 'Background job' AND action = 'done'
)
"""


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0052_release_deployments"),
        ("jobs", "0010_jobs_are_read_newest_first_by_index"),
    ]

    operations = [
        migrations.AddField(
            model_name="job",
            name="routine",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.RunSQL(ROUTINE, migrations.RunSQL.noop),
    ]
