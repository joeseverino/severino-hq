"""The one door by which HQ is told something happened outside it.

Every source reports through ``apply_events``, over the bridge's ``events``
action: the listener on the Worker's socket, and HQ's host's own events. Each
event is stored once per delivery and makes due the readings its provider's
``INBOUND`` declaration names, through ``cadence.ask``, so a push is read in
seconds rather than at the next sweep.

Security: an event carries no truth, only names and, where its declaration
gives one, a fact: the text at the declaration's pointers into its signed
body, never the body. HQ never acts on what it claims; it asks for readings
it would take anyway and reads them with its own credentials. A fact changes
no reading, operation, approval or gate: a page shows it as told until its
subject's next read, ordered by the time its body states, so a body replayed
later stands where it was said and is gone once that subject is read again.
One event acts, and only takes away: a person's own revocation on GitHub
of HQ's access ends the grant HQ holds (``linked_accounts.access_revoked``),
which connecting again gives back.
A forged event costs one read, coalesced with any already asked, and a told
state until it; a delivery repeated under its own ID is the stored event
and asks nothing, but GitHub signs the body alone, so its delivery ID is
outside the signature and a captured body sent again under a new one is a new
event, bounded by that same coalesced read; an event no declaration names is
recorded as ignored and asks nothing; one whose subject, as HQ last read it,
holds all it can change (``InboundSpec.settled``) is stored and asks
nothing, and so is a container's while a run changes HQ's machine, whose end
asks (``automation_runs.read_moved``); one whose reads would each find nothing
of its subject (``OutboundWork.reads_due``) is not stored at all; a
reconnect asks every reading its source carries, bounded by the reconnect's
own backoff and ``ask``'s one request per kind; a provider no declaration
names, or a batch outside the contract's ``InboundBatch``, is refused whole. Only the bridge's action, which
serves the controller's account alone on a 0700 socket, may import this, and
the host's jobs to prune what was told (``lint:imports``). The events table is the record of what
was told, kept for the routine window; the reads an event asks are audited
as asks.
"""

from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from pydantic import ValidationError

from hq.domains.control_plane.inbound_spec import LOGOUT_ARRIVAL
from hq.domains.control_plane.models import InboundEvent, InboundFact, InboundOutcome, InboundSource
from hq.domains.control_plane.observations.host import CONTAINER_CHANGED
from hq.platform.core.database import delete_by_rows
lazy from hq.domains.control_plane.provider_adapters import INBOUND

from . import readings
from .inbound_events import InboundArrival, InboundBatch, arrives_by, channel, taken_through
from .moments import moment
lazy from . import outbound_work, sessions
lazy from .automation_verdict import changing_hqs_machine
lazy from .cadence import ask
lazy from .security import Principal

# A channel reports far more often than an age is worded.
_NOTED_EVERY = timedelta(minutes=1)


def _carried(source: InboundSource) -> list[str]:
    """Every reading the events ``source`` carries make due: what a gap in its
    channel may have missed."""

    return [
        kind
        for spec in INBOUND.values()
        if arrives_by(spec) == source
        for kinds in spec.events.values()
        for kind in kinds
    ]


