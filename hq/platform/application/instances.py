"""Each workflow instance a person pressed or asked in, as the one row Needs
you, the dashboard and an agent read of it: from the first press or ask HQ
filed in it (``Filing``) to its end, then how it ended for ``OUTCOME_SHOWN``.

A finding a domain raises of an instance (``SequenceSpec.row_key``) is its
row, and a held request filed in it is evidence on that row, never a row of
its own; an instance no domain speaks for is drawn from its way.

Which instance a press belongs to is decided here too, the one place every
door asks (``filed_for``), and the work it starts is filed there (``file_in``)."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from django.db.models import Q

from hq.domains.control_plane.models import (
    OPERATION_LAPSE,
    UNENDED,
    ApprovalRequest,
    Filing,
    ManagedResource,
    OperationHost,
    OperationRequest,
    OperationState,
)
from hq.platform.core.lapses import Lapse

from .asks import FAILED, IDLE, QUEUED, Held, Standing
from .derivations import derivation
from .derived_inputs import QUEUE_READS
from .findings.model import Finding, opens
from .labels import dotted, lower_first, say
from .projection import projected, read_once
from .quoted import Quoted
from .record_errors import PolicyError, RecordNotFound
from .routes import reverse
from .security import AGENT_SURFACES, OPERATOR_INTERFACES, internal_principal
from .sequences import Flow, Sequence, SequenceSpec, aimed, declared, named
from .tone import Tone
from .workflow_contracts import ActionLink
lazy from .answer_clock import reached
lazy from .approval_review import ENDS_ON, ends, title
lazy from .approvals import pending
lazy from .derivations import as_of
lazy from .history import asked_by
lazy from .integration_specs import Refused
lazy from .moments import when
lazy from .ui import ended
lazy from .work_runs import standing as work_standing

if TYPE_CHECKING:
    from .doors import Attribution
    from .integration_specs import Named
    from .security import Principal

# How long an instance's row stays once it ended, so how it ended is read
# where it was asked; dismissed sooner like any row that is not a decision.
OUTCOME_SHOWN = timedelta(minutes=15)
# The doors a person, or an agent for one, asks through: work asked there is theirs.
_ASKERS = OPERATOR_INTERFACES | AGENT_SURFACES
# What holding a request means, said by its row.
HELD = "HQ writes nothing until an operator approves or rejects it."


@dataclass(frozen=True, slots=True)
class Instance:
    """One subject's way through one workflow, by the key HQ files its work
    under; no subject once its work moved it on."""

    spec: SequenceSpec[Any]
    key: str
    subject: Any
    sequence: Sequence

    @property
    def name(self) -> str:
        return f"{self.spec.name}:{self.key}"


# Work stays current, on the row of the instance it moves, until it ended that long ago.
_SHOWN = Lapse(tuple((state, "completed_at", OUTCOME_SHOWN) for state in OperationState if state not in UNENDED))


def current_work() -> Any:
    """The work under way or ended within ``OUTCOME_SHOWN``, as a query."""

    every = OperationRequest.objects.all()
    return every.exclude(_SHOWN.q(as_of(_SHOWN, every))).values("pk")


def _ended(sequence: Sequence) -> bool:
    """Whether nothing is left for anyone to move: every step done, or one
    failed that no press of the person's takes on."""

    at = sequence.at
    return at is None or (at.standing.state == FAILED and sequence.next is None)


@projected
def instances() -> dict[str, Instance]:
    """Each instance a person pressed or asked in whose work is open or ended
    within ``OUTCOME_SHOWN``, by its name."""

    current = Q(approval__state=ApprovalRequest.State.PENDING) | Q(operation__in=current_work())
    keys = set(Filing.objects.filter(current).values_list("sequence", "key"))
    asked_by_person = (
        set(
            Filing.objects.filter(sequence__in={name for name, _key in keys}, key__in={key for _name, key in keys})
            .filter(Q(approval__isnull=False) | Q(operation__requested_interface__in=_ASKERS))
            .values_list("sequence", "key")
        )
        & keys
    ) | {(spec.name, key) for spec in declared() if spec.asks for key in unfiled_asks()}
    return {
        instance.name: instance
        for spec in declared()
        for instance in _of(spec, {key for name, key in asked_by_person if name == spec.name})
    }


