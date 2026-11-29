from django.db import migrations

from hq.domains.control_plane.procedure_fields import RetireProcedureFields

# A run ends when its playbook ends, so no procedure names a read that
# settles it. Its verification already carries the settling read's
# statements, which adoption folded in.


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0084_reads_are_judged_by_when_they_were_read"),
    ]

    operations = [
        RetireProcedureFields("settled_by"),
    ]
