"""Each workflow instance a person pressed or asked in, as the one row Needs
you, the dashboard and an agent read of it: from the first press or ask HQ
filed in it to its end, then how it ended for ``OUTCOME_SHOWN``.

A finding a domain raises of an instance (``SequenceSpec.row_key``) is its
row, and a held request filed in it is evidence on that row, a row of its own
only where several wait there; an instance no domain speaks for is drawn from its way.

Which instance a press belongs to is decided here too, the one place every
door asks (``filed_for``), and the work it starts is filed there (``file_in``)."""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

from hq.domains.control_plane.models import (
    ApprovalRequest,
    ManagedResource,
    OperationHost,
    OperationRequest,
    WorkflowInstance,
)

from .asks import DONE, FAILED, QUEUED, Standing, waits_for_person
from .derivations import derivation
from .derived_inputs import QUEUE_READS
from .findings.fold import finding_key
from .findings.model import Finding, opens
from .instance_rows import carried, opened as opened_in, over, recent_rows, under_way, way as way_of, work_ended
from .integration_specs import Offer
from .labels import dotted, lower_first, say
from .projection import projected, read_once
from .quoted import Quoted
from .record_errors import PolicyError, RecordNotFound
from .security import AGENT_SURFACES, OPERATOR_INTERFACES, internal_principal
from .sequence_steps import Flow, Sequence
from .sequences import SequenceSpec, declared, named, own_flow
from .tone import Tone
from .workflow_contracts import ActionLink
lazy from .answer_clock import reached
lazy from .approval_review import ENDS_ON, change_said, ends, title
lazy from .finding_flow import carried_as, unread
lazy from .held_answer import held_in
lazy from .history import asked_by
lazy from .integration_specs import Refused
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
    """One listed instance: its workflow, its row and its way."""

    spec: SequenceSpec[Any]
    row: WorkflowInstance
    sequence: Sequence

    @property
    def name(self) -> str:
        return self.row.name

    @property
    def key(self) -> str:
        return self.row.key


@projected
def composer() -> Principal:
    """HQ itself, which composes the one queue every reader's is cut from."""

    return internal_principal("action-queue")


@projected
def instances() -> dict[str, Instance]:
    """Each instance a person or an agent asked in, by its name, while it is
    open and has a step left, then until ``OUTCOME_SHOWN`` after its work ended."""

    asked = [row for row in recent_rows() if row.asked_by]
    # What ended first, and what is open last, so an open instance is the one its name finds.
    asked.sort(key=lambda row: (row.ended_at is None, row.ended_at or row.opened_at))
    return {row.name: found for row in asked if (found := _listed(row)) is not None}


def _listed(row: WorkflowInstance) -> Instance | None:
    spec = named(row.workflow)
    sequence = way_of(spec, row) if spec is not None else None
    if spec is None or sequence is None or not sequence.steps:
        return None
    # A step read stalled while its work waits or runs says what it waits on, and stays.
    if (row.ended_at is None and not over(sequence)) or under_way(row):
        return Instance(spec, row, sequence)
    ended = row.ended_at or work_ended(row, sequence)
    return Instance(spec, row, sequence) if ended and not reached(ended + OUTCOME_SHOWN) else None


def moving(host: str) -> tuple[str, ...]:
    """The name of each listed instance (``instances``) whose work acts on
    the machine ``host`` (``OperationHost``), from under way until its outcome was shown."""

    return _moved().get(host, ())


def acting_on(url: str) -> tuple[str, ...]:
    """The name of each listed instance with work whose subject is the thing at ``url``, as it was opened (``Carried``)."""

    return tuple(
        name
        for name, each in instances().items()
        if each.row.runs and any(place.url == url for place in carried(each.row).on)
    )


@derivation("instances.moved", reads=QUEUE_READS)
def _moved() -> dict[str, tuple[str, ...]]:
    """The listed instances whose work acts on each machine, by its name, derived once per change."""

    instance_of = {run.pk: name for name, each in instances().items() for run in each.row.runs}
    if not instance_of:
        return {}
    moved: dict[str, dict[str, None]] = {}
    for operation, host in OperationHost.objects.filter(operation__in=instance_of).values_list("operation", "host"):
        moved.setdefault(host, {})[instance_of[operation]] = None
    return {host: tuple(names) for host, names in moved.items()}


@dataclass(frozen=True, slots=True)
class Evidence:
    """What a row carries of the instance it is the row of: its name, ""
    for none; the one held request it is decided on, by id, "" for none; the
    work moving it while under way, and the step that work stands at, which it
    leads with; and how that request, else that work, stands, who asked for it
    and its latest phrase, "" where the finding's own gist says more."""

    instance: str = ""
    asked: str = ""
    under_way: Standing | None = None
    lead: ActionLink | None = None
    standing: Standing | None = None
    asked_by: str = ""
    said: str = ""
    # The instance's title, which every row of it is named by; "" before any work is filed in it.
    title: str = ""
    # The page of that workflow, "" for none.
    opens: str = ""