@transaction.atomic
def apply_events(batch: InboundBatch, *, principal: Principal) -> dict[str, Any]:
    """Store each new event in ``batch``, and ask once
    for every reading they make due, of what each names; how many were
    applied, repeated and ignored, and the kinds asked. A logout it carries
    is acted on as ``principal``'s, the controller's that reported it.

    One with no events says its
    source is listening and nothing happened. One that says its source
    reconnected asks every reading that source's events make due, since its
    log no longer holds what it missed.
    """

    source = batch["source"]
    # In the transaction that stores the events, so HQ never says it took one it did not.
    readings.note(channel(source), every=_NOTED_EVERY, holds=taken_through(batch))
    # The kinds asked of each subject; "" is all of each kind.
    asked: dict[str, dict[str, None]] = {}
    if batch.get("reconnected"):
        asked[""] = dict.fromkeys(_carried(source))
    arrivals = batch["events"]
    stored = set(
        InboundEvent.objects.filter(delivery_id__in={arrived["delivery_id"] for arrived in arrivals}).values_list(
            "provider", "delivery_id"
        )
    )
    new: dict[tuple[str, str], InboundEvent] = {}
    facts: dict[tuple[str, str], dict[str, Any]] = {}
    unwanted = 0
    # What a container's event asks while a run changes HQ's machine, that run's end asks.
    held = CONTAINER_CHANGED if source == InboundSource.HOST and changing_hqs_machine() else None
    for arrived in arrivals:
        delivery = (arrived["provider"], arrived["delivery_id"])
        if delivery in stored or delivery in new:
            continue
        told = _told(arrived)
        spec, subject = INBOUND[arrived["provider"]], arrived.get("subject", "")
        if spec.logout_path and arrived["event"] == LOGOUT_ARRIVAL:
            # Its token is its only credential, verified here as HQ's logout
            # view verifies one; who it names is its subject once it is.
            logout = sessions.end_sessions(arrived.get("token", ""), principal=principal)
            subject, applied = logout.subject, logout.ended is sessions.Ended.ENDED
            kinds: tuple[str, ...] = ()
        else:
            declared = spec.reads(arrived["event"], subject, told.get("fact"))
            settled = spec.settles(arrived["event"], subject)
            kinds = () if settled else outbound_work.wanted(declared, subject)
            # One whose every read would find nothing, and that tells nothing, has no reader.
            if declared and not kinds and not told and not settled:
                unwanted += 1
                continue
            applied = bool(kinds or told or settled)
        new[delivery] = InboundEvent(
            provider=arrived["provider"],
            event=arrived["event"],
            subject=subject,
            delivery_id=arrived["delivery_id"],
            source=source,
            received_at=moment(arrived["received_at"]) or timezone.now(),
            outcome=InboundOutcome.APPLIED if applied else InboundOutcome.IGNORED,
            reads=list(kinds),
        )
        if told:
            facts[delivery] = told
            if starts := spec.starts.get(spec.declared(arrived["event"])):
                starts(subject, told["about"], told["fact"], told["said_at"])
        if spec.events.get(spec.declared(arrived["event"])) != held:
            asked.setdefault(new[delivery].subject, {}).update(dict.fromkeys(kinds))
    # One statement for the batch; a delivery stored meanwhile by another
    # batch is the one event, as the constraint says.
    InboundEvent.objects.bulk_create(new.values(), ignore_conflicts=True)
    _tell(new, facts)
    counts = {
        "applied": sum(event.outcome == InboundOutcome.APPLIED for event in new.values()),
        "repeated": len(arrivals) - len(new) - unwanted,
        "unwanted": unwanted,
        "ignored": sum(event.outcome == InboundOutcome.IGNORED for event in new.values()),
    }
    for subject, named in asked.items():
        if named:
            ask(reads=named, subject=subject, told=True)
    return {"ok": True, **counts, "asked": list(dict.fromkeys(kind for kinds in asked.values() for kind in kinds))}


def _tell(new: dict[tuple[str, str], InboundEvent], facts: dict[tuple[str, str], dict[str, Any]]) -> None:
    """Store each fact beside the event that holds it."""

    if not facts:
        return
    # Stored ignoring conflicts, so each event's id is read back.
    stored = InboundEvent.objects.filter(delivery_id__in={delivery for _, delivery in facts})
    told = []
    for provider, delivery, pk in stored.values_list("provider", "delivery_id", "pk"):
        if (event := new.get((provider, delivery))) is not None and (fact := facts.get((provider, delivery))):
            event.pk = pk
            told.append(event.told(**fact))
    InboundFact.objects.bulk_create(told, ignore_conflicts=True)


def _told(arrived: InboundArrival) -> dict[str, Any]:
    """The fact ``arrived`` holds, as ``InboundFact`` stores it: one its
    declaration reads, said at a time its body states; else none,
    and the event is only its names."""

    spec = INBOUND[arrived["provider"]]
    declared = spec.facts.get(spec.declared(arrived["event"]))
    said_at = moment(arrived.get("said_at", "") if declared and declared.said_at else arrived["received_at"])
    if not declared or not arrived.get("fact") or not arrived.get("about", "").strip() or said_at is None:
        return {}
    try:
        declared.told(arrived["fact"], arrived["about"])
    except ValidationError:
        return {}
    return {"about": arrived["about"], "said_at": said_at, "fact": arrived["fact"]}


def prune_events(_progress: Any = None) -> dict[str, Any]:
    """Delete the events past the routine window: each did its work as it
    arrived, and the readings it asked for hold what changed."""

    days = int(settings.SEVERINO_AUDIT_ROUTINE_DAYS)
    # Django's total counts each event's fact deleted with it.
    deleted = delete_by_rows(InboundEvent.objects.filter(applied_at__lt=timezone.now() - timedelta(days=days)))
    return {"deleted": deleted[InboundEvent._meta.label], "days": days}
