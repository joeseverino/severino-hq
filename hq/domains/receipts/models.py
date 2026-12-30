"""Receipts."""

from decimal import Decimal
from typing import override

from django.db import models

from hq.platform.application.display_words import QuotedCharField
from hq.platform.application.labels import dotted
from hq.platform.application.private_fields import AMOUNT, NAME, SENTENCE, private
from hq.platform.application.references import Kind, Referable
from hq.platform.core.timestamped import TimestampedModel
lazy from hq.platform.application.entity_links import page_url
lazy from hq.platform.application.moments import when_day
lazy from hq.platform.application.money import money

from .storage import PrivateReceiptStorage, receipt_upload_path
lazy from .validation import FILE_TYPE_LABELS


class Receipt(TimestampedModel):
    """A receipt file linked to an expense and/or an asset."""

    file = models.FileField(upload_to=receipt_upload_path, storage=PrivateReceiptStorage())
    original_filename = private(QuotedCharField(max_length=255, blank=True), NAME)
    content_type = models.CharField(max_length=100, blank=True)
    size_bytes = models.PositiveIntegerField(default=0)

    vendor = private(QuotedCharField(max_length=160, blank=True), NAME)
    date = models.DateField(null=True, blank=True)
    amount = private(models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00")), AMOUNT)
    notes = private(models.TextField(blank=True), SENTENCE)

    related_expense = models.ForeignKey(
        "expenses.Expense",
        verbose_name="expense",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="receipts",
    )
    related_asset = models.ForeignKey(
        "assets.Asset",
        verbose_name="asset",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="receipts",
    )

    uploaded_at = models.DateTimeField(auto_now_add=True)

    referable = Referable(
        kind="receipt",
        shows=("vendor", "original_filename", "date", "amount"),
        name="label",
        note="paid_note",
        pickable=False,
    )

    class Meta:
        ordering = ("-uploaded_at",)
        indexes = [
            models.Index(fields=("uploaded_at",)),
            models.Index(fields=("date",)),
            models.Index(fields=("vendor",)),
        ]

    @override
    def __str__(self) -> str:
        label = self.original_filename or (self.file.name if self.file else "receipt")
        return str(dotted(self.vendor or "Receipt", label))

    @property
    def label(self) -> str:
        """What the receipt is called wherever it is named: who it is from, else its file."""

        return self.vendor or self.original_filename or "Receipt"

    @property
    def paid_note(self) -> str:
        """When and how much, beside its name where something else lists it."""

        return str(dotted(self.date and when_day(self.date), money(self.amount)))

    @property
    def file_type(self) -> str:
        """The stored file type as a person says it; blank for one HQ does not accept."""

        return FILE_TYPE_LABELS.get((self.content_type or "").strip().lower(), "")

    def get_absolute_url(self) -> str:
        return page_url(Kind.RECEIPT, str(self.pk))
