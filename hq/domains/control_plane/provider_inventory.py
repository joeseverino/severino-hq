"""What each provider holds, as a controller last read it.

Its own module so the store alone imports it (pyproject's import contracts):
every other reader reads through ``application.facts``, which reads the table
once per request.
"""

from collections.abc import Sequence
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from django.db import models
from django.utils import timezone
from django.utils.functional import cached_property
from pydantic import ValidationError

from hq.platform.core.stored_json import StoredJSONField
from hq.platform.core.timestamped import TimestampedModel
lazy from hq.domains.control_plane.provider_adapters.contracts import REFUSALS
lazy from hq.platform.application.private_fields import as_shown

if TYPE_CHECKING:
    from .observations.contract import ObservationRecord


# A callable, which Django reads on first use: the contracts live in the
# provider package, whose import loads every provider.
def refusal_choices() -> list[tuple[str, str]]:
    return [(value, value) for value in REFUSALS]


def _load(row: ProviderInventory) -> tuple[ObservationRecord, ...]:
    column: Any = row._meta.get_field("records")
    return column.load(row)


class ProviderInventory(TimestampedModel):
    """What a provider actually holds, as a controller last saw it.

    A cache, and named to stay one: AdGuard or Nginx Proxy Manager own their
    state, so nothing reconciles from this or derives anything from it that
    outlives the next sweep. It exists so an operator can see what is out there
    and adopt it.
    """

    kind = models.CharField(primary_key=True, max_length=64)
    # Read through its kind's schema, as every write holds it.
    records: models.Field[Sequence[object], list[object]] = StoredJSONField(
        default=list, blank=True, load="hq.domains.control_plane.observations.snapshot_records"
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
    def _admitted(self) -> tuple[tuple[ObservationRecord, ...], int]:
        """The records the column's load admits and how many it refuses, each
        read on its own once any is refused."""

        try:
            return _load(self), 0
        except ValidationError:
            kept: list[ObservationRecord] = []
            for record in self.records:
                with suppress(ValidationError):
                    kept.extend(_load(type(self)(kind=self.kind, records=[record])))
            return tuple(kept), len(self.records) - len(kept)

    @property
    def loaded(self) -> tuple[ObservationRecord, ...]:
        """``records`` as their kind's schema reads them, once per row: the
        one form a reader holds them in, what is private stood in for in a demo."""

        return as_shown(self._admitted[0])

    @property
    def misfits(self) -> int:
        """How many stored records the schema refuses, which ``loaded`` leaves
        out and ``reading_parts.refused_parts`` names."""

        return self._admitted[1]

    class Meta:
        ordering = ("kind",)
        verbose_name_plural = "provider inventories"
