"""What a content item refers to that is made after it, an expense among them, which refers to one back."""

from django.db import migrations, models


class Migration(migrations.Migration):
    replaces = [
        ("content", "0002_initial"),
        ("content", "0003_collapse_status_and_add_page_type"),
        ("content", "0004_description_holds_300_characters"),
        ("content", "0005_drop_wordpress_fields"),
        ("content", "0006_url_label"),
        ("content", "0007_form_labels_are_verbose_names"),
        ("content", "0008_drop_help_text"),
        ("content", "0009_alter_contentitem_options"),
    ]

    initial = True

    dependencies = [
        ("content", "0001_squashed_0001_initial"),
        ("docs_index", "0001_squashed_0001_initial"),
        ("expenses", "0001_squashed_0008_indexes_read_both_ways"),
        ("projects", "0001_squashed_0008_a_push_is_read_from_the_app"),
    ]

    operations = [
        migrations.AddField(
            model_name="contentitem",
            name="related_documentation",
            field=models.ManyToManyField(blank=True, related_name="content_items", to="docs_index.documentationrecord"),
        ),
        migrations.AddField(
            model_name="contentitem",
            name="related_expenses",
            field=models.ManyToManyField(blank=True, related_name="content_items", to="expenses.expense"),
        ),
        migrations.AddField(
            model_name="contentitem",
            name="related_projects",
            field=models.ManyToManyField(blank=True, related_name="content_items", to="projects.project"),
        ),
    ]
