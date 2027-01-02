"""What HQ knows of the events it was told of and the ones it takes: each
channel's standing, and what each declared event makes due.

The reading side of ``inbound``, which alone writes them, so a page or a
finding reads here without being able to say an event happened.
"""

import operator
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import reduce
from typing import TYPE_CHECKING, Annotated, Any, Final, NotRequired, TypedDict

from django.db.models import Q
from pydantic import Field, WithJsonSchema, with_config

from hq.domains.control_plane.bridge_names import Enumeration
from hq.domains.control_plane.inbound_spec import FACT_TEXT, FACT_VALUES
from hq.domains.control_plane.models import InboundEvent, InboundFact, InboundSource, told_fact
from hq.domains.control_plane.observations.cloudflare import WORKER_KIND, WorkerRecord
from hq.domains.control_plane.observations.contract import ObservationRecord
from hq.domains.control_plane.observations.github import REPOSITORY_KIND, WORKFLOW_RUN_KIND, WorkflowRunRecord
from hq.domains.control_plane.secret_shapes import VERIFIED_TOKEN
lazy from hq.domains.control_plane import inbound_worker
lazy from hq.domains.control_plane.inbound_spec import LOGOUT_ARRIVAL, InboundSpec, Sender
lazy from hq.domains.control_plane.observations import OBSERVATIONS
lazy from hq.domains.control_plane.provider_adapters import INBOUND
lazy from hq.domains.control_plane.providers import observed

from . import readings, workers
from .cadence import WorkerStanding, WorkerState, controller_possible, heard
from .card_items import Answer
from .entity_links import provider_label
from .json_schemas import Int64
from .labels import capfirst
from .projection import projected
from .record_errors import worded
from .tables import Cell, Fact
from .tone import Phrase, Tone
lazy from . import releases
lazy from .connections.credential_sight import PARTIAL, standing
lazy from .connections.guides import docs_url
lazy from .facts import stored_snapshot
lazy from .freshness import last_read
lazy from .page_reads import here
lazy from .paths import reads_whole

if TYPE_CHECKING:
    from .connections.credential_sight import Standing

# What each channel's reader is called in a sentence about it, as its
# channel's label (``InboundSource``) says it at the head of one.
LISTENER_NAMED: Final = "event listener"
LOCAL_NAMED: Final = "local event listener"
HOST_NAMED: Final = "host event reader"

# How often each channel's reader (the Worker's listener, the Docker reader)
# says it is listening when nothing happens, as the contract's
# InboundHeartbeatSeconds, and so how long a channel may go unheard before it
# is silent: two of these.
CHANNEL_EVERY = timedelta(minutes=5)
SILENT_AFTER = 2 * CHANNEL_EVERY


# A provider whose events HQ takes, the registry's component of that name.
INBOUND_PROVIDER = Enumeration(
    "A provider whose events HQ takes, as an admitted module's INBOUND declares it.",
    lambda: sorted(INBOUND),
    "InboundProvider",
)
type InboundProvider = Annotated[str, INBOUND_PROVIDER]


@with_config(extra="forbid")
class InboundArrival(TypedDict):
    """One event by its names: the provider's event, and its action after a
    dot; what it is about; the sender's delivery ID, which a repeat keeps;
    when it arrived; and, for an event its declaration gives one, its fact:
    the text at each of the declaration's pointers into the signed body,
    never the body."""

    provider: InboundProvider
    event: Annotated[str, Field(max_length=120)]
    subject: NotRequired[Annotated[str, Field(max_length=255)]]
    delivery_id: Annotated[str, Field(max_length=128)]
    received_at: Annotated[str, WithJsonSchema({"type": "string", "format": "date-time"})]
    about: NotRequired[
        Annotated[str, Field(max_length=255, description="What the fact is about, such as the commit a check ran on.")]
    ]
    said_at: NotRequired[
        Annotated[
            str, Field(max_length=64, description="When the body says the fact was said, in the provider's words.")
        ]
    ]
    fact: NotRequired[
        Annotated[
            dict[Annotated[str, Field(max_length=64)], Annotated[str, Field(max_length=FACT_TEXT)]],
            Field(max_length=FACT_VALUES, description="Each value of the fact, by its field."),
        ]
    ]
    token: NotRequired[
        Annotated[
            str,
            Field(
                max_length=8192,
                description="A back-channel logout's token, forwarded whole, which HQ verifies as its logout view does.",
            ),
            VERIFIED_TOKEN,
        ]
    ]


