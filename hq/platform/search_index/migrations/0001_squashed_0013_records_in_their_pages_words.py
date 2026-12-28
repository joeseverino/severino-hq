"""The rows drawn of the records HQ searches, and the full-text table over them, which triggers fill."""

from django.db import migrations, models

_DELETE = (
    "INSERT INTO search_index_fts(search_index_fts, rowid, title, identifiers, body) "
    "VALUES ('delete', old.id, old.title, old.identifiers, old.body);"
)
_INSERT = "INSERT INTO search_index_fts(rowid, title, identifiers, body) VALUES (new.id, new.title, new.identifiers, new.body);"
_FULL_TEXT = [
    (
        "CREATE VIRTUAL TABLE search_index_fts USING fts5(title, identifiers, body, "
        "content='search_index_searchdocument', content_rowid='id', "
        "tokenize='unicode61 remove_diacritics 2', prefix='2 3 4')"
    ),
    "CREATE TRIGGER search_document_ai AFTER INSERT ON search_index_searchdocument BEGIN " + _INSERT + " END",
    "CREATE TRIGGER search_document_ad AFTER DELETE ON search_index_searchdocument BEGIN " + _DELETE + " END",
    # An update that leaves every column as it stands touches no segment.
    (
        "CREATE TRIGGER search_document_au AFTER UPDATE OF title, identifiers, body ON search_index_searchdocument "
        "WHEN old.title IS NOT new.title OR old.identifiers IS NOT new.identifiers OR old.body IS NOT new.body "
        "BEGIN " + _DELETE + " " + _INSERT + " END"
    ),
    # Deleted text is scrubbed from the segments, not only marked, since the audit
    # and expense scopes make lingering text a retention leak.
    "INSERT INTO search_index_fts(search_index_fts, rank) VALUES ('secure-delete', 1)",
]


class Migration(migrations.Migration):
    replaces = [
        ("search_index", "0001_initial"),
        ("search_index", "0002_managed_resources"),
        ("search_index", "0003_readable_search_bodies"),
        ("search_index", "0004_fts_update_when_body_changes"),
        ("search_index", "0005_drop_duplicate_index"),
        ("search_index", "0006_records_scope_is_infrastructure"),
        ("search_index", "0007_acronym_names"),
        ("search_index", "0008_title_identifiers_body"),
        ("search_index", "0009_worded_bodies"),
        ("search_index", "0010_audit_bodies_without_hqs_own_fields"),
        ("search_index", "0011_choices_in_words"),
        ("search_index", "0012_logs_in_place"),
        ("search_index", "0013_records_in_their_pages_words"),
    ]

    initial = True

    dependencies = []

    operations = [
        migrations.CreateModel(
            name="SearchDocument",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("scope", models.CharField(max_length=40)),
                ("object_id", models.CharField(max_length=200, verbose_name="object ID")),
                ("body", models.TextField()),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("title", models.TextField(default="")),
                ("identifiers", models.TextField(default="")),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("scope", "object_id"), name="search_document_scope_object_unique")
                ],
            },
        ),
        migrations.RunSQL(_FULL_TEXT),
    ]
