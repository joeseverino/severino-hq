"""Content pipeline."""

from typing import override

from django.db import models

from hq.platform.application.display_words import QuotedCharField
from hq.platform.application.lists import split_list
from hq.platform.application.private_fields import SENTENCE, private
from hq.platform.application.references import Kind
from hq.platform.application.tone import Tone, TonedChoices
from hq.platform.core.models import free_slug
from hq.platform.core.timestamped import TimestampedModel
lazy from hq.platform.application.entity_links import page_url


class ContentItem(TimestampedModel):
    class Type(models.TextChoices):
        ARTICLE = "article", "Article"
        VIDEO = "video", "Video"
        LAB_WRITEUP = "lab_writeup", "Lab writeup"
        GUIDE = "guide", "Guide"
        REVIEW = "review", "Review"
        PORTFOLIO_PAGE = "portfolio_page", "Portfolio page"
        SERVICE_PAGE = "service_page", "Service page"
        CASE_STUDY = "case_study", "Case study"
        PAGE = "page", "Page"

    class Status(TonedChoices):
        DRAFT = "draft", Tone.NEUTRAL, "Draft"
        PUBLISHED = "published", Tone.GOOD, "Published"
        ARCHIVED = "archived", Tone.NEUTRAL, "Archived"

    title = QuotedCharField(max_length=200)
    slug = models.SlugField(max_length=220, unique=True, blank=True)
    content_type = models.CharField(max_length=24, choices=Type.choices, default=Type.ARTICLE)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    topic = QuotedCharField("description", max_length=300, blank=True)
    tags = models.CharField(max_length=300, blank=True)
    published_url = models.URLField("published URL", blank=True)
    published_at = models.DateField(null=True, blank=True)
    notes = private(models.TextField(blank=True), SENTENCE)

    related_projects = models.ManyToManyField("projects.Project", blank=True, related_name="content_items")
    related_assets = models.ManyToManyField("assets.Asset", blank=True, related_name="content_items")
    related_expenses = models.ManyToManyField("expenses.Expense", blank=True, related_name="content_items")
    related_documentation = models.ManyToManyField(
        "docs_index.DocumentationRecord",
        blank=True,
        related_name="content_items",
    )

    class Meta:
        ordering = ("-published_at", "title")
        indexes = [
            models.Index(fields=("status",)),
            models.Index(fields=("content_type",)),
            models.Index(fields=("published_at",)),
        ]

    @override
    def __str__(self) -> str:
        return self.title

    @override
    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = free_slug(ContentItem.objects, "slug", self.title, "content-item")
        super().save(*args, **kwargs)

    def get_absolute_url(self) -> str:
        return page_url(Kind.WRITEUP, self.slug)

    @property
    def state(self) -> ContentItem.Status:
        """Its status as the member its pill is drawn from, in its words and tone."""

        return self.Status(self.status)

    @property
    def tag_list(self) -> list[str]:
        return split_list(self.tags)


# The one place the registry is cut in two.
#
# ContentItem holds both halves of what the site publishes: the structural
# pages that make it navigable, and the editorial work that is the reason to
# visit. Those are different jobs (a page is written once and maintained, a
# writeup is published and then measured) so they are read on different
# screens, and the traffic each earns means a different thing.
#
# Declared as the smaller half and derived as its complement, so the partition
# is total by construction. A type added to the enum and not named here becomes
# a writeup, which is the safe default: it appears in a section rather than
# vanishing from both. Nothing downstream re-states this split: the two views,
# the analytics join and the nav all read it from here.
PAGE_TYPES = frozenset({ContentItem.Type.PAGE, ContentItem.Type.SERVICE_PAGE})
WRITEUP_TYPES = frozenset(ContentItem.Type) - PAGE_TYPES