@with_config(extra="forbid")
class InboundBatch(TypedDict):
    """What one source was told happened (inbound.apply_events). No events says it is listening."""

    source: InboundSource
    events: Annotated[list[InboundArrival], Field(max_length=500)]
    reconnected: NotRequired[
        Annotated[
            bool,
            Field(
                description="The source has just reconnected and may have missed events, so HQ asks every reading "
                "they make due, at most once a minute."
            ),
        ]
    ]
    last_event_id: NotRequired[
        Annotated[
            Int64,
            Field(
                ge=0,
                description="The id, in the source's own log, of the last event this batch brings HQ up to. HQ keeps "
                "it as it takes the batch, for the listener to resume after.",
            ),
        ]
    ]


def unheard(source: InboundSource) -> WorkerState:
    """What a channel never heard from is: the listener is not set up, while
    HQ's host jobs are always there and have had nothing to say."""

    return WorkerState.UNHEARD if source == InboundSource.HOST else WorkerState.NOT_CONFIGURED


# Where setting up each listener and the Worker it hears is written down.
_SET_UP = {InboundSource.WORKER: "setting-it-up", InboundSource.LOCAL: "senders-on-this-host"}


def setup_guide(source: InboundSource, standing: WorkerStanding) -> str:
    """Where setting up ``source``'s listener and the Worker it hears is
    written down, for a channel not set up; "" for any other, and on an HQ
    no controller can reach, which holds the listener."""

    if standing.state is not WorkerState.NOT_CONFIGURED or source not in _SET_UP or not controller_possible():
        return ""
    return docs_url("Provider-Events.md", _SET_UP[source])


def channel(source: InboundSource) -> str:
    """What ``source``'s heartbeat is noted as (``readings.note``)."""

    return f"inbound-{source}"


_LAST_EVENT_ID = "last_event_id"


def taken_through(batch: InboundBatch) -> dict[str, int] | None:
    """What ``batch`` has its source's heartbeat hold: the last event HQ took
    of the source's log. None leaves it, as a source with no log does; a
    reconnect that names no event leaves nothing to resume after."""

    last = batch.get("last_event_id", 0)
    return {_LAST_EVENT_ID: last} if last or batch.get("reconnected") else None


def last_event_id(source: InboundSource) -> int:
    """The last event HQ took of ``source``'s log, 0 for none."""

    reading = readings.stored(readings.heartbeat(channel(source)))
    return 0 if reading is None else reading.value.get(_LAST_EVENT_ID, 0)


def channel_standing(source: InboundSource) -> WorkerStanding:
    """When ``source`` last reported, and whether that is too long ago. A
    channel never heard is never silent (``unheard``)."""

    named = worded(
        LISTENER_NAMED
        if source == InboundSource.WORKER
        else LOCAL_NAMED
        if source == InboundSource.LOCAL
        else HOST_NAMED
    )
    if (beat := heard(channel(source))) is not None:
        return WorkerStanding.beat(beat, named=named, unheard=unheard(source))
    return WorkerStanding(seen_at=None, silent=False, named=named, unheard=unheard(source))


def covers(kind: str) -> bool:
    """Whether events keep ``kind`` current now: a declaration is complete
    for it and its channel was heard lately. A channel gone silent, or never
    heard, covers nothing, so its readings are swept as before."""

    for spec in INBOUND.values():
        if kind in spec.complete:
            standing = channel_standing(arrives_by(spec))
            if standing.known and not standing.silent:
                return True
    return False


