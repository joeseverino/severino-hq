"""An event's way from arriving to the readings it made due landing,
declared as a sequence (``sequences.SequenceSpec``): received, the read it
asked, and that read landed, a part for each kind it made due. Each kind has
landed once it was read after HQ stored the event (``ReadMoments.answered``),
so the way keeps no state of its own, and its last step opens the audit chain
the event arrived in, which the read's ask and its answer join."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.utils import timezone

from hq.domains.control_plane.models import InboundEvent
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
from hq.domains.control_plane.observations.host import PROVIDER as HOST
lazy from hq.domains.control_plane.provider_adapters import OBSERVATIONS

from .asks import DONE, FAILED, QUEUED, Standing
from .derivations import reached
from .entity_links import kind_label
from .inbound_reads import item_of, subject_words
from .moments import moment, when
from .projection import read_once
from .read_requests import ReadMoments, read_request_lifetime
from .sequences import Example, Read, SequenceSpec, Step, StepSpec


@dataclass(frozen=True, slots=True)
class Arrived:
    """An event as its way reads it, from the item every list of events
    answers (``inbound_reads.item_of``): who sent it, what it is, when HQ
    stored it, the kinds it made due and the audit chain it arrived in."""

    provider: str
    about: str
    applied_at: datetime
    reads: tuple[str, ...]
    audit: str

    @classmethod
    def of(cls, item: Mapping[str, Any]) -> Arrived:
        on = subject_words(item["provider"], item["subject"])
        about = f"{item['provider_label']} {item['event']}" + (f" on {on}" if on else "")
        applied_at = moment(item["applied_at"]) or timezone.now()
        return cls(item["provider"], about, applied_at, tuple(item["reads"]), item["audit"])


def _received(arrived: Arrived) -> Read:
    return Read(Standing(DONE, when(arrived.applied_at), word="Received"), by=arrived.provider)


def _asked(arrived: Arrived) -> Read | None:
    if not arrived.reads:
        return None
    return Read(Standing(DONE, ", ".join(map(kind_label, arrived.reads)), word="Asked"))


def _landed(arrived: Arrived) -> Read | None:
    """Each kind it made due, read since it arrived or not yet; one never read
    while its ask stood stopped forcing a read and is not read."""

    if not arrived.reads:
        return None
    moments = read_once("inbound_flow.moments", ReadMoments.now)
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
        return Step(kind_label(kind), Standing(DONE, when(moments.read[kind]), word="Read"), by=by)
    return Step(
        kind_label(kind), Standing(FAILED if lapsed else QUEUED, word="Not read" if lapsed else "Waiting"), by=by
    )


def _subject(key: str) -> Arrived:
    provider, _, delivery = key.partition("/")
    return Arrived.of(item_of(InboundEvent.objects.get(provider=provider, delivery_id=delivery)))


def _subjects() -> tuple[str, ...]:
    """Each event kept that made a reading due, newest first."""

    events = InboundEvent.objects.exclude(reads=[]).values_list("provider", "delivery_id")
    return tuple(f"{provider}/{delivery}" for provider, delivery in events)


RECEIVED = StepSpec("Received", _received, HOST)
ASKED = StepSpec("Read asked", _asked, HOST)
LANDED = StepSpec("Read landed", _landed, HOST, waiting="Once it is asked")

# The example estate's events (``example_estate.events``): two kinds read
# since the edge's alert, a push read since, a push not yet, and a unit's
# failure never.
_EDGE, _PUSH, _WAITING, _LAPSED = (
    f"{provider}/00000000-0000-4000-8000-{number:012d}"
    for provider, number in (("cloudflare_api", 2), (GITHUB, 3), (GITHUB, 6), (HOST, 7))
)

EVENT = SequenceSpec(
    "inbound_event",
    (RECEIVED, ASKED, LANDED),
    about=lambda arrived: arrived.about,
    subject=_subject,
    subjects=_subjects,
    examples={
        "landed": Example("standard", _EDGE),
        "pushed": Example("standard", _PUSH),
        "waiting": Example("events-unread", _WAITING, LANDED, QUEUED),
        "not-read": Example("events-unread", _LAPSED, LANDED, FAILED),
    },
)


def sequences() -> tuple[SequenceSpec, ...]:
    """The workflows the events HQ is told of declare."""

    return (EVENT,)
