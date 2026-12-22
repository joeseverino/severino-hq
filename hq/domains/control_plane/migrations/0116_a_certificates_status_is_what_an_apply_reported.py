from django.db import migrations

# A certificate's status is every member its apply reports, which its type
# requires. Two older writers stored less. An apply once failed whole when it
# could not read a consumer, so a status it stored with no
# unreachable_consumers had none. The example estate stored an expiry alone,
# with no consumer it was read from, which no apply reported: that record has
# not been read yet.
KIND = "tls.certificate"


def say_what_an_apply_reported(apps, _schema_editor):
    for row in apps.get_model("control_plane", "ManagedResource").objects.filter(kind=KIND).exclude(status={}):
        if "consumers" not in row.status:
            row.status = {}
        elif "unreachable_consumers" not in row.status:
            row.status["unreachable_consumers"] = []
        else:
            continue
        row.save(update_fields=["status"])


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0114_a_workflow_instance_is_a_row"),
    ]

    operations = [
        migrations.RunPython(say_what_an_apply_reported, migrations.RunPython.noop),
    ]