def falls_silent() -> datetime | None:
    """The earliest moment a channel heard now goes silent, and so stops
    covering what it kept current; None when none is heard."""

    standings = (channel_standing(source) for source in InboundSource)
    return min(
        (standing.seen_at + SILENT_AFTER for standing in standings if standing.seen_at and not standing.silent),
        default=None,
    )


def arrives_by(spec: InboundSpec) -> InboundSource:
    """The channel a declaration's events arrive by: the Worker its sender
    reaches routes each one with a path, and HQ's own host jobs tell the rest."""

    if not spec.path:
        return InboundSource.HOST
    return InboundSource.LOCAL if spec.sender == Sender.HOST else InboundSource.WORKER


@dataclass(frozen=True, slots=True)
class Taken:
    """Events one provider's declaration takes that make the same readings due."""

    provider: str
    source: InboundSource
    # Its channel's standing now.
    heard: WorkerState
    # The events, each in its declaration's words.
    said: tuple[str, ...]
    reads: tuple[str, ...]
    # Those of ``reads`` the declaration keeps current while its channel is heard.
    kept: tuple[str, ...]


def taken() -> tuple[Taken, ...]:
    """Every event an admitted provider's declaration takes of a tool the
    install has, its events gathered by the readings they make due, in the
    order each declares them."""

    heard = {source: channel_standing(source).state for source in InboundSource}
    found: list[Taken] = []
    for provider, spec in INBOUND.items():
        alike: dict[tuple[str, ...], list[str]] = {}
        for event, reads in spec.events.items():
            alike.setdefault(reads, []).append(event)
        if spec.logout_path:
            # A sign-out ends sessions, and makes nothing due.
            alike.setdefault((), []).append(LOGOUT_ARRIVAL)
        source = arrives_by(spec)
        found += (
            Taken(
                provider,
                source,
                heard[source],
                tuple(map(spec.said, events)),
                reads,
                tuple(k for k in reads if k in spec.complete),
            )
            for reads, events in alike.items()
            if here(filter(observed, reads))
        )
    return tuple(found)


# A route is refusing when every request it answered in the last hour was
# refused for its signature or token, at least this many of them: what a
# rotated secret does to a provider's deliveries or the listener's retries,
# where a stray unsigned request makes one.
REFUSING_AT = 3
# The status the Worker answers a request whose signature or token does not
# match the secret it holds.
UNSIGNED = 401


@dataclass(frozen=True, slots=True)
class RouteAnswers:
    """How the events Worker answered one of its routes over the last day."""

    path: str
    label: str
    # The route's sender, in a sentence, and what of its request the Worker
    # checks against the Worker secret ``secret``.
    named: str
    proof: str
    secret: str
    accepted: int = 0
    # Those refused whose signature or token did not match, and the rest by
    # the status each was answered with.
    unsigned: int = 0
    otherwise: tuple[tuple[int, int], ...] = ()
    accepted_last_hour: int = 0
    unsigned_last_hour: int = 0

    @property
    def refused(self) -> int:
        return self.unsigned + sum(count for _status, count in self.otherwise)

    @property
    def refusing(self) -> bool:
        return self.unsigned_last_hour >= REFUSING_AT and not self.accepted_last_hour

    @property
    def said(self) -> Answer:
        """Its accepted count over its refused one, the refused leading while
        it is refusing, and what each refusal was for in its panel."""

        accepted, refused = f"{self.accepted:,} accepted", f"{self.refused:,} refused"
        why = (
            *((f"{self.unsigned:,} not matching {self.secret}",) if self.unsigned else ()),
            *(f"{count:,} answered {status}" for status, count in self.otherwise),
        )
        if self.refusing:
            return Answer(Phrase(refused, Tone.ATTENTION), (accepted,), each=why)
        return Answer(accepted, (refused,) if self.refused else (), each=why)