@projected
def unfiled_asks() -> tuple[str, ...]:
    """Each held request waiting that no workflow files, by its id: one
    written outside ``approvals.hold_for_approval``, listed as the change it
    asks rather than on no row."""

    waiting = ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING, filings__isnull=True)
    return tuple(str(pk) for pk in waiting.values_list("pk", flat=True))


def _of(spec: SequenceSpec[Any], keys: set[str]) -> Iterable[Instance]:
    if not keys:
        return
    # Work filed under each key a change moves (each app of one pull request)
    # is one instance's: the one whose subject stands, else the first.
    standing = {key: found for key in keys if (found := spec.subject_of(key)) is not None}
    seen: set[Any] = set()
    for key in sorted(keys, key=lambda each: (each not in standing, each)):
        work = {each.pk for each in spec.filed().get(key, ())}
        if work and work <= seen:
            continue
        seen |= work
        own, subject = standing.get(key) or (key, None)
        sequence = spec.of(subject, own) if subject is not None else spec.left(key)
        if sequence is None or not sequence.steps:
            continue
        # An instance ends only once its work has: a step read stalled while
        # its work waits or runs says what it waits on, and stays.
        if (
            _open(spec, key)
            or not _ended(sequence)
            or ((at := _end_of(spec, key, sequence)) and not reached(at + OUTCOME_SHOWN))
        ):
            yield Instance(spec, key, subject, sequence)


def _open(spec: SequenceSpec[Any], key: str) -> tuple[OperationRequest, ...]:
    """The work filed under ``key`` that has not ended: waiting its turn, or
    claimed with its lease still held (``OPERATION_LAPSE``). ``current_work``
    selects every instance this keeps, and more, for this to judge."""

    work = spec.filed().get(key, ())
    unended = [each for each in work if each.completed_at is None]
    if not unended:
        return ()
    now = as_of(OPERATION_LAPSE, OperationRequest.objects.filter(pk__in=[each.pk for each in unended]))
    return tuple(each for each in unended if not OPERATION_LAPSE.holds(each, now))


def _end_of(spec: SequenceSpec[Any], key: str, sequence: Sequence) -> datetime | None:
    """When the instance's last work ended, a lapsed lease ending it where
    it ran out, else when its last step stood as it ends."""

    work = spec.filed().get(key, ())
    ends = [each.completed_at or (each.lease_expires_at if each.claimed_at else None) for each in work]
    return max((end for end in ends if end), default=None) or sequence.steps[-1].standing.since


def moving(host: str, keyed: Callable[[str], bool] | None = None) -> tuple[str, ...]:
    """The name of each listed instance (``instances``) whose work acts on
    the machine ``host`` (``OperationHost``), from under way until its outcome
    was shown; of those, where ``keyed`` is given, only one whose work there
    is filed under a key it holds of (an app's update, of all a pull request moves)."""

    on = _moved().get(host, {})
    return tuple(name for name, keys in on.items() if keyed is None or any(keyed(key) for key in keys))


@derivation("instances.moved", reads=QUEUE_READS)
def _moved() -> dict[str, dict[str, tuple[str, ...]]]:
    """Each machine some listed instance's work acts on, by its name: each
    such instance by its name, with the keys that work is filed under,
    derived once per change."""

    work = {name: {each.pk for each in each.spec.filed().get(each.key, ())} for name, each in instances().items()}
    every = set().union(*work.values())
    if not every:
        return {}
    hosts: dict[Any, set[str]] = {}
    for operation, host in OperationHost.objects.filter(operation__in=every).values_list("operation", "host"):
        hosts.setdefault(operation, set()).add(host)
    keys: dict[Any, set[str]] = {}
    for operation, key in Filing.objects.filter(operation__in=hosts).values_list("operation", "key"):
        keys.setdefault(operation, set()).add(key)
    moved: dict[str, dict[str, set[str]]] = {}
    for name, filed in work.items():
        for operation in filed & hosts.keys():
            for host in hosts[operation]:
                moved.setdefault(host, {}).setdefault(name, set()).update(keys.get(operation, ()))
    return {host: {name: tuple(sorted(found)) for name, found in each.items()} for host, each in moved.items()}


