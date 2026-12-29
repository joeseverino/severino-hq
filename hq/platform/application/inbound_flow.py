"""An event's way from arriving to the readings it made due landing,
declared as a sequence (``sequences.SequenceSpec``): received, the read it
asked, and that read landed, a part for each kind it made due. Each has
landed once a read after HQ stored the event answered for what the event named
(``read_requests.landed``),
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

from hq.domains.control_plane.models import InboundEvent
from hq.domains.control_plane.observations.host import CONTAINER_CHANGED, PROVIDER as HOST
lazy from hq.domains.control_plane.provider_adapters import INBOUND, OBSERVATIONS

from .answer_clock import reached
from .asks import DONE, FAILED, QUEUED, Standing
from .entity_links import kind_label
from .inbound_reads import event_title, events, item_of
from .moments import as_yesterday_began, moment
from .read_requests import asked_reads, landed, read_request_lifetime
from .sequence_steps import Step
from .sequences import Example, Filed, Read, SequenceSpec, StepSpec
lazy from .automation_verdict import behind, changing_hqs_machine


@dataclass(frozen=True, slots=True)
class Arrived:
    """An event as its way reads it, from the item every list of events
    answers (``inbound_reads.item_of``): the provider that sent it, where HQ
    still admits one (else ""), what it is, what it names, when HQ stored it,
    the kinds it made due and the audit chain it arrived in."""

    by: str
    about: str
    subject: str
    applied_at: datetime
    reads: tuple[str, ...]
    audit: str

    @classmethod
    def of(cls, item: Mapping[str, Any]) -> Arrived:
        by = item["provider"] if item["provider"] in INBOUND else ""
        about = event_title(item["provider"], item["event"], item["subject"])
        # ``item_of`` writes every event's instant.
        applied_at = cast("datetime", moment(item["applied_at"]))
        return cls(by, about, item["subject"], applied_at, tuple(item["reads"]), item["audit"])


def _received(arrived: Arrived) -> Read:
    return Read(Standing(DONE, since=arrived.applied_at, word="Received", ended=arrived.applied_at), by=arrived.by)


def _asked(arrived: Arrived) -> Read | None:
    if not arrived.reads:
        return None
    kinds = get_text_list([kind_label(kind) for kind in arrived.reads], "and")
    return Read(Standing(DONE, kinds, word="Requested", ended=arrived.applied_at))


def _landed(arrived: Arrived) -> Read | None:
    """Each kind it made due, read since it arrived or not yet; one never read
    within ``read_request_lifetime`` is not read, unless it waits for a run."""

    if not arrived.reads:
        return None
    read = landed()
    ahead = _ahead(arrived)
    lapsed = not ahead and reached(arrived.applied_at + read_request_lifetime())
    parts = tuple(
        _part(kind, arrived.applied_at, read.get((kind, arrived.subject), read.get((kind, ""))), lapsed)
        for kind in arrived.reads
    )
    url = arrived.audit
    done = sum(part.done for part in parts)
    if done == len(parts):
        last = max((part.ended for part in parts if part.ended), default=None)
        return Read(Standing(DONE, word="Read", url=url, ended=last), parts)
    note = ahead or (f"{done} of {len(parts)} read" if len(parts) > 1 else "")
    if lapsed:
        return Read(Standing(FAILED, note, word="Not read", url=url), parts)
    return Read(Standing(QUEUED, note, since=arrived.applied_at, url=url), parts)


def _ahead(arrived: Arrived) -> str:
    """The run whose end asks for what ``arrived`` made due, where one holds it (``inbound.apply_events``)."""

    if arrived.by != HOST or not set(arrived.reads) <= set(CONTAINER_CHANGED):
        return ""
    run = changing_hqs_machine()
    held = run is not None and run.claimed_at is not None and run.claimed_at <= arrived.applied_at
    return behind(run) if run is not None and held else ""


def _part(kind: str, asked: datetime, read: datetime | None, lapsed: bool) -> Step:
    spec = OBSERVATIONS.get(kind)
    # A reading no one connection reads is read on the host.
    by = (spec.provider if spec is not None else None) or HOST
    if read is not None and read > asked:
        return Step(kind_label(kind), Standing(DONE, word="Read", ended=read), by=by)
    return Step(kind_label(kind), Standing(FAILED if lapsed else QUEUED, word="Not read" if lapsed else ""), by=by)


def _events(filed: Filed | None) -> dict[str, InboundEvent]:
    """The event ``filed`` names by its id, whatever became of it; else each
    kept with a kind it made due not read since it arrived
    (``read_requests.landed``), newest first: one whose every kind was read
    is done, as the events list says, and on its way no longer. One whose
    read never lands stands as what ended does, through the day after."""

    if filed is not None:
        found = events().filter(pk=filed.key) if filed.key.isdigit() else ()
        return {str(event.pk): event for event in found}
    adapt = connection.ops.adapt_datetimefield_value
    due = {kind for spec in INBOUND.values() for kinds in spec.events.values() for kind in kinds}
    read = {f"{kind} {subject}".strip(): adapt(at) for (kind, subject), at in landed().items() if kind in due}
    since = as_yesterday_began()
    unread = RawSQL(
        "reads <> '[]' AND EXISTS (SELECT 1 FROM json_each(reads) AS due"
        " LEFT JOIN json_each(%s) AS named ON named.key = due.value || ' ' || subject"
        " LEFT JOIN json_each(%s) AS whole ON whole.key = due.value"
        " WHERE COALESCE(named.value, whole.value, %s) <= applied_at)",
        (json.dumps(read), json.dumps(read), adapt(since)),
        output_field=BooleanField(),
    )
    return {str(event.pk): event for event in events().filter(unread, applied_at__gte=since)}


# An event, or a person's press, is its own ask: received and asked are each
# done as HQ stores it, and stand under way no longer than this.
_STORED_WITHIN = timedelta(hours=1)
RECEIVED = StepSpec("Received", _received, HOST, stalls_after=_STORED_WITHIN)
ASKED = StepSpec("Refresh requested", _asked, HOST, stalls_after=_STORED_WITHIN)
LANDED = StepSpec("Refreshed", _landed, HOST, asked=ASKED)

# The example estate's events by id (``example_estate.events.unread``): a
# push not read yet, and a unit's failure never.
_WAITING, _LAPSED = "9", "10"

EVENT = SequenceSpec(
    "inbound_event",
    (RECEIVED, ASKED, LANDED),
    about=lambda arrived: arrived.about,
    subject=lambda filed: Arrived.of(item_of(filed.record)),
    # It is the wait for the reading itself.
    stands_on=None,
    records=_events,
    examples={
        "waiting": Example("events-unread", _WAITING, LANDED, QUEUED),
        "not-read": Example("events-unread", _LAPSED, LANDED, FAILED),
    },
)


def _asked_read(filed: Filed) -> Arrived:
    """A read a person or HQ asked for that is not answered yet: its way from
    asked to landed is an event's (``ASKED``, ``LANDED``)."""

    read = filed.record
    return Arrived("", f"Read {read.label}", read.subject, read.requested_at, read.kinds, "")


# A read asked of a connection, answered when each kind it forces is read after it.
READ = SequenceSpec(
    "read",
    (ASKED, LANDED),
    about=lambda arrived: arrived.about,
    subject=_asked_read,
    stands_on=None,
    records=lambda _filed: {read.label: read for read in asked_reads()},
    # A refresh of a connection asked of the controller and not answered yet.
    examples={"waiting": Example("refreshes-asked", "portainer", LANDED, QUEUED)},
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows the events HQ is told of, and the reads it is asked for, declare."""

    return (EVENT, READ)