@dataclass(frozen=True, slots=True)
class EventsWorker:
    """The events Worker as Cloudflare runs it, its row of the
    ``cloudflare.worker`` reading (``workers``), with how it answered each
    route over the last day, none where the reading holds none."""

    standing: Standing
    record: WorkerRecord | None = None
    routes: tuple[RouteAnswers, ...] | None = None
    # The workflow run of production's last deploy, whose last job deploys
    # this Worker from the release it put live (``releases.deploy_run``).
    release_run: WorkflowRunRecord | None = None

    @property
    def read_due(self) -> datetime | None:
        """When the release's run ended, where this reading was taken before
        it, so it cannot hold the version that run deployed: a pass reads it
        again as though asked then (``sweep_verdict``)."""

        run = self.release_run
        if run is None or run.status != "completed" or run.updated_at is None:
            return None
        read = self.standing.sight.observed_at
        return run.updated_at if read is None or read < run.updated_at else None

    @property
    def deploying(self) -> bool:
        """Whether the release's run may still change what this reading holds:
        it is running, ended since the reading, or could not be read."""

        run = self.release_run
        if run is None:
            return not reads_whole((REPOSITORY_KIND, WORKFLOW_RUN_KIND))
        return run.status != "completed" or self.read_due is not None

    @property
    def connection_ref(self) -> str:
        return self.record.connection_ref if self.record else ""

    @property
    def deployed_at(self) -> datetime | None:
        return workers.deployed_at(self.record)

    @property
    def versions(self) -> Sequence[tuple[int | None, str]]:
        """(number, tag) of each version the deployment serves."""

        return workers.versions(self.record)

    @property
    def facts(self) -> tuple[Fact, ...]:
        """What every page says of a Worker, said of this one: whether its
        deployment carries the routes HQ generates after its version, how it
        answered each route over the last day, then how its reading stands."""

        standing, partial = self.standing, self.standing.state == PARTIAL
        first, *rest = workers.facts(self.record) if self.record else (None,)
        routed = Phrase("Out of date", Tone.ATTENTION) if self.behind else Phrase("Up to date", Tone.GOOD)
        taken = standing.age.observed_at
        why = (Cell(capfirst(line), muted=True, tip=cause) for line, cause in standing.sight.why)
        return (
            *((first,) if first else ()),
            *((Fact("Routes", routed),) if self.versions else ()),
            *rest,
            *(Fact(f"{route.label}, 24 h", route.said) for route in self.routes or ()),
            Fact(
                "Reading",
                Cell.reading(reading=standing.age, at=taken)
                if standing.read and not partial
                else Phrase(standing.label, standing.tone),
                (last_read(taken) if partial and taken is not None else None, *why),
            ),
        )

    @property
    def behind(self) -> bool:
        """Whether a version it serves was deployed from other routes or
        configuration than HQ generates: tagged otherwise, or not at all."""

        tags = {tag for _number, tag in self.versions}
        return bool(tags) and ("" in tags or tags != {inbound_worker.deploy_tag()})


@projected
def events_worker() -> EventsWorker:
    """The events Worker, by the name its configuration gives it."""

    row = stored_snapshot(WORKER_KIND)
    spec = OBSERVATIONS[WORKER_KIND]
    found = standing(WORKER_KIND, row, label=spec.label, permissions=tuple(spec.requires))
    record = workers.named(str(inbound_worker.SETTINGS["name"]))
    answers = record.answers if record else None
    return EventsWorker(
        standing=found,
        record=record,
        routes=None if answers is None else _routes([answer.model_dump() for answer in answers]),
        release_run=releases.deploy_run(),
    )


