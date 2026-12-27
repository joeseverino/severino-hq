from django.db import migrations

from hq.platform.application.inventory import declared_identity


def restate(apps, _schema_editor):
    """Say again what makes each internal DNS record itself: its name and its
    answer's family. One name had one declaration, so no two become one."""

    resources = apps.get_model("control_plane", "ManagedResource").objects.filter(kind="adguard.rewrite")
    for resource in resources:
        resources.filter(pk=resource.pk).update(identity=declared_identity(resource))


class Migration(migrations.Migration):
    dependencies = [("control_plane", "0138_one_declaration_holds_a_record")]

    operations = [migrations.RunPython(restate, migrations.RunPython.noop)]
