"""Assets / equipment."""

from typing import override

from django.db import models

from hq.platform.application import business_use
from hq.platform.application.display_words import QuotedCharField
from hq.platform.application.private_fields import AMOUNT, IDENTIFIER, NAME, SENTENCE, private, scaled
from hq.platform.application.references import CERTIFICATE, Kind, Referable, ReferenceField
from hq.platform.application.tone import Tone, TonedChoices
from hq.platform.core.models import free_slug
from hq.platform.core.timestamped import TimestampedModel
lazy from hq.platform.application.entity_links import page_url
lazy from hq.platform.application.moments import when_day

PAYMENT_METHOD_CHOICES = [
    ("cash", "Cash"),
    ("debit", "Debit card"),
    ("credit", "Credit card"),
    ("ach", "ACH / bank transfer"),
    ("paypal", "PayPal"),
    ("other", "Other"),
]

ASSET_CATEGORY_CHOICES = [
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
]


class Asset(TimestampedModel):
    class Status(TonedChoices):
        ACTIVE = "active", Tone.GOOD, "Active"
        # Out of use, by plan: nothing to act on.
        RETIRED = "retired", Tone.NEUTRAL, "Retired"
        SOLD = "sold", Tone.NEUTRAL, "Sold"
        RETURNED = "returned", Tone.NEUTRAL, "Returned"
        REPLACED = "replaced", Tone.NEUTRAL, "Replaced"

    item_name = private(QuotedCharField(max_length=160), NAME)
    slug = models.SlugField(max_length=180, unique=True, blank=True)
    vendor = private(QuotedCharField(max_length=120, blank=True), NAME)
    category = models.CharField(max_length=30, choices=ASSET_CATEGORY_CHOICES, default="other")
    purchase_date = models.DateField(null=True, blank=True)
    # Null until it is known: a cost of zero is a free asset.
    total_cost = private(models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True), AMOUNT)
    business_use_percentage = models.PositiveSmallIntegerField(default=100, validators=business_use.VALIDATORS)
    estimated_deductible_amount = private(business_use.deductible(null=True), scaled("total_cost"))
    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHOD_CHOICES, blank=True)
    serial_number = private(models.CharField(max_length=120, blank=True), IDENTIFIER)
    warranty_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    notes = private(models.TextField(blank=True), SENTENCE)

    related_projects = models.ManyToManyField("projects.Project", blank=True, related_name="assets")
    # The machine, domain or certificate this asset is.
    infrastructure = ReferenceField(
        "tracked in HQ as",
        kinds=("machine", "zone", CERTIFICATE),
        heading="Assets",
        shows=("slug", "item_name", "purchase_date"),
        note="bought_note",
    )
    infrastructure_name = models.CharField(max_length=200, blank=True, default="", editable=False)

    referable = Referable(kind="asset", key="slug", shows=("item_name", "purchase_date"), note="bought_note")

    class Meta:
        ordering = ("-purchase_date", "item_name")
        indexes = [
            models.Index(fields=("status",)),
            models.Index(fields=("category",)),
            models.Index(fields=("purchase_date",)),
        ]
        constraints = [business_use.in_range("asset_business_use_in_range")]

    @override
    def __str__(self) -> str:
        return self.item_name

    @override
    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = free_slug(Asset.objects, "slug", self.item_name, "asset")
        super().save(*args, **kwargs)

    def get_absolute_url(self) -> str:
        return page_url(Kind.ASSET, self.slug)

    @property
    def state(self) -> Asset.Status:
        """Its status as the member its pill is drawn from, in its words and tone."""

        return self.Status(self.status)

    @property
    def bought_note(self) -> str:
        """When it was bought, beside its name where something else lists it."""

        return f"Bought {when_day(self.purchase_date)}" if self.purchase_date else ""
