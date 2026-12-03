"""What each provider holds, as a controller last read it.

Its own module so the store alone imports it (pyproject's import contracts):
every other reader reads through ``application.facts``, which reads the table
once per request.
"""

from typing import Any

from django.db import models
from django.utils import timezone
from django.utils.functional import cached_property

from hq.platform.core.stored_json import StoredJSONField
from hq.platform.core.timestamped import TimestampedModel
lazy from hq.domains.control_plane.provider_adapters.contracts import REFUSALS


# A callable, which Django reads on first use: the contracts live in the
# provider package, whose import loads every provider.
def refusal_choices() -> list[tuple[str, str]]:
    return [(value, value) for value in REFUSALS]


class ProviderInventory(TimestampedModel):
    """What a provider actually holds, as a controller last saw it.

    A cache, and named to stay one: AdGuard or Nginx Proxy Manager own their
    state, so nothing reconciles from this or derives anything from it that
    outlives the next sweep. It exists so an operator can see what is out there
    and adopt it.
    """

    kind = models.CharField(primary_key=True, max_length=64)
    # Read through its kind's schema, as every write holds it.
    records = StoredJSONField(
        default=list, blank=True, load="hq.domains.control_plane.observations.contract.snapshot_records"
    )
    reachable = models.BooleanField(default=True)
    # False when the controller holds no connection that could read the kind.
    connected = models.BooleanField(default=True)
    error = models.CharField(max_length=500, blank=True)
    # The cause's own text behind ``error``, kept apart so a page draws HQ's
    # words and folds the machine's.
    detail = models.CharField(max_length=500, blank=True)
    # What the provider refused when unreachable: the credential, or one
    # permission. Blank when the read failed for another reason.
    refusal = models.CharField(max_length=16, blank=True, choices=refusal_choices)
    # Parts of the kind the last read could not read while the rest read, as
    # ``control_plane.reading_parts.clean_refused_parts`` stores them.
    refused_parts = StoredJSONField(
        default=list, blank=True, load="hq.domains.control_plane.reading_parts.refused_parts"
    )
    # A row is only a claim about a moment, and a surface showing it has to be
    # able to say how old that moment is: the last read that answered, or none
    # when no read has.
    observed_at = models.DateTimeField(null=True, blank=True)
    # When its provider was last asked, answered or not, never later than
    # the read itself, so nothing asked after a read takes it for an answer
    # (``application.read_requests.ReadMoments``). ``observed_at`` is this
    # moment of the last read that answered.
    read_at = models.DateTimeField(default=timezone.now)
    controller_id = models.CharField("controller ID", max_length=160, blank=True)

    @cached_property
    def loaded(self) -> Any:
        """``records`` as the column's load reads them, once per row: the
        one form a reader holds them in."""

        return self._meta.get_field("records").load(self)

    class Meta:
        ordering = ("kind",)
        verbose_name_plural = "provider inventories"
