"""An event's way from arriving to the readings it made due landing,
declared as a sequence (``sequences.SequenceSpec``): received, the read it
asked, and that read landed, a part for each kind it made due. Each kind has
landed once it was read after HQ stored the event (``ReadMoments.answered``),
so the way keeps no state of its own, and its last step opens the audit chain
the event arrived in, which the read's ask and its answer join."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

from django.db import connection
from django.db.models import BooleanField
from django.db.models.expressions import RawSQL
from django.utils.text import get_text_list

from hq.domains.control_plane.models import InboundEvent, OperationRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST
lazy from hq.domains.control_plane.provider_adapters import INBOUND, OBSERVATIONS

from .answer_clock import reached
from .asks import DONE, FAILED, QUEUED, Standing
from .entity_links import kind_label
from .inbound_reads import event_title, item_of
from .moments import moment
from .read_requests import ReadMoments, forced_reads, read_request_lifetime
from .security import Principal
from .sequence_steps import Step
from .sequences import Example, Holds, Read, SequenceSpec, StepSpec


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
    return Read(Standing(DONE, since=arrived.applied_at, word="Received", ended=arrived.applied_at), by=arrived.by)


def _asked(arrived: Arrived) -> Read | None:
    if not arrived.reads:
        return None
    kinds = get_text_list([kind_label(kind) for kind in arrived.reads], "and")
    return Read(Standing(DONE, kinds, word="Asked", ended=arrived.applied_at))


def _landed(arrived: Arrived) -> Read | None:
    """Each kind it made due, read since it arrived or not yet; one never read
    while its ask stood stopped forcing a read and is not read."""

    if not arrived.reads:
        return None
    moments = ReadMoments.now().with_own_work()
    lapsed = reached(arrived.applied_at + read_request_lifetime())
    parts = tuple(_part(kind, arrived.applied_at, moments, lapsed) for kind in arrived.reads)
    url = arrived.audit
    done = sum(part.done for part in parts)
    if done == len(parts):
        last = max((part.ended for part in parts if part.ended), default=None)
        return Read(Standing(DONE, word="Read", url=url, ended=last), parts)
    note = f"{done} of {len(parts)} read" if len(parts) > 1 else ""
    if lapsed:
        return Read(Standing(FAILED, note, word="Not read", url=url), parts)
    return Read(Standing(QUEUED, note, since=arrived.applied_at, word="Waiting", url=url), parts)


def _part(kind: str, asked: datetime, moments: ReadMoments, lapsed: bool) -> Step:
    spec = OBSERVATIONS.get(kind)
    # A reading no one connection reads is read on the host.
    by = (spec.provider if spec is not None else None) or HOST
    if moments.answered(asked, (kind,)):
        return Step(kind_label(kind), Standing(DONE, word="Read", ended=moments.read.get(kind)), by=by)
    return Step(
        kind_label(kind), Standing(FAILED if lapsed else QUEUED, word="Not read" if lapsed else "Waiting"), by=by
    )


def _subjects(_holds: Holds) -> dict[str, Arrived]:
    """Each event kept with a kind it made due not read since it arrived
    (``ReadMoments.answered``), newest first, by its id; one whose every kind
    was read is done, as the events list says, and on its way no longer."""

    adapt = connection.ops.adapt_datetimefield_value
    read = json.dumps({kind: adapt(at) for kind, at in ReadMoments.now().with_own_work().read.items()})
    unread = RawSQL(
        "EXISTS (SELECT 1 FROM json_each(reads) AS due LEFT JOIN json_each(%s) AS seen ON seen.key = due.value"
        " WHERE seen.value IS NULL OR seen.value <= applied_at)",
        (read,),
        output_field=BooleanField(),
    )
    return {str(event.pk): Arrived.of(item_of(event)) for event in InboundEvent.objects.filter(unread)}


def _past(key: str, _work: tuple[OperationRequest, ...], _reader: Principal | None) -> Arrived | None:
    """The event ``key`` once each kind it made due was read."""

    event = InboundEvent.objects.filter(pk=key).first() if key.isdigit() else None
    return Arrived.of(item_of(event)) if event is not None else None


# An event, or a person's press, is its own ask: received and asked are each
# done as HQ stores it, and stand under way no longer than this.
_STORED_WITHIN = timedelta(hours=1)
RECEIVED = StepSpec("Received", _received, HOST, stalls_after=_STORED_WITHIN)
ASKED = StepSpec("Read asked", _asked, HOST, stalls_after=_STORED_WITHIN)
LANDED = StepSpec("Read landed", _landed, HOST, waiting="Once it is asked", asked=ASKED)

# The example estate's events by id (``example_estate.events.unread``): a
# push not read yet, and a unit's failure never.
_WAITING, _LAPSED = "8", "9"

EVENT = SequenceSpec(
    "inbound_event",
    (RECEIVED, ASKED, LANDED),
    about=lambda arrived: arrived.about,
    subjects=_subjects,
    past=_past,
    examples={
        "waiting": Example("events-unread", _WAITING, LANDED, QUEUED),
        "not-read": Example("events-unread", _LAPSED, LANDED, FAILED),
    },
)


def _asked_reads(_holds: Holds) -> dict[str, Arrived]:
    """Each read a person or HQ asked for that is not answered yet, by what it
    reads: its way from asked to landed is an event's (``ASKED``, ``LANDED``)."""

    return {
        read.label: Arrived("", f"Read {read.label}", read.requested_at, read.kinds or (), "")
        for read in forced_reads()
    }


# A read asked of a connection, answered when each kind it forces is read after it.
READ = SequenceSpec(
    "read",
    (ASKED, LANDED),
    about=lambda arrived: arrived.about,
    subjects=_asked_reads,
    # A refresh of a connection asked of the controller and not answered yet.
    examples={"waiting": Example("refreshes-asked", "portainer", LANDED, QUEUED)},
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows the events HQ is told of, and the reads it is asked for, declare."""

    return (EVENT, READ)
