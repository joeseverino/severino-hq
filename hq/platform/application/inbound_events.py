"""What HQ knows of the events it was told of and the ones it takes: each
channel's standing, and what each declared event makes due.

The reading side of ``inbound``, which alone writes them, so a page or a
finding reads here without being able to say an event happened.
"""

import operator
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import reduce
from typing import TYPE_CHECKING, Annotated, Any, Final, NotRequired, TypedDict

from django.db.models import Q
from django.utils import timezone
from pydantic import BaseModel, Field, WithJsonSchema, with_config

from hq.domains.control_plane.bridge_names import Enumeration
from hq.domains.control_plane.inbound_spec import FACT_VALUES
from hq.domains.control_plane.models import InboundEvent, InboundFact, InboundOutcome, InboundSource, told_fact
from hq.domains.control_plane.observations.cloudflare import WORKER_KIND, WorkerRecord
from hq.domains.control_plane.secret_shapes import VERIFIED_TOKEN
from hq.platform.application.json_schemas import MESSAGE
lazy from hq.domains.control_plane import inbound_worker
lazy from hq.domains.control_plane.inbound_spec import LOGOUT_ARRIVAL, InboundSpec, Sender
lazy from hq.domains.control_plane.observations import OBSERVATIONS, stored_record
lazy from hq.domains.control_plane.observations.github import (
    DELIVERIES_KEPT_FOR,
    PROVIDER as GITHUB,
    WEBHOOK,
    WEBHOOK_KIND,
    Delivery,
    WebhookRecord,
)
lazy from hq.domains.control_plane.provider_adapters import INBOUND

from . import workers
from .answer_clock import reached
from .card_items import Answer, Kpi
from .entity_links import provider_label
from .labels import capfirst
from .projection import read_once
from .record_errors import worded
from .tone import Phrase, Tone
lazy from .cadence import WorkerStanding, WorkerState, ask, heard
lazy from .connections.credential_sight import standing
lazy from .connections.setup import docs_url
lazy from .facts import stored_snapshot
lazy from .moments import moment
lazy from .sweep_verdict import read_in_full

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
            dict[Annotated[str, Field(max_length=64)], Annotated[str, Field(max_length=512)]],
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


def unheard(source: InboundSource) -> WorkerState:
    """What a channel never heard from is: the listener is not set up, while
    HQ's host jobs are always there and have had nothing to say."""

    return WorkerState.UNHEARD if source == InboundSource.HOST else WorkerState.NOT_CONFIGURED


# Where setting up each listener and the Worker it hears is written down.
_SET_UP = {InboundSource.WORKER: "12-hear-providers-events", InboundSource.LOCAL: "senders-on-this-host"}


def setup_guide(source: InboundSource, standing: WorkerStanding) -> str:
    """Where setting up ``source``'s listener and the Worker it hears is
    written down, for a channel not set up; "" for any other."""

    if standing.state is not WorkerState.NOT_CONFIGURED or source not in _SET_UP:
        return ""
    return docs_url("Install.md", _SET_UP[source])


def channel(source: InboundSource) -> str:
    """What ``source``'s heartbeat is noted as (``readings.note``)."""

    return f"inbound-{source}"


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


def kept_by_events(kind: str) -> bool:
    """Whether a declaration's events keep ``kind`` current while their channel is heard."""

    return any(kind in spec.complete for spec in INBOUND.values())


def covers(kind: str) -> bool:
    """Whether events keep ``kind`` current now: a declaration is complete
    for it, its channel was heard lately, and no delivery its provider logged
    and HQ never stored would have made it due since it was last read in
    full (``uncovers``). A channel gone silent, or never heard,
    covers nothing, so its readings are swept as before."""

    for spec in INBOUND.values():
        if kind in spec.complete:
            standing = channel_standing(arrives_by(spec))
            if standing.known and not standing.silent and not uncovers(kind):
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


def told_since(kind: str, since: datetime) -> bool:
    """Whether an event HQ took after ``since`` made ``kind`` due: how a kind
    its reconcile reads, which no sweep answers an ask of, is read again."""

    providers = [provider for provider, spec in INBOUND.items() if any(kind in kinds for kinds in spec.events.values())]
    if not providers:
        return False
    told = InboundEvent.objects.filter(provider__in=providers, outcome=InboundOutcome.APPLIED, applied_at__gt=since)
    return any(kind in reads for reads in told.values_list("reads", flat=True))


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
    """Every event an admitted provider's declaration takes, its events
    gathered by the readings they make due, in the order each declares them."""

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
    refused: int = 0
    # Of those refused, the ones whose signature or token did not match.
    unsigned: int = 0
    accepted_last_hour: int = 0
    unsigned_last_hour: int = 0

    @property
    def refusing(self) -> bool:
        return self.unsigned_last_hour >= REFUSING_AT and not self.accepted_last_hour

    @property
    def said(self) -> Answer:
        """Its count over what was refused and for what, led by the refusals
        while it is refusing."""

        unsigned = f"{self.unsigned} not matching {self.secret}" if self.unsigned else ""
        return Answer.of(
            f"{self.accepted} accepted",
            Phrase(unsigned, Tone.ATTENTION if self.refusing else ""),
            f"{self.refused} refused",
        )


