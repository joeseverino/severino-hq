"""A record's row says what its page would first, so the rows are drawn again
from their records once HQ serves (``services.reproject``)."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("search_index", "0012_logs_in_place"),
    ]

    operations = []