def way(name: str) -> Sequence | None:
    """The way of the instance ``<workflow>:<key>`` names, listed or not; None where its subject is gone."""

    workflow, _, key = name.partition(":")
    found = spec.subject_of(key) if (spec := named(workflow)) is not None else None
    return spec.of(found[1], found[0]) if spec is not None and found is not None else None


@dataclass(frozen=True, slots=True)
class Evidence:
    """What a row carries of the instance it is the row of: its name, ""
    for none; each held request waiting in it, by id; the work moving it
    while under way, and the step that work stands at, which it leads with."""

    instance: str = ""
    asked: tuple[str, ...] = ()
    under_way: Standing | None = None
    lead: ActionLink | None = None


def evidence(finding: Finding) -> Evidence:
    """What ``finding``'s row carries of the instance it is the row of."""

    if named(finding.rule) is not None:
        name = f"{finding.rule}:{finding.subject}"
        return Evidence(name, held_in().get(name, ()), finding.under_way)
    names = names_of(finding)
    held = held_in()
    name = next(iter(names), "")
    lines = each.spec.lines(each.sequence) if (each := instances().get(name)) is not None else None
    waits = lines.step if lines is not None and lines.under_way else None
    return Evidence(
        name,
        tuple(dict.fromkeys(pk for name in names for pk in held.get(name, ()))),
        finding.under_way or (lines.under_way if lines is not None else None),
        opens(f"Open {lower_first(waits.title)}", waits.standing.url) if waits and waits.standing.url else None,
    )


def filed_in(work: OperationRequest | ApprovalRequest) -> str | None:
    """The workflow instance ``work`` was filed in first, as ``<workflow>:<key>``,
    while its subject stands, so the ``sequences`` read finds it; None for none."""

    for name, key in work.filings.order_by("pk").values_list("sequence", "key"):
        spec = named(name)
        if spec is not None and spec.subject_of(key) is not None:
            return f"{name}:{key}"
    return None


def names_of(finding: Finding) -> tuple[str, ...]:
    """The instance of each workflow ``finding`` is the row of, by name."""

    return tuple(f"{spec.name}:{key}" for spec in declared() if (key := spec.row_key(finding)))


@projected
def held_in() -> Mapping[str, tuple[str, ...]]:
    """The held requests still waiting for a person, by the id of each, under
    each instance they were filed in as they were asked."""

    held = pending(principal=internal_principal("action-queue"), limit=None)
    found: dict[str, list[str]] = {}
    for name, key, pk in Filing.objects.filter(approval__in=held).values_list("sequence", "key", "approval"):
        found.setdefault(f"{name}:{key}", []).append(str(pk))
    filed = {pk for ids in found.values() for pk in ids}
    unfiled = [str(each.pk) for each in held if str(each.pk) not in filed]
    found |= {f"{spec.name}:{pk}": [pk] for spec in declared() if spec.asks for pk in unfiled}
    return {name: tuple(ids) for name, ids in found.items()}


def row(instance: Instance) -> Finding | None:
    """The row ``instance`` is drawn as: its workflow's own while it declares
    one (``SequenceSpec.draws``), else its way's, by the step it stands at."""

    spec, sequence = instance.spec, instance.sequence
    if spec.draws is not None and instance.subject is not None and (drawn := spec.draws(instance.subject)):
        return drawn
    if (lines := spec.lines(sequence)) is None:
        return None
    at = lines.step
    newest = next(iter(spec.filed().get(instance.key, ())), None)
    who = asked_by(OperationRequest, (newest,)).get(str(newest.pk)) if newest is not None else None
    # Work a person approved was asked for by whoever asked for the held
    # request, which its row named while it waited: the run's own record
    # names the approver as its actor.
    held = ApprovalRequest.objects.filter(pk=who.approval).first() if who is not None and who.approval else None
    asker = asked_by(ApprovalRequest, (held,)).get(str(held.pk)) if held is not None else who
    # Work that waits or runs past its step's stall still moves it: the row waits on it.
    waiting = lines.under_way or next((work_standing(each) for each in _open(spec, instance.key)), None)
    return Finding(
        rule=spec.name,
        subject=instance.key,
        severity=Tone.SERIOUS if lines.failed else Tone.ATTENTION,
        claim=sequence.about,
        gist=_latest(at.standing, who),
        evidence=(*lines.stopped, *lines.facts),
        primary=spec.leads(sequence.key.partition(":")[2], sequence),
        since=at.standing.since,
        under_way=waiting,
        standing=at.standing,
        asked_by=asker.one_who_asked if asker else "",
        says_its_work=True,
    )


