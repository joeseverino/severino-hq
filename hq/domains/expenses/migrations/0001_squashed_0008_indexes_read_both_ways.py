from decimal import Decimal

import django.core.validators
import django.db.models.deletion
import django.db.models.expressions
import django.db.models.functions.math
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    replaces = [
        ("expenses", "0001_initial"),
        ("expenses", "0002_help_text_copy"),
        ("expenses", "0003_business_use_in_range"),
        ("expenses", "0004_paid_from_and_about_references"),
        ("expenses", "0005_deductible_is_generated"),
        ("expenses", "0006_form_labels_are_verbose_names"),
        ("expenses", "0007_drop_help_text"),
        ("expenses", "0008_indexes_read_both_ways"),
    ]

    initial = True

    dependencies = [
        ("assets", "0001_squashed_0008_indexes_read_both_ways"),
        ("content", "0001_squashed_0001_initial"),
        ("docs_index", "0001_squashed_0001_initial"),
        ("projects", "0001_squashed_0008_a_push_is_read_from_the_app"),
    ]

    operations = [
        migrations.CreateModel(
            name="Expense",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("date", models.DateField()),
                ("vendor", models.CharField(max_length=160)),
                ("item", models.CharField(max_length=200)),
                (
                    "category",
                    models.CharField(
                        choices=[
                            ("hosting", "Hosting"),
                            ("domains", "Domains"),
                            ("software", "Software"),
                            ("hardware", "Hardware"),
                            ("networking", "Networking gear"),
                            ("office", "Office equipment"),
                            ("education", "Education / training"),
                            ("subscriptions", "Subscriptions"),
                            ("content_production", "Content production"),
                            ("consulting_tools", "Consulting tools"),
                            ("professional_services", "Professional services"),
                            ("miscellaneous", "Miscellaneous"),
                        ],
                        default="miscellaneous",
                        max_length=32,
                    ),
                ),
                ("total_cost", models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12)),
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
                ("business_purpose", models.CharField(blank=True, max_length=300)),
                ("notes", models.TextField(blank=True)),
                (
                    "related_asset",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="expenses",
                        to="assets.asset",
                        verbose_name="asset",
                    ),
                ),
                (
                    "related_content",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="expenses",
                        to="content.contentitem",
                        verbose_name="writeup or page",
                    ),
                ),
                (
                    "related_documentation",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="expenses",
                        to="docs_index.documentationrecord",
                        verbose_name="document",
                    ),
                ),
                (
                    "related_project",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="expenses",
                        to="projects.project",
                        verbose_name="project",
                    ),
                ),
                (
                    "about",
                    models.CharField(blank=True, db_index=True, default="", max_length=300, verbose_name="also for"),
                ),
                ("about_name", models.CharField(blank=True, default="", editable=False, max_length=200)),
                (
                    "paid_from",
                    models.CharField(blank=True, db_index=True, default="", max_length=300, verbose_name="paid from"),
                ),
                ("paid_from_name", models.CharField(blank=True, default="", editable=False, max_length=200)),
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
                        output_field=models.DecimalField(decimal_places=2, max_digits=12),
                    ),
                ),
            ],
            options={
                "ordering": ("-date", "-id"),
                "indexes": [
                    models.Index(fields=["category"], name="expenses_ex_categor_fcaba7_idx"),
                    models.Index(fields=["vendor"], name="expenses_ex_vendor_9d801d_idx"),
                    models.Index(fields=["date"], name="expenses_ex_date_17a2b2_idx"),
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("business_use_percentage__gte", 0), ("business_use_percentage__lte", 100)),
                        name="expense_business_use_in_range",
                        violation_error_message="Must be between 0 and 100.",
                    )
                ],
            },
        ),
    ]
