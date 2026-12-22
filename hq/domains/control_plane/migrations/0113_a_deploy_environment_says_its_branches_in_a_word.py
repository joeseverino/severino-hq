from django.db import migrations

# A deploy environment's branches are the controller's word for GitHub's
# policy: any, protected or custom. The example estate stored the branches a
# custom policy names, which the record's shape refuses.
KIND = "github.repository"


def say_the_policy(apps, _schema_editor):
    for row in apps.get_model("control_plane", "ProviderInventory").objects.filter(kind=KIND):
        listed = [
            environment
            for record in row.records
            for environment in record.get("environments", ())
            if isinstance(environment.get("branches"), list)
        ]
        for environment in listed:
            environment["branches"] = "custom"
        if listed:
            row.save(update_fields=["records"])


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0112_audit_leaves_hqs_own_fields_out"),
    ]

    operations = [
        migrations.RunPython(say_the_policy, migrations.RunPython.noop),
    ]
