"""Expenses."""

from decimal import Decimal
from typing import override

from django.db import models

from hq.domains.assets.models import PAYMENT_METHOD_CHOICES
from hq.platform.application import business_use
from hq.platform.application.display_words import QuotedCharField
from hq.platform.application.labels import dotted
from hq.platform.application.private_fields import AMOUNT, NAME, SENTENCE, private, scaled
from hq.platform.application.references import Kind, Referable, ReferenceField
from hq.platform.core.timestamped import TimestampedModel
lazy from hq.platform.application.entity_links import page_url
lazy from hq.platform.application.moments import when_day
lazy from hq.platform.application.money import money

EXPENSE_CATEGORY_CHOICES = [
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
]
# What an expense nobody categorized is filed under.
DEFAULT_CATEGORY = "miscellaneous"


class Expense(TimestampedModel):
    date = models.DateField()
    vendor = private(QuotedCharField(max_length=160), NAME)
    item = private(QuotedCharField(max_length=200), NAME)
    category = models.CharField(max_length=32, choices=EXPENSE_CATEGORY_CHOICES, default=DEFAULT_CATEGORY)
    total_cost = private(models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00")), AMOUNT)
    business_use_percentage = models.PositiveSmallIntegerField(default=100, validators=business_use.VALIDATORS)
    estimated_deductible_amount = private(business_use.deductible(), scaled("total_cost"))
    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHOD_CHOICES, blank=True)
    business_purpose = private(QuotedCharField(max_length=300, blank=True), SENTENCE)
    notes = private(models.TextField(blank=True), SENTENCE)

    related_project = models.ForeignKey(
        "projects.Project",
        verbose_name="project",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="expenses",
    )
    related_asset = models.ForeignKey(
        "assets.Asset",
        verbose_name="asset",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="expenses",
    )
    related_content = models.ForeignKey(
        "content.ContentItem",
        verbose_name="writeup or page",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="expenses",
    )
    related_documentation = models.ForeignKey(
        "docs_index.DocumentationRecord",
        verbose_name="document",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="expenses",
    )

    # The account that paid, where a section of HQ keeps accounts.
    paid_from = ReferenceField(
        "paid from",
        role="account",
        heading="Expenses paid",
        shows=("vendor", "item", "date", "total_cost"),
        note="paid_note",
    )
    paid_from_name = private(models.CharField(max_length=200, blank=True, default="", editable=False), NAME)
    # What it was for, where that is not one of the four records above.
    about = ReferenceField(
        "also for",
        but=("project", "asset", "writeup", "document", "expense", "receipt"),
        heading="Expenses",
        shows=("vendor", "item", "date", "total_cost"),
        note="paid_note",
    )
    about_name = private(models.CharField(max_length=200, blank=True, default="", editable=False), NAME)

    referable = Referable(
        kind="expense", shows=("vendor", "item", "date", "total_cost"), note="paid_note", pickable=False
    )

    class Meta:
        ordering = ("-date", "-id")
        indexes = [
            models.Index(fields=("date",)),
            models.Index(fields=("category",)),
            models.Index(fields=("vendor",)),
        ]
        constraints = [business_use.in_range("expense_business_use_in_range")]

    @override
    def __str__(self) -> str:
        return self.label

    @property
    def label(self) -> str:
        """What the expense is called wherever it is named: who was paid, and
        for what. When is its note (``paid_note``), never part of its name."""

        return str(dotted(self.vendor, self.item))

    @property
    def paid_note(self) -> str:
        """When and how much, beside its name where something else lists it."""

        return str(dotted(when_day(self.date), money(self.total_cost)))

    def get_absolute_url(self):
        return page_url(Kind.EXPENSE, str(self.pk))
