"""A server's load of its Caddy files is filed under its folder.

Under the server's own name it stood in the way of a site called the same.
"""

from django.db import migrations


def name_folders(apps, _schema_editor):
    for row in apps.get_model("control_plane", "WorkflowInstance").objects.filter(workflow="site"):
        names = row.carries.get("names", {})
        if names.get("server") and names.get("hostname") == names["server"]:
            row.key = f"reverse-proxy/{names['server']}"
            row.carries = {**row.carries, "names": {**names, "hostname": row.key}}
            row.save(update_fields=["key", "carries"])


class Migration(migrations.Migration):
    dependencies = [("control_plane", "0148_columns_nothing_reads_are_undeclared")]

    operations = [migrations.RunPython(name_folders, migrations.RunPython.noop)]
