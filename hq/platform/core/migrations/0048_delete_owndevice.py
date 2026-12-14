"""A person's own device is known by the identity provider's ``own_device``
grant alone, so the registry HQ kept beside it goes."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("core", "0047_server_error_per_failure")]

    operations = [migrations.DeleteModel(name="OwnDevice")]
