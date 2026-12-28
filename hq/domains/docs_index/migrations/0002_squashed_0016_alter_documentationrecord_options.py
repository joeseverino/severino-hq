"""What a document refers to that is made after it, an expense among them, which refers to one back."""

from django.db import migrations, models


class Migration(migrations.Migration):
    replaces = [
        ("docs_index", "0002_initial"),
        ("docs_index", "0003_rename_secret_adjacent_to_restricted"),
        ("docs_index", "0004_documentationrecord_published_at"),
        ("docs_index", "0005_alter_documentationrecord_doc_type"),
        ("docs_index", "0006_alter_documentationrecord_status"),
        ("docs_index", "0007_help_text_copy"),
        ("docs_index", "0008_rules"),
        ("docs_index", "0009_doc_type_queue_report"),
        ("docs_index", "0010_delete_task_docs"),
        ("docs_index", "0011_task_retired"),
        ("docs_index", "0012_url_label"),
        ("docs_index", "0013_acronym_names"),
        ("docs_index", "0014_last_changed"),
        ("docs_index", "0015_drop_help_text"),
        ("docs_index", "0016_alter_documentationrecord_options"),
    ]

    initial = True

    dependencies = [
        ("docs_index", "0001_squashed_0001_initial"),
        ("expenses", "0001_squashed_0008_indexes_read_both_ways"),
        ("projects", "0001_squashed_0008_a_push_is_read_from_the_app"),
    ]

    operations = [
        migrations.AddField(
            model_name="documentationrecord",
            name="related_expenses",
            field=models.ManyToManyField(blank=True, related_name="documentation_records", to="expenses.expense"),
        ),
        migrations.AddField(
            model_name="documentationrecord",
            name="related_projects",
            field=models.ManyToManyField(blank=True, related_name="documentation_records", to="projects.project"),
        ),
    ]