def _latest(standing: Standing, who: Attribution | None) -> str:
    """An instance's latest status as one phrase beside its mark, never
    restating it: who approved its work while it waits its turn, else what
    its step says (the task under way, the result stated), or where it failed
    and what that said, once and unclosed, as a cut line is read."""

    if standing.state == QUEUED and who is not None and who.approved_by:
        return say(t"Approved by {Quoted(who.approved_by)}")
    note = standing.note.removesuffix(".")
    told = str(standing.stated).removesuffix(".") if standing.state == FAILED else ""
    return f"{note}: {lower_first(told)}" if note and told else note or told


def asked_row(held: ApprovalRequest, instance: str) -> Finding:
    """A held request's row while it waits for a person, as the row of the
    instance it is filed in: what it asks and where, as long as it waits."""

    ending = ends(held)
    workflow, _, key = instance.partition(":")
    entry = reverse("approvals:request", kwargs={"approval_id": held.id})
    who = asked_by(ApprovalRequest, (held,)).get(str(held.pk))
    return Finding(
        rule=workflow,
        subject=key,
        severity=Tone.ATTENTION,
        claim=title(held),
        why="An agent asked for this change. " + HELD,
        gist=say(t"Asked {when(held.created_at)}"),
        evidence=((ENDS_ON, ending),) if ending else (),
        primary=opens("", entry),
        since=held.created_at,
        held=True,
        standing=Standing(IDLE, since=held.created_at, word=Held.NEEDS_APPROVAL, url=entry),
        asked_by=who.one_who_asked if who else "",
    )


# What a press is refused with when the instance its link names no longer offers it.
STALE_INSTANCE: Final = "This press is no longer offered where it was opened. Start again from that page."
# What a call is refused with that names a workflow instance HQ holds none of.
NO_INSTANCE: Final = "No workflow instance answers to that name. The `sequences` read names each."
# What a press of a workflow whose instances are its offers is refused with where none offers it.
NOT_OFFERED: Final = "No workflow offers this press now."


def file_in(work: OperationRequest | ApprovalRequest, flows: Iterable[Flow]) -> None:
    """File ``work``, an operation or a held request, under each key of each
    of ``flows``, once each; a held request in none, and work a person or an
    agent asked in none, under its own id, as ``SequenceSpec.asks`` says."""

    filed = dict.fromkeys((flow.sequence, key) for flow in flows for key in flow.keys)
    if not filed and (isinstance(work, ApprovalRequest) or work.requested_interface in _ASKERS):
        filed = dict.fromkeys((spec.name, str(work.pk)) for spec in declared() if spec.asks)
    # Work another workflow files is that workflow's alone: the one for work
    # no other takes (``asks``) hands over what its approved request queued.
    asking = {spec.name for spec in declared() if spec.asks}
    if any(sequence not in asking for sequence, _key in filed):
        filed = {each: None for each in filed if each[0] not in asking}
    target = {"operation": work} if isinstance(work, OperationRequest) else {"approval": work}
    Filing.objects.bulk_create(Filing(**target, sequence=sequence, key=key) for sequence, key in filed)


def filed_for(capability: str, call: Named, reader: Principal, instance: str = "") -> tuple[Flow, ...]:
    """The workflow instances a call of ``capability`` that names ``call`` is
    the press of, as ``reader`` sees them: the one ``instance`` names, where a
    link HQ built named one, refused unless it offers that press now; else,
    of each workflow that takes the press, its one instance that offers it,
    and none where several do, so work is never filed under a guess. What an
    asker sends is never read, so no asker files work where HQ offered none."""

    if instance:
        spec, key, aim = _offer(instance, capability, reader)
        if not aimed(aim, call):
            raise PolicyError(STALE_INSTANCE)
        return (spec.flow(key),)
    found: list[Flow] = []
    for spec in declared():
        if spec.presses(capability):
            keys = [key for key, aim in spec.offers(capability, reader).items() if aimed(aim, call)]
            if not keys:
                spec.refuse_under_way(capability, call)
            found.extend((spec.flow(*keys),) if len(keys) == 1 else ())
    return tuple(found)


