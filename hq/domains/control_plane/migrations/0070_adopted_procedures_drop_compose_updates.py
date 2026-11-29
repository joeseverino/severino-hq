from django.db import migrations

from hq.domains.control_plane.procedure_fields import RetireProcedureFields

# The fields a Compose deploy procedure carried before apps were released by
# their own repository's pull.


class Migration(migrations.Migration):
    dependencies = [
        ("control_plane", "0069_a_pull_request_can_be_merged"),
    ]

    operations = [
        RetireProcedureFields("compose_updates", "compose_images"),
    ]