def pages_of(findings: Iterable[Finding]) -> dict[str, Evidence]:
    """The workflow's page of each of ``findings`` and of what follows from
    each, by its key: what a page draws a problem with outside Needs you."""

    every = (each for finding in findings for each in (finding, *finding.consequences))
    return {finding_key(each): Evidence(opens=_page_of(each)) for each in every}


def evidence_of(findings: Iterable[Finding]) -> dict[str, Evidence]:
    """What each of ``findings``' rows on Needs you carries of its instance (``evidence``), by its key."""

    raised = tuple(findings)
    pages = pages_of(raised)
    return pages | {
        key: replace(evidence(each), opens=pages[key].opens) for each in raised for key in (finding_key(each),)
    }


def evidence(finding: Finding) -> Evidence:
    """What ``finding``'s row carries of the instance it is the row of: the
    request held there, where one alone is (several are rows of their own,
    ``asked_row``), which each reader's queue keeps where they may read it
    (``attention.readable_by``). Work that ended well is not said on a
    finding that stands, which still asks what it asked."""

    held = held_in(composer())
    if named(finding.rule) is not None:
        name = f"{finding.rule}:{finding.subject}"
        asks = _alone(held.get(name, ()))
        asked = finding.part or (str(asks.pk) if asks else "")
        return Evidence(name, asked, finding.under_way, title="" if finding.part else _title(name))
    names = names_of(finding)
    each = next((listed for name in names if (listed := instances().get(name)) is not None), None)
    lines = each.spec.lines(each.sequence) if each is not None else None
    moving = lines.under_way if lines is not None else None
    awaited = unread(finding)
    carried = Evidence(
        each.name if each is not None else next(iter(names), ""),
        under_way=finding.under_way or moving or awaited,
        lead=_lead(each) if each is not None and (moving or awaited) else None,
        standing=awaited,
        title=_title(each.name) if each is not None else "",
    )
    if (asks := _alone({each.pk: each for name in names for each in held.get(name, ())}.values())) is not None:
        return replace(carried, asked=str(asks.pk), standing=waits_for_person(asks), asked_by=_asker(asks))
    if each is None or lines is None or (done := _askers_of_work().get(each.name)) is None:
        return carried
    if (at := lines.step.standing).state == DONE:
        return replace(carried, asked_by=done.asked_by) if awaited else carried
    # A step that failed with no word of its own says where: its mark says only that it did.
    said = _latest(at, done.who) or (lines.claim if lines.failed and not at.word else "")
    return replace(carried, standing=at, asked_by=done.asked_by, said=said)


def _page_of(finding: Finding) -> str:
    """The page of the workflow ``finding`` is the row of, wherever it is drawn; "" for none."""

    names = (f"{finding.rule}:{finding.subject}",) if named(finding.rule) is not None else names_of(finding)
    if (listed := next((each for name in names if (each := instances().get(name)) is not None), None)) is not None:
        return listed.spec.url(listed.row)
    workflow, _, key = next(iter(names), "").partition(":")
    spec = named(workflow)
    return spec.url(key) if spec is not None else ""


def _title(name: str) -> str:
    listed = instances().get(name)
    return listed.sequence.about if listed is not None else ""


def _lead(instance: Instance) -> ActionLink:
    return instance.spec.opens(instance.row)


def _alone(held: Collection[ApprovalRequest]) -> ApprovalRequest | None:
    """The one request ``held`` is, None for none or several."""

    return next(iter(held)) if len(held) == 1 else None


def filed_in(work: OperationRequest | ApprovalRequest) -> str | None:
    """The workflow instance ``work`` is of, as ``<workflow>:<key>``; None for none."""

    return work.instance.name if work.instance is not None else None


def workflow_of(work: OperationRequest | ApprovalRequest) -> ActionLink | None:
    """What opens the workflow ``work`` is a step of, the one way every link
    from work leads there (``SequenceSpec.opens``); None for work in none."""

    row = work.instance
    spec = named(row.workflow) if row is not None else None
    return spec.opens(row) if spec is not None and row is not None else None


def started(answer: Mapping[str, Any]) -> str:
    """The page a press rests on once it queued work, as its ``answer`` names
    that operation: its workflow's (``workflow_of``), else the run's own; "" where it queued none."""

    operation = answer.get("operation") if answer.get("ok", True) else None
    if not operation:
        return ""
    work = OperationRequest.objects.filter(pk=operation["id"]).first()
    link = workflow_of(work) if work is not None else None
    return link.url if link is not None else str(operation.get("url") or "")