def _routes(answers: list[dict[str, Any]]) -> tuple[RouteAnswers, ...]:
    """Each route the Worker serves now, with its answers counted by status."""

    declared = [
        (spec.path, label, label, spec.scheme.proof, spec.secret_binding)
        for provider, spec in INBOUND.items()
        if spec.scheme and spec.sender == Sender.REMOTE
        for label in (provider_label(provider),)
    ]
    listener = (capfirst(LISTENER_NAMED), f"the {LISTENER_NAMED}", "token", inbound_worker.SOCKET_TOKEN)
    declared.append((inbound_worker.SOCKET_PATH, *listener))
    found = []
    for path, label, named, proof, secret in declared:
        mine = [answer for answer in answers if answer.get("route") == path]
        accepted = [answer for answer in mine if answer["status"] < 400]
        unsigned = [answer for answer in mine if answer["status"] == UNSIGNED]
        otherwise = Counter[int]()
        for answer in mine:
            if answer["status"] >= 400 and answer["status"] != UNSIGNED:
                otherwise[answer["status"]] += answer["requests"]
        found.append(
            RouteAnswers(
                path=path,
                label=label,
                named=named,
                proof=proof,
                secret=secret,
                accepted=sum(answer["requests"] for answer in accepted),
                unsigned=sum(answer["requests"] for answer in unsigned),
                otherwise=tuple(sorted(otherwise.items())),
                accepted_last_hour=sum(answer["last_hour"] for answer in accepted),
                unsigned_last_hour=sum(answer["last_hour"] for answer in unsigned),
            )
        )
    return tuple(found)


@dataclass(frozen=True, slots=True)
class Told:
    """What one event's body said of what it is about, and when it says so:
    the partial of its record, and each value as the Worker forwarded it."""

    about: str
    said_at: datetime
    fact: ObservationRecord
    said: Mapping[str, str]


def told(provider: str, read_at: Mapping[str, datetime]) -> dict[str, dict[str, tuple[Told, ...]]]:
    """The facts ``provider``'s events said of each subject after its reading
    was read at ``read_at``, by subject and then by what each is about, in the
    order they were said, in one query however many subjects: what a page
    shows as told until that subject is read again. A body replayed later is
    ordered where it was said, so it never stands over a newer fact, and one
    said before the read is gone. One that only names what to read again has
    nothing to lay."""

    if not read_at:
        return {}
    since = reduce(operator.or_, (Q(subject=subject, said_at__gt=at) for subject, at in read_at.items()))
    # Read apart from the events, so an event that tells nothing leaves what was told standing.
    facts = InboundFact.objects.filter(since, provider=provider)
    found: dict[str, dict[str, list[Told]]] = {}
    for each in facts.order_by("said_at", "pk"):
        if (fact := told_fact(each)) is not None and fact.model_fields_set:
            told = Told(each.about, each.said_at, fact, each.fact)
            found.setdefault(each.subject, {}).setdefault(each.about, []).append(told)
    return {subject: {about: tuple(facts) for about, facts in said.items()} for subject, said in found.items()}


def told_of(provider: str, event: str, read_at: Mapping[str, datetime | None]) -> dict[str, set[str]]:
    """What each of ``provider``'s ``event`` arrivals since its subject's read
    at ``read_at`` was about, by subject, "" for one that named nothing:
    what a read of each subject takes afresh. HQ's own clock orders them,
    since what moved is what arrived after the read began, whenever its
    sender says it was said."""

    never = datetime.min.replace(tzinfo=UTC)
    since = {subject: at or never for subject, at in read_at.items()}
    # Cut at the oldest read, one range of the index for each subject: with a
    # bound of each subject's own, SQLite scans every event of the provider.
    oldest = min(since.values(), default=never)
    events = InboundEvent.objects.filter(
        provider=provider, subject__in=since, applied_at__gt=oldest, event__startswith=event
    )
    found: dict[str, set[str]] = {}
    for subject, name, about, applied_at in events.values_list("subject", "event", "said__about", "applied_at"):
        # Stored with its action after a dot.
        if name.partition(".")[0] == event and applied_at > since[subject]:
            found.setdefault(subject, set()).add(about or "")
    return found