def opened(instance: str, capability: str, reader: Principal) -> dict[str, Any]:
    """What the form of ``capability``, opened from a link HQ built that names
    ``instance``, opens holding: what that instance knows of its press, so no
    field is empty that the press already knew. Refused where it no longer
    offers that press to ``reader``."""

    _spec, _key, aim = _offer(instance, capability, reader)
    return dict(aim) if isinstance(aim, Mapping) else {}


def _offer(instance: str, capability: str, reader: Principal) -> tuple[SequenceSpec[Any], str, Named]:
    """The workflow, key and press of ``capability`` ``instance`` offers ``reader`` now, else refused."""

    name, _, key = instance.partition(":")
    spec = named(name)
    if spec is None or (spec.offering is None and spec.subject_of(key) is None):
        raise RecordNotFound(NO_INSTANCE)
    aim = spec.offers(capability, reader, key).get(key) if spec.presses(capability) else None
    if aim is None:
        if spec.presses(capability):
            spec.refuse_under_way(capability, None, key)
        raise PolicyError(STALE_INSTANCE)
    return spec, key, aim


def taken_by(capability: str) -> SequenceSpec[Any] | None:
    """The workflow one of whose steps ``capability`` is the press of, whose
    form is opened only from that step; None for a press no step takes."""

    def taken() -> dict[str, SequenceSpec[Any]]:
        return {step.takes: spec for spec in reversed(declared()) for step in spec.steps if step.takes}

    # Asked of every press a page draws: the workflows are read once a projection.
    return read_once("instances.taken_by", taken).get(capability)


def unoffered(capability: str, call: Named, reader: Principal) -> Refused | None:
    """Why a press of ``capability`` naming ``call`` is refused, where a
    workflow's step takes it (``taken_by``) and none of its instances offers
    it ``reader`` now: in the words of the step that takes it, on the instance
    the call names. Every door and every drawing of the press asks this
    (``capabilities.refusal``), so a record's page offers it only where its
    instance does. None where one offers it, no step takes it, or the call
    names no subject of its workflow."""

    spec = taken_by(capability)
    if spec is None:
        return None
    if spec.offering is not None:
        offered = any(aimed(aim, call) for aim in spec.offers(capability, reader).values())
        return None if offered else Refused(NOT_OFFERED, settles=False)
    takes = {step.title for step in spec.steps if step.takes == capability}
    for key, subject in spec.now().items():
        press = spec.press(subject)
        if press is None or press.capability != capability or not aimed(press.target or key, call):
            continue
        way = spec.of(subject, key)
        if way.yours is not None and way.yours.title in takes:
            return None
        step = next((step for step in way.steps if step.title in takes), way.at)
        if step is not None:
            return Refused(ended(dotted(step.said, step.standing.note)), settles=way.under_way)
    # A call naming nothing the workflow holds is its command's to answer (a record not there).
    return None


def record_way(kind: str) -> SequenceSpec[Any] | None:
    """The workflow whose subjects are records of ``kind``, None where none is."""

    return next((spec for spec in declared() if spec.record == kind), None)


def of_record(kind: str, key: str) -> Sequence | None:
    """The way of the record ``key`` names, where a workflow's subjects are records of ``kind``."""

    spec = record_way(kind)
    way = spec.of(subject, key) if spec is not None and (subject := spec.now().get(key)) is not None else None
    # A record whose way passes through no step has none.
    return way if way is not None and way.steps else None


def spoken_for(resource: ManagedResource) -> bool:
    """Whether the record's own faults are its way's to speak of: its way
    explains every one, and stands at a step whose finding it raises."""

    spec = record_way(resource.kind)
    return (
        spec is not None
        and (subject := spec.explaining(resource)) is not None
        and spec.raised(resource.key, subject) is not None
    )
