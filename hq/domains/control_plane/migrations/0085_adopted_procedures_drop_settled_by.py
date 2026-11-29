from django.db import migrations

# A run ends when its playbook ends, so no procedure names a read that
# settles it. AdoptedProcedure forbids a field it does not declare, so a
# catalog that still holds it cannot be read. Its verification already
# carries the settling read's statements, which adoption folded in.
RETIRED = "settled_by"


def drop_settled_by(apps, schema_editor):
    Catalog = apps.get_model("control_plane", "AdoptedCatalog")
    for catalog in Catalog.objects.all():
        procedures = [
            {key: value for key, value in procedure.items() if key != RETIRED} for procedure in catalog.procedures
        ]
        if procedures != catalog.procedures:
            catalog.procedures = procedures
            catalog.save(update_fields=["procedures"])


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0084_reads_are_judged_by_when_they_were_read"),
    ]

    operations = [
        migrations.RunPython(drop_settled_by, migrations.RunPython.noop),
    ]
