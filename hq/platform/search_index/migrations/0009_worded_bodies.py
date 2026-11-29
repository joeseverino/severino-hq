"""A record's words say each key as its field is labeled, so its rows are drawn
again from their records once every app is migrated (``apps.reproject``)."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("search_index", "0008_title_identifiers_body"),
    ]

    operations = []
