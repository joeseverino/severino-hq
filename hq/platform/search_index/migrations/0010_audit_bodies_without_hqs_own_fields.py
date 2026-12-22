"""An audit row's words leave out the fields HQ derives for itself, so its rows
are drawn again from their records once HQ serves (``services.reproject``)."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("search_index", "0009_worded_bodies"),
    ]

    operations = []