def flow_of(work: OperationRequest | ApprovalRequest) -> Flow | None:
    """The instance ``work`` is of, which what follows it is a step of too:
    an instance keeps its name through every step; None for none."""

    row = work.instance
    return Flow(row.workflow, row.key) if row is not None else None


def one_flow(*flows: Flow | None) -> Flow | None:
    """The one workflow of ``flows`` work is a step of: one of work no other
    takes (``SequenceSpec.asks``) gives way to any, and a finding's own runs
    to a workflow that carries them on, which keeps the finding."""

    ranked = sorted((flow for flow in flows if flow is not None), key=_yields)
    if not ranked:
        return None
    first, *others = ranked
    pressed = next((each.key for each in others if _yields(each) == 1), "")
    return replace(first, finding=first.finding or pressed)


def _yields(flow: Flow) -> int:
    spec = named(flow.sequence)
    return 0 if spec is None else 2 if spec.asks else int(spec.offering is not None)


def names_of(finding: Finding) -> tuple[str, ...]:
    """The instance of each workflow ``finding`` is the row of, by name."""

    raised = (f"{spec.name}:{key}" for spec in declared() if (key := spec.row_key(finding)))
    return tuple(dict.fromkeys(name for name in (*raised, carried_as(finding)) if name))


@projected
def _askers() -> Mapping[str, Attribution]:
    """Who asked each held request that waits, by its id, in one read for every row."""

    return asked_by(ApprovalRequest, {each.pk: each for held in held_in(composer()).values() for each in held}.values())


def _asker(held: ApprovalRequest) -> str:
    who = _askers().get(str(held.pk))
    return who.one_who_asked if who else ""


@dataclass(frozen=True, slots=True)
class _Asked:
    """Who the newest work of an instance is recorded to, HQ's own only where
    no one else asked any, and who asked for it by name: for work a person
    approved, whoever asked for the held request, since the run's own record
    names the approver as its actor."""

    who: Attribution | None
    asked_by: str


@projected
def _askers_of_work() -> Mapping[str, _Asked]:
    """Who asked for the newest work of each listed instance, by its name, in one read for every row."""

    newest = {
        name: next((each for each in work if each.requested_interface in _ASKERS), work[0])
        for name, listed in instances().items()
        if (work := listed.row.runs)
    }
    found = asked_for(newest.values())
    return {name: found[str(work.pk)] for name, work in newest.items()}


def asked_for(work: Iterable[OperationRequest | ApprovalRequest]) -> Mapping[str, _Asked]:
    """Who asked for each of ``work``, by its id."""

    asked = {str(each.pk): each for each in work}
    who = asked_by(OperationRequest, [each for each in asked.values() if isinstance(each, OperationRequest)])
    approvals = {each.approval for each in who.values() if each.approval}
    held = [each for each in asked.values() if isinstance(each, ApprovalRequest)]
    held += ApprovalRequest.objects.filter(pk__in=approvals) if approvals else ()
    askers = {**who, **asked_by(ApprovalRequest, held)}
    found = {}
    for pk, each in asked.items():
        run = askers.get(pk)
        asker = askers.get(str(run.approval), run) if run is not None and run.approval else run
        found[pk] = _Asked(run, (asker.one_who_asked if asker else "") or each.requested_actor)
    return found


