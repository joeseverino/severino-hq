"""A row says a choice in its words, so the rows are drawn again from their
records once HQ serves (``services.reproject``)."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("search_index", "0010_audit_bodies_without_hqs_own_fields"),
    ]

    operations = []
