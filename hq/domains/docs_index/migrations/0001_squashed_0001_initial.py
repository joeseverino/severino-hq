import django.utils.timezone
from django.db import migrations, models

import hq_sdk.rules


class Migration(migrations.Migration):
    replaces = [("docs_index", "0001_initial")]

    initial = True

    dependencies = [
        ("assets", "0001_squashed_0008_indexes_read_both_ways"),
    ]

    operations = [
        migrations.CreateModel(
            name="DocumentationRecord",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("doc_id", models.SlugField(max_length=80, unique=True, verbose_name="doc ID")),
                ("title", models.CharField(max_length=200)),
                (
                    "doc_type",
                    models.CharField(
                        choices=[
                            ("runbook", "Runbook"),
                            ("architecture_note", "Architecture note"),
                            ("deployment_guide", "Deployment guide"),
                            ("troubleshooting_guide", "Troubleshooting guide"),
                            ("recovery_procedure", "Recovery procedure"),
                            ("public_article_draft", "Public article draft"),
                            ("decision_record", "Decision record"),
                            ("report", "Report"),
                            ("queue", "Queue"),
                        ],
                        default="runbook",
                        max_length=32,
                    ),
                ),
                ("system_service", models.CharField(blank=True, max_length=120, verbose_name="system")),
                (
                    "environment",
                    models.CharField(
                        choices=[
                            ("homelab", "Homelab"),
                            ("vps", "VPS"),
                            ("wordpress", "WordPress"),
                            ("cloudflare", "Cloudflare"),
                            ("tailscale", "Tailscale"),
                            ("adguard", "AdGuard"),
                            ("unifi", "UniFi"),
                            ("local_mac", "Local Mac"),
                            ("other", "Other"),
                        ],
                        default="other",
                        max_length=20,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("draft", "Draft"),
                            ("active", "Active"),
                            ("deprecated", "Deprecated"),
                            ("archived", "Archived"),
                        ],
                        default="draft",
                        max_length=20,
                    ),
                ),
                (
                    "sensitivity",
                    models.CharField(
                        choices=[
                            ("public", "Public"),
                            ("internal", "Internal"),
                            ("sensitive", "Sensitive"),
                            ("restricted", "Restricted"),
                        ],
                        default="internal",
                        max_length=20,
                    ),
                ),
                ("obsidian_path", models.CharField(blank=True, max_length=400)),
                ("github_path", models.CharField(blank=True, max_length=400)),
                ("external_url", models.URLField(blank=True, verbose_name="external URL")),
                ("last_reviewed", models.DateField(blank=True, null=True, verbose_name="last changed")),
                ("notes", models.TextField(blank=True)),
                ("published_at", models.DateField(blank=True, null=True)),
                (
                    "related_assets",
                    models.ManyToManyField(blank=True, related_name="documentation_records", to="assets.asset"),
                ),
            ],
            options={
                "verbose_name": "Documentation record",
                "ordering": ("-last_reviewed",),
                "indexes": [
                    models.Index(fields=["status"], name="docs_index__status_90607d_idx"),
                    models.Index(fields=["doc_type"], name="docs_index__doc_typ_f3bf58_idx"),
                    models.Index(fields=["environment"], name="docs_index__environ_1f67f7_idx"),
                    models.Index(fields=["sensitivity"], name="docs_index__sensiti_7cda62_idx"),
                    models.Index(fields=["last_reviewed"], name="docs_index__last_re_1dd0e1_idx"),
                ],
                "constraints": [
                    hq_sdk.rules.Rule(
                        condition=models.Q(("status__in", ["draft", "active", "deprecated", "archived"])),
                        field="status",
                        name="documentation_status_is_a_doc_status",
                        violation_error_message="A doc's status is one of: draft, active, deprecated, archived.",
                    )
                ],
            },
        ),
    ]
