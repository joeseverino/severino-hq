"""When HQ next reads each thing it reads itself.

Its own module so ``application.reading_due`` alone imports it (pyproject's
import contracts): every move of a row is that module's.
"""

from typing import override

from django.db import models

from hq.platform.core.rules import Rule, has_text


class ReadingDue(models.Model):
    """The next read of one ``subject`` of one kind, or, with no subject, the
    next check of which subjects the kind has."""

    kind = models.CharField(max_length=64)
    # As the kind's records name it: an address, an image, a digest.
    subject = models.CharField(max_length=512, blank=True)
    # None for one whose answer never changes, read again only when asked.
    due_at = models.DateTimeField(null=True, blank=True)
    # When it is due sooner, which counts only while its condition holds
    # (``reading_due.Reach``): HQ is used, or the events that keep it current
    # stopped. None for one with no such moment.
    soon_at = models.DateTimeField(null=True, blank=True)
    # When the read that last took it began.
    tried_at = models.DateTimeField(null=True, blank=True)
    # When the first of the reads that failed since the last good one began.
    failing_since = models.DateTimeField(null=True, blank=True)
    # A read that begins at or after this moment is owed.
    asked_at = models.DateTimeField(null=True, blank=True)
    # The chain of its latest ask, which what the read stores continues.
    traceparent = models.CharField(max_length=55, blank=True, editable=False)
    # A person pressed for it and waits on it, so a page says it is under way.
    awaited = models.BooleanField(default=False)

    class Meta:
        verbose_name_plural = "readings due"
        indexes = (models.Index(fields=("kind", "due_at"), name="reading_due_by_kind"),)
        constraints = (
            models.UniqueConstraint(fields=("kind", "subject"), name="one_reading_due_per_subject"),
            has_text("kind", "reading_due_names_its_kind", "Name the kind of reading."),
            Rule(
                condition=models.Q(asked_at=None) | models.Q(due_at__isnull=False),
                name="an_asked_reading_is_due",
                violation_error_message="A reading that was asked for is due.",
                field="due_at",
            ),
        )

    @override
    def __str__(self) -> str:
        return f"{self.kind} {self.subject}".rstrip()
