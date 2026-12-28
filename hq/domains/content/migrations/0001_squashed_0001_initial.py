import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    replaces = [("content", "0001_initial")]

    initial = True

    dependencies = [
        ("assets", "0001_squashed_0008_indexes_read_both_ways"),
    ]

    operations = [
        migrations.CreateModel(
            name="ContentItem",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("title", models.CharField(max_length=200)),
                ("slug", models.SlugField(blank=True, max_length=220, unique=True)),
                (
                    "content_type",
                    models.CharField(
                        choices=[
                            ("article", "Article"),
                            ("video", "Video"),
                            ("lab_writeup", "Lab writeup"),
                            ("guide", "Guide"),
                            ("review", "Review"),
                            ("portfolio_page", "Portfolio page"),
                            ("service_page", "Service page"),
                            ("case_study", "Case study"),
                            ("page", "Page"),
                        ],
                        default="article",
                        max_length=24,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[("draft", "Draft"), ("published", "Published"), ("archived", "Archived")],
                        default="draft",
                        max_length=20,
                    ),
                ),
                ("topic", models.CharField(blank=True, max_length=300, verbose_name="description")),
                ("tags", models.CharField(blank=True, max_length=300)),
                ("published_url", models.URLField(blank=True, verbose_name="published URL")),
                ("published_at", models.DateField(blank=True, null=True)),
                ("notes", models.TextField(blank=True)),
                ("related_assets", models.ManyToManyField(blank=True, related_name="content_items", to="assets.asset")),
            ],
            options={
                "ordering": ("-published_at", "title"),
                "indexes": [
                    models.Index(fields=["status"], name="content_con_status_c88a23_idx"),
                    models.Index(fields=["content_type"], name="content_con_content_8fbc99_idx"),
                    models.Index(fields=["published_at"], name="content_con_publish_5be4f6_idx"),
                ],
            },
        ),
    ]