@dataclass(frozen=True, slots=True)
class EventsWorker:
    """The events Worker as Cloudflare runs it, its row of the
    ``cloudflare.worker`` reading (``workers``), with how it answered each
    route over the last day, none where the reading holds none."""

    standing: Standing
    record: WorkerRecord | None = None
    routes: tuple[RouteAnswers, ...] | None = None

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
    def facts(self) -> tuple[Kpi, ...]:
        """What every page says of a Worker, said of this one."""

        return workers.facts(self.record) if self.record else ()

    @property
    def behind(self) -> bool:
        """Whether a version it serves was deployed from other routes or
        configuration than HQ generates: tagged otherwise, or not at all."""

        tags = {tag for _number, tag in self.versions}
        return bool(tags) and ("" in tags or tags != {inbound_worker.deploy_tag()})


def events_worker() -> EventsWorker:
    """The events Worker, by the name its configuration gives it."""

    return read_once("inbound_events.worker", _events_worker)


def _events_worker() -> EventsWorker:
    row = stored_snapshot(WORKER_KIND)
    spec = OBSERVATIONS[WORKER_KIND]
    found = standing(WORKER_KIND, row, label=spec.label, permissions=tuple(spec.requires))
    record = workers.named(inbound_worker.SETTINGS["name"])
    answers = record.answers if record else None
    return EventsWorker(
        standing=found,
        record=record,
        routes=None if answers is None else _routes([answer.model_dump() for answer in answers]),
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
        found.append(
            RouteAnswers(
                path=path,
                label=label,
                named=named,
                proof=proof,
                secret=secret,
                accepted=sum(answer["requests"] for answer in accepted),
                refused=sum(answer["requests"] for answer in mine if answer["status"] >= 400),
                unsigned=sum(answer["requests"] for answer in unsigned),
                accepted_last_hour=sum(answer["last_hour"] for answer in accepted),
                unsigned_last_hour=sum(answer["last_hour"] for answer in unsigned),
            )
        )
    return tuple(found)


@dataclass(frozen=True, slots=True)
class Told:
    """What one event's body said of what it is about, and when it says so."""

    said_at: datetime
    fact: BaseModel


def told(provider: str, read_at: Mapping[str, datetime | None]) -> dict[str, dict[str, tuple[Told, ...]]]:
    """The facts ``provider``'s events said of each subject after its reading
    was read at ``read_at``, by subject and then by what each is about, in the
    order they were said, in one query however many subjects: what a page
    shows as told until that subject is read again. A body replayed later is
    ordered where it was said, so it never stands over a newer fact, and one
    said before the read is gone."""

    if not read_at:
        return {}
    since = reduce(
        operator.or_,
        (Q(subject=subject) if at is None else Q(subject=subject, said_at__gt=at) for subject, at in read_at.items()),
    )
    # Read apart from the events, so an event that tells nothing leaves what was told standing.
    facts = InboundFact.objects.filter(since, provider=provider)
    found: dict[str, dict[str, list[Told]]] = {}
    for each in facts.order_by("said_at", "pk"):
        if (fact := told_fact(each)) is not None:
            found.setdefault(each.subject, {}).setdefault(each.about, []).append(Told(each.said_at, fact))
    return {subject: {about: tuple(facts) for about, facts in said.items()} for subject, said in found.items()}


def told_of(provider: str, event: str, read_at: Mapping[str, datetime | None]) -> dict[str, set[str]]:
    """What each of ``provider``'s ``event`` arrivals since its subject's read
    at ``read_at`` was about, by subject, "" for one that named nothing:
    what a read of each subject takes afresh. HQ's own clock orders them,
    since what moved is what arrived after the read began, whenever its
    sender says it was said."""

    events = InboundEvent.objects.filter(provider=provider, subject__in=read_at, event__startswith=event)
    found: dict[str, set[str]] = {}
    for subject, name, about, applied_at in events.values_list("subject", "event", "said__about", "applied_at"):
        # Stored with its action after a dot.
        if name.partition(".")[0] != event:
            continue
        if (since := read_at[subject]) is None or applied_at > since:
            found.setdefault(subject, set()).add(about or "")
    return found


# Webhook deliveries GitHub logged that HQ never stored, and their recovery.
#
# GitHub's answer to a missed delivery is its own delivery log: list
# ``GET /app/hook/deliveries`` and redeliver with
# ``POST /app/hook/deliveries/{delivery_id}/attempts``, both under the App's
# JWT. HQ holds each attempt's guid against the events it stored
# (``InboundEvent.delivery_id``, which ``X-GitHub-Delivery`` fills), so an
# attempt GitHub logged as answered that never reached the store is missed too,
# not only one that failed. As an informer resyncs on a gap in its watch, a
# missed delivery makes the readings its event would have made due, and while
# it stands events keep none of them current (``covers``). The
# controller redelivers each one, up to ``ATTEMPTS`` in all; one still missed
# after them is the ``github-webhook`` finding's.
#
# Security: a redelivery is GitHub's own resend of the delivery it logged,
# signed with the webhook's secret as the first was, so the Worker checks it as
# it checks any request and stores it once, by its guid. HQ names only the id
# GitHub's log gave an attempt, and the App's key that signs the request stays
# in the controller.

# The most attempts at one event HQ has GitHub make: the first and two
# redeliveries, each of which GitHub logs beside it.
ATTEMPTS = 3


@dataclass(frozen=True, slots=True)
class Missed:
    """One event GitHub logged delivering that HQ stored no event of, with
    every attempt at it the log holds, newest first."""

    attempts: tuple[Delivery, ...]

    @property
    def newest(self) -> Delivery:
        return self.attempts[0]

    @property
    def exhausted(self) -> bool:
        """Whether HQ has had GitHub make every attempt it asks for."""

        return len(self.attempts) >= ATTEMPTS


def _held(guids: Iterable[str]) -> set[str]:
    """Those of ``guids`` HQ stored an event of."""

    return set(
        InboundEvent.objects.filter(provider=GITHUB, delivery_id__in=set(guids)).values_list("delivery_id", flat=True)
    )


def _newest_first(attempt: Mapping[str, Any]) -> tuple[datetime, int]:
    return moment(attempt.get("delivered_at")) or datetime.min.replace(tzinfo=UTC), int(attempt.get("id") or 0)


def unsettled(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Those of ``attempts`` whose event HQ stored none of, within the days
    GitHub keeps them, newest first."""

    since = timezone.now() - DELIVERIES_KEPT_FOR
    kept = [each for each in attempts if (at := moment(each.get("delivered_at"))) is None or at > since]
    held = _held(str(each.get("guid", "")) for each in kept)
    return sorted((each for each in kept if each.get("guid") not in held), key=_newest_first, reverse=True)


def _webhook_records() -> list[WebhookRecord]:
    stored = stored_snapshot(WEBHOOK_KIND)
    held, _refused = WEBHOOK.clean(stored.records if stored else ())
    return [stored_record(WEBHOOK_KIND, record, WebhookRecord) for record in held]


def _gone(attempt: Delivery) -> bool:
    """Whether an attempt can no longer reach HQ: it failed, or it was
    answered long enough ago that a listener heard lately would have passed
    it on, since the Worker's hub keeps an event for a listener that comes
    back."""

    at = attempt.delivered_at
    return not attempt.answered or at is None or reached(at + SILENT_AFTER)


def _missed() -> tuple[Missed, ...]:
    events: dict[str, list[Delivery]] = {}
    for record in _webhook_records():
        for attempt in record.deliveries:
            events.setdefault(attempt.guid, []).append(attempt)
    return tuple(Missed(tuple(attempts)) for attempts in events.values() if _gone(attempts[0]))


def missed() -> tuple[Missed, ...]:
    """Each event GitHub logged that cannot reach HQ now and HQ had stored
    none of when it last read the log, newest first: one stored since is
    settled by the next read, which every event the App sends asks for."""

    return read_once("missed-deliveries", _missed)


def _missed_kinds(each: Missed) -> tuple[str, ...]:
    """The readings a missed event would have made due."""

    spec = INBOUND[GITHUB]
    return spec.events.get(spec.declared(each.newest.name), ())


def uncovers(kind: str) -> bool:
    """Whether an event missed since a pass last read ``kind`` in full would
    have made it due: until such a read, events do not keep it current."""

    whole = read_in_full(kind)
    return any(
        kind in _missed_kinds(each) and (whole is None or (at := each.attempts[-1].delivered_at) is None or at > whole)
        for each in missed()
    )


def ask_uncovered() -> None:
    """Ask for each reading a missed event would have made due that no pass
    has read in full since, as its delivery would have."""

    if due := sorted({kind for each in missed() for kind in _missed_kinds(each) if uncovers(kind)}):
        ask(reads=due)


@MESSAGE
class GitHubWebhookPlan(TypedDict):
    """What the App's webhook reading reads and asks of GitHub: the delivery log back to ``since``, the newest attempt
    HQ holds, or all of it where HQ holds none; and a redelivery of each attempt ``redeliver`` names, the newest of an
    event GitHub logged that HQ stored none of.
    """

    since: str
    redeliver: list[int]


def webhook_plan() -> GitHubWebhookPlan:
    """Where the webhook's next read stops, and what it redelivers."""

    newest = [
        record.newest.delivered_at for record in _webhook_records() if record.newest and record.newest.delivered_at
    ]
    return {
        "since": max(newest).isoformat() if newest else "",
        "redeliver": [each.newest.id for each in missed() if not each.exhausted],
    }
