from decimal import Decimal

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models

import hq.domains.receipts.storage


class Migration(migrations.Migration):
    replaces = [
        ("receipts", "0001_initial"),
        ("receipts", "0002_help_text_copy"),
        ("receipts", "0003_form_labels_are_verbose_names"),
        ("receipts", "0004_drop_help_text"),
        ("receipts", "0005_indexes_read_both_ways"),
    ]

    initial = True

    dependencies = [
        ("assets", "0001_squashed_0008_indexes_read_both_ways"),
        ("expenses", "0001_squashed_0008_indexes_read_both_ways"),
    ]

    operations = [
        migrations.CreateModel(
            name="Receipt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("original_filename", models.CharField(blank=True, max_length=255)),
                ("content_type", models.CharField(blank=True, max_length=100)),
                ("size_bytes", models.PositiveIntegerField(default=0)),
                ("vendor", models.CharField(blank=True, max_length=160)),
                ("date", models.DateField(blank=True, null=True)),
                ("amount", models.DecimalField(decimal_places=2, default=Decimal("0.00"), max_digits=12)),
                ("notes", models.TextField(blank=True)),
                ("uploaded_at", models.DateTimeField(auto_now_add=True)),
                (
                    "related_asset",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="receipts",
                        to="assets.asset",
                        verbose_name="asset",
                    ),
                ),
                (
                    "related_expense",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="receipts",
                        to="expenses.expense",
                        verbose_name="expense",
                    ),
                ),
                (
                    "file",
                    models.FileField(
                        storage=hq.domains.receipts.storage.PrivateReceiptStorage(),
                        upload_to=hq.domains.receipts.storage.receipt_upload_path,
                    ),
                ),
            ],
            options={
                "ordering": ("-uploaded_at",),
                "indexes": [
                    models.Index(fields=["vendor"], name="receipts_re_vendor_e64069_idx"),
                    models.Index(fields=["uploaded_at"], name="receipts_re_uploade_04c66b_idx"),
                    models.Index(fields=["date"], name="receipts_re_date_af6f9c_idx"),
                ],
            },
        ),
    ]
