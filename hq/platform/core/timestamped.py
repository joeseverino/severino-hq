"""The created and updated stamps a model shares.

A leaf of its own, so a model that needs only these imports nothing of HQ's
audit models and the layers they reach.
"""

from django.db import models
from django.utils import timezone


class TimestampedModel(models.Model):
    """Shared timestamps for create/update tracking."""

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
