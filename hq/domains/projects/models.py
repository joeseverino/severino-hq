"""Projects / labs."""

from typing import override

from django.db import models

from hq.platform.application.display_words import QuotedCharField
from hq.platform.application.lists import split_list
from hq.platform.application.private_fields import SENTENCE, private
from hq.platform.application.references import Kind, Referable
from hq.platform.application.tone import Tone, TonedChoices
from hq.platform.core.models import free_slug
from hq.platform.core.timestamped import TimestampedModel
lazy from hq.platform.application.entity_links import page_url

PROJECT_CATEGORY_CHOICES = [
    ("wordpress_security", "WordPress security"),
    ("cloudflare", "Cloudflare"),
    ("dns_email_security", "DNS / email security"),
    ("homelab", "Homelab"),
    ("vps", "VPS"),
    ("tailscale", "Tailscale"),
    ("adguard", "AdGuard"),
    ("networking", "UniFi / networking"),
    ("tls_certificates", "TLS / certificates"),
    ("automation", "Automation / scripts"),
    ("cybersecurity_labs", "Cybersecurity labs"),
    ("other", "Other"),
]


class Project(TimestampedModel):
    class Status(TonedChoices):
        IDEA = "idea", Tone.NEUTRAL, "Idea"
        ACTIVE = "active", Tone.GOOD, "Active"
        PAUSED = "paused", Tone.ATTENTION, "Paused"
        COMPLETED = "completed", Tone.GOOD, "Completed"
        PUBLISHED = "published", Tone.GOOD, "Published"
        ARCHIVED = "archived", Tone.NEUTRAL, "Archived"

    name = QuotedCharField(max_length=160)
    slug = models.SlugField(max_length=180, unique=True, blank=True)
    category = models.CharField(
        max_length=40,
        choices=PROJECT_CATEGORY_CHOICES,
        default="other",
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    description = models.TextField(blank=True)
    technologies_used = models.CharField(max_length=300, blank=True)
    repository_url = models.URLField("repository URL", blank=True)
    # GitHub's own number for that repository, by which a rename is followed
    # (`services.sync_repositories`); None until HQ reads it at that address.
    github_id = models.BigIntegerField(null=True, editable=False)
    # Whether HQ's dependency update run covers the repository. Set only by the
    # `project.dependency_updates.set` capability, which holds its precondition.
    dependency_updates = models.BooleanField(default=False)
    public_url = models.URLField("public URL", blank=True)
    deployment_notes = private(models.TextField(blank=True), SENTENCE)
    security_notes = private(models.TextField(blank=True), SENTENCE)
    notes = private(models.TextField(blank=True), SENTENCE)

    referable = Referable(kind="project", key="slug", shows=("name",))

    class Meta:
        ordering = ("name",)
        indexes = [
            models.Index(fields=("status",)),
            models.Index(fields=("category",)),
        ]

    @override
    def __str__(self) -> str:
        return self.name

    @override
    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = free_slug(Project.objects, "slug", self.name, "project")
        # An address someone changed may name another repository.
        if self.github_id and not Project.objects.filter(pk=self.pk, repository_url=self.repository_url).exists():
            self.github_id = None
        super().save(*args, **kwargs)

    def get_absolute_url(self) -> str:
        return page_url(Kind.PROJECT, self.slug)

    @property
    def state(self) -> Project.Status:
        """Its status as the member its pill is drawn from, in its words and tone."""

        return self.Status(self.status)

    @property
    def tech_list(self) -> list[str]:
        return split_list(self.technologies_used)