def row(instance: Instance) -> Finding | None:
    """The row ``instance`` is drawn as: its way's, by the step it stands at."""

    spec, sequence = instance.spec, instance.sequence
    if (lines := spec.lines(sequence)) is None:
        return None
    at = lines.step
    asked = _askers_of_work().get(instance.name, _Asked(None, ""))
    # Work that waits or runs past its step's stall still moves it: the row waits on it.
    waiting = lines.under_way or next((work_standing(each) for each in under_way(instance.row)), None)
    return Finding(
        rule=spec.name,
        subject=instance.key,
        severity=Tone.SERIOUS if lines.failed else Tone.ATTENTION,
        claim=sequence.about,
        gist=_latest(at.standing, asked.who),
        evidence=(*lines.stopped, *lines.facts),
        primary=_lead(instance),
        since=at.standing.since,
        under_way=waiting,
        standing=at.standing,
        asked_by=asked.asked_by,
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


def asked_row(held: ApprovalRequest, instance: str, *, among: bool = False) -> Finding:
    """A held request's row while it waits for a person, as the row of the
    instance it is filed in, or its own ``among`` several that wait there:
    what it asks and where, as long as it waits."""

    ending = ends(held)
    workflow, _, key = instance.partition(":")
    standing = waits_for_person(held)
    return Finding(
        rule=workflow,
        subject=key,
        part=str(held.pk) if among else "",
        severity=Tone.ATTENTION,
        claim=title(held),
        why="An agent asked for this change. " + HELD,
        gist=change_said(held),
        evidence=((ENDS_ON, ending),) if ending else (),
        primary=opens("", standing.url),
        since=held.created_at,
        held=True,
        standing=standing,
        asked_by=_asker(held),
    )


# What a press is refused with when the instance its link names no longer offers it.
STALE_INSTANCE: Final = "This press is no longer offered where it was opened. Start again from that page."
# What a call is refused with that names a workflow instance HQ holds none of.
NO_INSTANCE: Final = "No workflow instance answers to that name. The `sequences` read names each."
# What a press of a workflow whose instances are its offers is refused with where none offers it.
NOT_OFFERED: Final = "No workflow offers this press now."


def file_in(work: OperationRequest | ApprovalRequest, flow: Flow | None) -> None:
    """Make ``work``, an operation or a held request, a step of ``flow``; one
    a person or an agent asked in none, of the workflow that takes such work
    under its own id, as ``SequenceSpec.asks`` says."""

    asked = isinstance(work, ApprovalRequest) or work.requested_interface in _ASKERS
    if flow is None and asked:
        flow = own_flow(work)
    if flow is None:
        return
    row = opened_in(flow, work, asked_for((work,))[str(work.pk)].asked_by if asked else "")
    _made_of(work, row)
    if isinstance(work, OperationRequest) and (held := work.approval) is not None and held.instance_id != row.pk:
        # The request that asked for it is a step of the instance its work is in, wherever it was asked.
        left = held.instance_id
        _made_of(held, row)
        WorkflowInstance.objects.filter(pk=left, operations=None, approvals=None).delete()


def _made_of(work: OperationRequest | ApprovalRequest, row: WorkflowInstance) -> None:
    work.instance = row
    type(work)._default_manager.filter(pk=work.pk).update(instance=row)


def filed_for(capability: str, call: Named, reader: Principal, instance: str = "") -> Flow | None:
    """The workflow instance a call of ``capability`` that names ``call`` is
    the press of, as ``reader`` sees it: the one ``instance`` names, where a
    link HQ built named one, refused unless it offers that call now
    (``Offer.takes``); else,
    of the workflows that take the press, the one instance that offers it
    (``one_flow``), and none where several of one do, so work is never filed under a guess. What an
    asker sends is never read, so no asker files work where HQ offered none."""

    if instance:
        spec, key, offers = _offered(instance, capability, reader)
        if not any(offer.takes(call) for offer in offers):
            raise PolicyError(STALE_INSTANCE)
        return spec.flow(key)
    found: list[Flow] = []
    for spec in declared():
        if spec.presses(capability):
            offered = spec.offers(capability, reader).items()
            keys = [key for key, offers in offered if any(offer.takes(call) for offer in offers)]
            if not keys:
                spec.refuse_under_way(capability, call)
            found.extend(map(spec.flow, keys) if len(keys) == 1 else ())
    return one_flow(*found)


def opened(instance: str, capability: str, reader: Principal) -> dict[str, Any]:
    """What the form of ``capability``, opened from a link HQ built that names
    ``instance``, opens holding: what that instance knows of its press, so no
    field is empty that the press already knew. Refused where it no longer
    offers that press to ``reader``."""

    _spec, _key, (offer, *_others) = _offered(instance, capability, reader)
    on = offer.on if isinstance(offer.on, Mapping) else {}
    return {field: [*value] if isinstance(value, tuple) else value for field, value in on.items()}


def _offered(instance: str, capability: str, reader: Principal) -> tuple[SequenceSpec[Any], str, tuple[Offer, ...]]:
    """The workflow, key and presses of ``capability`` ``instance`` offers ``reader`` now, else refused."""

    name, _, key = instance.partition(":")
    spec = named(name)
    if spec is None or (spec.offering is None and spec.subject_of(key) is None):
        raise RecordNotFound(NO_INSTANCE)
    offers = spec.offers(capability, reader, key).get(key) if spec.presses(capability) else None
    if not offers:
        if spec.presses(capability):
            spec.refuse_under_way(capability, None, key)
        raise PolicyError(STALE_INSTANCE)
    return spec, key, offers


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
        offered = any(each.takes(call) for offers in spec.offers(capability, reader).values() for each in offers)
        return None if offered else Refused(NOT_OFFERED, settles=False)
    takes = {step.title for step in spec.steps if step.takes == capability}
    for key, subject in spec.now().items():
        press = spec.press(subject)
        if press is None or press.capability != capability or not Offer(capability, press.target or key).takes(call):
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
