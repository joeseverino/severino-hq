"""The created and updated stamps a model shares.

A leaf of its own, so a model that needs only these imports nothing of HQ's
audit models and the layers they reach.
"""

from typing import Any, override

from django.db import models
from django.utils import timezone


class UpdatedModel(models.Model):
    """When a record last changed, which a call's ``expected_updated_at`` is compared with.

    A save that names its fields moves it when a person sets any of them, and
    leaves it when each is HQ's own (``editable=False``), so what HQ observes
    of a record never refuses a call that acts on it.
    """

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

    @override
    def save(self, *args: Any, **kwargs: Any) -> None:
        if (named := kwargs.get("update_fields")) is not None:
            # ``update_or_create`` adds every date the model holds, this one with them.
            fields = {*named} - {"updated_at"}
            moved = any(self._meta.get_field(name).editable for name in fields)
            kwargs["update_fields"] = fields | {"updated_at"} if moved else fields
        super().save(*args, **kwargs)


class TimestampedModel(UpdatedModel):
    """When a record was made, beside when it last changed."""

    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        abstract = True
