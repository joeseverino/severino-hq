"""A record named by its own columns is searched where it lies (``in_place``), so
the rows once drawn of it go, and any other's are drawn again, once HQ serves
(``services.reproject``)."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("search_index", "0011_choices_in_words"),
    ]

    operations = []
