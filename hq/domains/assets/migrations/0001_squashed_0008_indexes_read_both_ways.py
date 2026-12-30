import django.core.validators
import django.db.models.expressions
import django.db.models.functions.math
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    replaces = [
        ("assets", "0001_initial"),
        ("assets", "0002_help_text_copy"),
        ("assets", "0003_business_use_in_range"),
        ("assets", "0004_infrastructure_reference"),
        ("assets", "0005_deductible_is_generated"),
        ("assets", "0006_drop_help_text"),
        ("assets", "0007_cost_unknown_is_null"),
        ("assets", "0008_indexes_read_both_ways"),
    ]

    initial = True

    dependencies = [
        ("projects", "0001_squashed_0008_a_push_is_read_from_the_app"),
    ]

    operations = [
        migrations.CreateModel(
            name="Asset",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("item_name", models.CharField(max_length=160)),
                ("slug", models.SlugField(blank=True, max_length=180, unique=True)),
                ("vendor", models.CharField(blank=True, max_length=120)),
                (
                    "category",
                    models.CharField(
                        choices=[
                            ("networking", "Networking gear"),
                            ("server_hardware", "Server hardware"),
                            ("software", "Software"),
                            ("subscription", "Subscription"),
                            ("domain", "Domain"),
                            ("hosting", "Hosting"),
                            ("camera_audio", "Camera / audio"),
                            ("office", "Office equipment"),
                            ("tools", "Tools"),
                            ("training", "Training"),
                            ("other", "Other"),
                        ],
                        default="other",
                        max_length=30,
                    ),
                ),
                ("purchase_date", models.DateField(blank=True, null=True)),
                ("total_cost", models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True)),
                (
                    "business_use_percentage",
                    models.PositiveSmallIntegerField(
                        default=100,
                        validators=[
                            django.core.validators.MinValueValidator(0, message="Must be between 0 and 100."),
                            django.core.validators.MaxValueValidator(100, message="Must be between 0 and 100."),
                        ],
                    ),
                ),
                (
                    "payment_method",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("cash", "Cash"),
                            ("debit", "Debit card"),
                            ("credit", "Credit card"),
                            ("ach", "ACH / bank transfer"),
                            ("paypal", "PayPal"),
                            ("other", "Other"),
                        ],
                        max_length=20,
                    ),
                ),
                ("serial_number", models.CharField(blank=True, max_length=120)),
                ("warranty_date", models.DateField(blank=True, null=True)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("active", "Active"),
                            ("retired", "Retired"),
                            ("sold", "Sold"),
                            ("returned", "Returned"),
                            ("replaced", "Replaced"),
                        ],
                        default="active",
                        max_length=20,
                    ),
                ),
                ("notes", models.TextField(blank=True)),
                (
                    "infrastructure",
                    models.CharField(
                        blank=True, db_index=True, default="", max_length=300, verbose_name="tracked in HQ as"
                    ),
                ),
                ("infrastructure_name", models.CharField(blank=True, default="", editable=False, max_length=200)),
                (
                    "estimated_deductible_amount",
                    models.GeneratedField(
                        db_persist=True,
                        expression=django.db.models.expressions.CombinedExpression(
                            django.db.models.functions.math.Round(
                                django.db.models.expressions.CombinedExpression(
                                    django.db.models.expressions.CombinedExpression(
                                        django.db.models.functions.math.Round(
                                            django.db.models.expressions.CombinedExpression(
                                                models.F("total_cost"), "*", models.Value(100)
                                            ),
                                            output_field=models.FloatField(),
                                        ),
                                        "*",
                                        models.F("business_use_percentage"),
                                    ),
                                    "/",
                                    models.Value(100.0),
                                )
                            ),
                            "/",
                            models.Value(100.0),
                        ),
                        null=True,
                        output_field=models.DecimalField(decimal_places=2, max_digits=12),
                    ),
                ),
                ("related_projects", models.ManyToManyField(blank=True, related_name="assets", to="projects.project")),
            ],
            options={
                "ordering": ("-purchase_date", "item_name"),
                "indexes": [
                    models.Index(fields=["status"], name="assets_asse_status_347ce9_idx"),
                    models.Index(fields=["category"], name="assets_asse_categor_f3ee6a_idx"),
                    models.Index(fields=["purchase_date"], name="assets_asse_purchas_8495f5_idx"),
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("business_use_percentage__gte", 0), ("business_use_percentage__lte", 100)),
                        name="asset_business_use_in_range",
                        violation_error_message="Must be between 0 and 100.",
                    )
                ],
            },
        ),
    ]
