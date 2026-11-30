"""An event's way from arriving to the readings it made due landing,
declared as a sequence (``sequences.SequenceSpec``): received, the read it
asked, and that read landed, a part for each kind it made due. Each kind has
landed once it was read after HQ stored the event (``ReadMoments.answered``),
so the way keeps no state of its own, and its last step opens the audit chain
the event arrived in, which the read's ask and its answer join."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from django.db import connection
from django.db.models import BooleanField
from django.db.models.expressions import RawSQL
from django.utils.text import get_text_list

from hq.domains.control_plane.models import InboundEvent
from hq.domains.control_plane.observations.host import PROVIDER as HOST
lazy from hq.domains.control_plane.provider_adapters import INBOUND, OBSERVATIONS

from .asks import DONE, FAILED, QUEUED, Standing
from .derivations import reached
from .entity_links import kind_label
from .inbound_reads import event_title, item_of
from .moments import moment
from .projection import read_once
from .read_requests import ReadMoments, read_request_lifetime
from .sequences import Example, Read, SequenceSpec, Step, StepSpec


@dataclass(frozen=True, slots=True)
class Arrived:
    """An event as its way reads it, from the item every list of events
    answers (``inbound_reads.item_of``): the provider that sent it, where HQ
    still admits one (else ""), what it is, when HQ stored it, the kinds it
    made due and the audit chain it arrived in."""

    by: str
    about: str
    applied_at: datetime
    reads: tuple[str, ...]
    audit: str

    @classmethod
    def of(cls, item: Mapping[str, Any]) -> Arrived:
        by = item["provider"] if item["provider"] in INBOUND else ""
        about = event_title(item["provider"], item["event"], item["subject"])
        # ``item_of`` writes every event's instant.
        applied_at = cast("datetime", moment(item["applied_at"]))
        return cls(by, about, applied_at, tuple(item["reads"]), item["audit"])


def _received(arrived: Arrived) -> Read:
    return Read(Standing(DONE, since=arrived.applied_at, word="Received"), by=arrived.by)


def _asked(arrived: Arrived) -> Read | None:
    if not arrived.reads:
        return None
    return Read(Standing(DONE, get_text_list([kind_label(kind) for kind in arrived.reads], "and"), word="Asked"))


def _landed(arrived: Arrived) -> Read | None:
    """Each kind it made due, read since it arrived or not yet; one never read
    while its ask stood stopped forcing a read and is not read."""

    if not arrived.reads:
        return None
    moments = _moments()
    lapsed = reached(arrived.applied_at + read_request_lifetime())
    parts = tuple(_part(kind, arrived.applied_at, moments, lapsed) for kind in arrived.reads)
    url = arrived.audit
    done = sum(part.done for part in parts)
    if done == len(parts):
        return Read(Standing(DONE, word="Read", url=url), parts)
    note = f"{done} of {len(parts)} read" if len(parts) > 1 else ""
    if lapsed:
        return Read(Standing(FAILED, note, word="Not read", url=url), parts)
    return Read(Standing(QUEUED, note, since=arrived.applied_at, word="Waiting", url=url), parts)


def _part(kind: str, asked: datetime, moments: ReadMoments, lapsed: bool) -> Step:
    spec = OBSERVATIONS.get(kind)
    by = spec.provider if spec is not None else HOST
    if moments.answered(asked, (kind,)):
        return Step(kind_label(kind), Standing(DONE, word="Read"), by=by)
    return Step(
        kind_label(kind), Standing(FAILED if lapsed else QUEUED, word="Not read" if lapsed else "Waiting"), by=by
    )


def _moments() -> ReadMoments:
    return read_once("inbound_flow.moments", ReadMoments.now)


def _subjects() -> dict[str, Arrived]:
    """Each event kept with a kind it made due not read since it arrived
    (``ReadMoments.answered``), newest first, by its id; one whose every kind
    was read is done, as the events list says, and on its way no longer."""

    adapt = connection.ops.adapt_datetimefield_value
    read = json.dumps({kind: adapt(at) for kind, at in _moments().read.items()})
    unread = RawSQL(
        "EXISTS (SELECT 1 FROM json_each(reads) AS due LEFT JOIN json_each(%s) AS seen ON seen.key = due.value"
        " WHERE seen.value IS NULL OR seen.value <= applied_at)",
        (read,),
        output_field=BooleanField(),
    )
    return {str(event.pk): Arrived.of(item_of(event)) for event in InboundEvent.objects.filter(unread)}


RECEIVED = StepSpec("Received", _received, HOST)
ASKED = StepSpec("Read asked", _asked, HOST)
LANDED = StepSpec("Read landed", _landed, HOST, waiting="Once it is asked")

# The example estate's events by id (``example_estate.events.unread``): a
# push not read yet, and a unit's failure never.
_WAITING, _LAPSED = "6", "7"

EVENT = SequenceSpec(
    "inbound_event",
    (RECEIVED, ASKED, LANDED),
    about=lambda arrived: arrived.about,
    subjects=_subjects,
    examples={
        "waiting": Example("events-unread", _WAITING, LANDED, QUEUED),
        "not-read": Example("events-unread", _LAPSED, LANDED, FAILED),
    },
)


def sequences() -> tuple[SequenceSpec, ...]:
    """The workflows the events HQ is told of declare."""

    return (EVENT,)
