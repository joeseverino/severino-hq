"""Each workflow instance a person pressed or asked in, as the one row
Notifications, the dashboard and an agent read of it: from the first press or ask HQ
filed in it to its end, then how it ended for ``OUTCOME_SHOWN``.

A finding a domain raises of an instance (``Finding.instance``) is its
row, and a held request filed in it is evidence on that row, a row of its own
only where several wait there; an instance no domain speaks for is drawn from its way.

Which instance a press belongs to is decided here too, the one place every
door asks (``filed_for``), and the work it starts is filed there (``file_in``)."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

from hq.domains.control_plane.models import (
    ApprovalRequest,
    OperationHost,
    OperationRequest,
    WorkflowInstance,
)
from hq.domains.control_plane.names import normalized_hostname

from .action_links import read_link
from .asks import DONE, FAILED, QUEUED, Standing, waits_for_person
from .derivations import derivation, stored_for_a_page
from .derived_inputs import NOTIFICATION_READS
from .findings.model import Finding, FindingEstate, Level, Notice, matter_key, opens
from .instance_rows import (
    asker,
    carried,
    failed_in,
    newest,
    open_row,
    opened as opened_in,
    over,
    past,
    recent_rows,
    ref,
    under_way,
    unended,
    way as way_of,
    work_ended,
)
from .integration_specs import Offer
from .labels import lower_first, say
from .moments import rewords
from .projection import projected
from .quoted import Quoted
from .record_errors import HostRefusal, PolicyError, RecordNotFound
from .references import Kind
from .security import AGENT_SURFACES, OPERATOR_INTERFACES, cli_principal, internal_principal
from .sequence_steps import Flow, Sequence, Step
from .sequences import Finds, SequenceSpec, declared, lines_of, named, own_flow
from .tone import Tone
from .workflow_contracts import ActionLink
lazy from .answer_clock import reached
lazy from .approval_review import ENDS_ON, change_said, ends, title
lazy from .approvals import audit_subject
lazy from .capabilities import command_spec
lazy from .entity_links import EntityLink, entity_link, record_name
lazy from .finding_flow import opened_from, unread
lazy from .held_answer import held_in
lazy from .history import asked_by
lazy from .infrastructure import declaration, enabled_resources
lazy from .problems import grouped
lazy from .record_errors import Refused
lazy from .references import resolve_many
lazy from .resource_operations import serialize_operation
lazy from .work_runs import standing as work_standing

if TYPE_CHECKING:
    from .doors import Attribution
    from .integration_specs import Named
    from .security import Principal

# How long an instance's row stays once it ended, so how it ended is read
# where it was asked; dismissed sooner like any row that is not a decision.
OUTCOME_SHOWN = timedelta(minutes=15)
# The doors a person, or an agent for one, asks through: work asked there is theirs.
ASKERS = OPERATOR_INTERFACES | AGENT_SURFACES


@dataclass(frozen=True, slots=True)
class Instance:
    """One listed instance: its workflow, its row and its way."""

    spec: SequenceSpec[Any]
    row: WorkflowInstance
    sequence: Sequence

    @property
    def name(self) -> str:
        """What names it alone (``instance_rows.ref``)."""

        return ref(self.row)

    @property
    def key(self) -> str:
        return self.row.key


@projected
def composer() -> Principal:
    """HQ itself, which composes the one list every reader's is cut from."""

    return internal_principal("notifications")


@projected
def instances() -> dict[str, Instance]:
    """Each instance a person or an agent asked in, or whose press waits for
    one, by its name, while it is open and has a step left, then until
    ``OUTCOME_SHOWN`` after its work ended."""

    asked = [row for row in recent_rows() if row.asked_by or _offers(row)]
    listed = {found.name: found for row in asked if (found := _listed(row)) is not None}
    # A failure a later run is past, or took up, is told by that one: its own row on Runs keeps it.
    ended = {name: failed_in(each.row) for name, each in listed.items() if not _goes_on(each.row, each.sequence)}
    told = past(filter(None, ended.values()), listed)
    return {name: each for name, each in listed.items() if (was := ended.get(name)) is None or was.pk not in told}


def beside(listed: Mapping[str, Instance]) -> list[tuple[str, Step]]:
    """Each of ``listed`` by its name with each step of it that is filed in
    another. One that ended is beside none opened since: that is a later time through."""

    return [
        (name, step)
        for name, each in listed.items()
        for step in each.sequence.steps
        if step.within
        and not (each.row.ended_at and (other := listed.get(step.within)) and other.row.opened_at > each.row.ended_at)
    ]


def _offers(row: WorkflowInstance) -> bool:
    """Whether the workflow of ``row``, which HQ alone asked in, stands at a person's press."""

    spec = named(row.workflow)
    found = spec.being(row) if spec is not None and row.ended_at is None else None
    return spec is not None and found is not None and spec.press(found) is not None


def _listed(row: WorkflowInstance) -> Instance | None:
    spec = named(row.workflow)
    sequence = way_of(spec, row) if spec is not None else None
    if spec is None or sequence is None or not sequence.steps:
        return None
    if _goes_on(row, sequence):
        return Instance(spec, row, sequence)
    # A way that is unread waits on HQ's next read, never on a person: only how its work ended is shown.
    ended = row.ended_at or work_ended(row, () if sequence.unread else sequence.steps)
    return Instance(spec, row, sequence) if ended and not reached(ended + OUTCOME_SHOWN) else None


def _goes_on(row: WorkflowInstance, sequence: Sequence) -> bool:
    """Whether ``row`` keeps its row until it ends: work that has not ended does,
    whatever its steps or their reading's age say."""

    return bool(unended(row)) or (row.ended_at is None and not sequence.unread and not over(sequence))


def moving(*things: str) -> tuple[str, ...]:
    """The name of each instance that acts on any of ``things`` (a machine or
    a record by reference, or anything by its page): a listed one
    (``instances``) by its work, from under way until its outcome was shown,
    and one a held request waits in by what that asks."""

    moved = _moved()
    return tuple(dict.fromkeys(name for each in things for name in moved.get(each, ())))


@derivation("instances.moved", reads=NOTIFICATION_READS)
def _moved() -> dict[str, tuple[str, ...]]:
    """The instances that act on each thing (``moving``), derived once per change."""

    waits, worked = held_in(composer()).items(), {name: each.row for name, each in instances().items() if each.row.runs}
    runs = {run.pk: name for name, row in worked.items() for run in row.runs}
    hosts = OperationHost.objects.filter(operation__in=runs, delegated=False).values_list("host", "operation")
    records = OperationRequest.objects.filter(pk__in=runs, resource__isnull=False).values_list("resource__key", "pk")
    return grouped(
        [
            *(
                (on, name)
                for name, held in waits
                for each in held
                for on in (*map(Kind.MACHINE.of, _asked_on(each)), str(audit_subject(each)))
            ),
            *((place.url, name) for name, row in worked.items() for place in carried(row).on),
            *((Kind.MACHINE.of(host), runs[run]) for host, run in hosts),
            *((Kind.RESOURCE.of(key), runs[run]) for key, run in records),
        ]
    )


def _asked_on(held: ApprovalRequest) -> tuple[str, ...]:
    """The machines ``held`` is asked on, as read when it was."""

    return tuple(map(normalized_hostname, held.baseline.get("hosts") or ()))


@projected
def _subjects() -> dict[str, EntityLink]:
    """What each held request that waits is about, by its id, in one read for
    every row: the one machine it is asked on, else the record it changes,
    left out while it has no page."""

    waiting = [each for held in held_in(composer()).values() for each in held]
    found = {}
    about = resolve_many([(str(audit_subject(each)), "") for each in waiting], principal=cli_principal())
    for held, link in zip(waiting, about, strict=True):
        if len(on := _asked_on(held)) == 1:
            link = entity_link(Kind.MACHINE, on[0])
        elif record := declaration(held.resource_kind, held.resource_key):
            name = record_name(record.kind, record.spec or {}, record.key, leads=False)
            link = EntityLink(name, record.get_absolute_url())
        if link is not None and link.url:
            found[str(held.pk)] = link
    return found


@dataclass(frozen=True, slots=True)
class Stands:
    """How the workflow instance a row is of stands, beside the problem its
    finding says: what the page, the API and MCP draw it from (``stands``)."""

    instance: str = ""
    # The instance's title, which every row of it is named by; "" before any work is filed in it.
    title: str = ""
    # Its workflow's page, "" for none, and what opens that where the row leads with it.
    opens: str = ""
    lead: ActionLink | None = None
    # The one held request the row is decided on, by id, "" for none.
    asked: str = ""
    # The work moving it, while that is under way.
    under_way: Standing | None = None
    # How that request, else the step it stands at, stands, who asked for it
    # and its latest phrase, "" where the finding's own gist says more.
    standing: Standing | None = None
    asked_by: str = ""
    said: str = ""
    # Whether the row's words are that work's own, which nothing in it repeats.
    own_words: bool = False
    # Why its finding is not in Notifications, "" where nothing holds it back (``notification_sources.held_back``).
    held_back: str = ""


def stands(finding: Finding, *, queued: bool = False) -> Stands:
    """How the instance ``finding`` is the row of stands. ``queued``, it says
    who asked for its work and holds the one request that waits there (each
    of several is a row of its own, ``asked_row``), which a reader's notifications
    keeps where they may read it (``notification_sources.readable_by``)."""

    names, waiting = names_of(finding), held_in(composer())
    # One instance is all the row says: the one that waits on a request, else the one listed.
    name = next((name for among in (waiting, instances()) for name in names if name in among), next(iter(names), ""))
    listed = instances().get(name)
    # What HQ lists holds a run, which any reader is told of. One that holds only
    # a request is named where that request is read (``notification_sources.readable_by``).
    ran = listed is not None or any(row.runs for row in opened_from(finding) if ref(row) == name)
    public = ran or finding.instance == name
    workflow, _, key = (listed.row.name if listed is not None else name).partition(":")
    spec, own = named(workflow), workflow == finding.rule
    lines = lines_of(finding.instance) if not own else None
    found = Stands(
        name if public else "",
        opens=listed.spec.url(listed.row) if listed is not None else spec.url(key) if spec is not None else "",
        under_way=lines.under_way if lines is not None else None,
        own_words=(own and not finding.held) or (lines is not None and lines.claim == finding.claim),
    )
    if not queued and not own:
        return found
    held = {str(each.pk): each for each in waiting.get(name, ())}
    asks = held.get(finding.part) if own and finding.part else next(iter(held.values())) if len(held) == 1 else None
    if listed is not None and not (own and finding.part):
        found = _at_work(found, finding, listed, own=own)
    elif not own and (awaited := unread(finding)) is not None:
        found = replace(found, under_way=found.under_way or awaited, standing=awaited)
    if asks is None:
        return found
    asked = str(asks.pk) if queued else ""
    # A row that is a request names who asks it; the row of the work names who started that.
    who = _asker(asks) if finding.held or listed is None else asker(listed.row, composer())
    return replace(found, asked=asked, standing=waits_for_person(asks), asked_by=who, said="")


def _at_work(found: Stands, finding: Finding, listed: Instance, *, own: bool) -> Stands:
    """``found`` with where the work of ``listed`` stands. Work that ended
    well is not said on a finding that stands, which still asks what it
    asked, but while no reading since says whether it cleared."""

    found = replace(found, title=listed.sequence.about)
    awaited = unread(finding) if not own else None
    if (lines := listed.spec.lines(listed.sequence)) is None:
        return found
    # Work that waits or runs past its step's stall still moves it, but one that stands at a person's press.
    way = listed.sequence
    pressed = way.yours is not None and way.yours is way.at
    # So does work filed in another instance this row is alone the row of (``notification_sources.rows``).
    whole = (instances().get(step.within) for step in way.steps if step.alone)
    moved = (listed.row, *(each.row for each in whole if each)) if own and not pressed else ()
    waits = next((work_standing(work) for row in moved for work in under_way(row)), None)
    moving = lines.under_way or waits or awaited
    found = replace(found, under_way=found.under_way or moving, lead=listed.spec.opens(listed.row) if moving else None)
    if not listed.row.runs:
        return replace(found, standing=awaited)
    # What HQ tries again by itself is told whole by its finding: why it failed, and that HQ tries again.
    if finding.until is not None and lines.failed and not own:
        return found
    who = asker(listed.row, composer())
    if (at := lines.step.standing).state == DONE and not own:
        return replace(found, standing=awaited, asked_by=who if awaited else "")
    # A step that failed with no word of its own says where: its mark says only that it did.
    said = _latest(at, _askers_of_work().get(listed.name), who) or (lines.claim if lines.failed and not at.word else "")
    own_words = found.own_words or bool(said)
    # A finding that holds its press says that among what its reader weighs before it (``SequenceSpec._found``).
    said = "" if said in finding.gist else said
    return replace(found, standing=at, asked_by=who, said=said, own_words=own_words)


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

    operation = answer.get("operation")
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
    """The instances ``finding`` is the row of, by name: the one its workflow names, then each opened from it."""

    named = (finding.instance, *map(ref, opened_from(finding)))
    return tuple(dict.fromkeys(name for name in named if name))


@projected
def _askers() -> Mapping[str, Attribution]:
    """Who asked each held request that waits, by its id, in one read for every row."""

    return asked_by(ApprovalRequest, {each.pk: each for held in held_in(composer()).values() for each in held}.values())


def _asker(held: ApprovalRequest) -> str:
    who = _askers().get(str(held.pk))
    return who.one_who_asked if who else ""


@projected
def _askers_of_work() -> Mapping[str, Attribution]:
    """Who the newest work of each listed instance is recorded to, by its
    name, HQ's own only where no one else asked any, in one read for every row."""

    newest = {
        name: next((each for each in work if each.requested_interface in ASKERS), work[0])
        for name, listed in instances().items()
        if (work := listed.row.runs)
    }
    who = asked_by(OperationRequest, newest.values())
    return {name: found for name, work in newest.items() if (found := who.get(str(work.pk))) is not None}


def _asked_first(work: OperationRequest | ApprovalRequest) -> str:
    """Who asked for ``work``, by name: for work a person approved, whoever
    asked for the held request, since the run's own record names the approver as its actor."""

    who = asked_by(type(work), (work,)).get(str(work.pk))
    if who is not None and who.approval:
        held = ApprovalRequest.objects.filter(pk=who.approval)
        who = next(iter(asked_by(ApprovalRequest, held).values()), who)
    return (who.one_who_asked if who else "") or work.requested_actor


def row(instance: Instance) -> Finding | None:
    """The row of ``instance`` where no finding is: its way's, by the step it
    stands at, with the press that takes that step where it is the person's;
    news alone once a person turned it down."""

    spec = instance.spec
    if (lines := spec.lines(instance.sequence)) is None:
        return None
    rejected = lines.step.turned_down
    return Finding(
        rule=spec.name,
        subject=instance.name.removeprefix(f"{spec.name}:"),
        crossed=Level(Tone.SERIOUS if lines.failed and not rejected else Tone.ATTENTION),
        claim=instance.sequence.about,
        evidence=(*lines.stopped, *lines.facts),
        # What its key offers is another's to take once one was opened under it.
        steps=spec.offered(instance.key, instance.row) if instance.name == instance.row.name else (),
        primary=spec.opens(instance.row),
        since=lines.step.standing.since,
        instance=instance.name,
        notice=Notice(str(instance.row.pk)) if rejected else None,
    )


def _latest(standing: Standing, who: Attribution | None, named: str) -> str:
    """An instance's latest status as one phrase beside its mark, never
    restating it: who approved its work while it waits its turn, else what
    its step says (the task under way, the result stated), or where it failed
    and what that said, once and unclosed, as a cut line is read. ``named``,
    whom the row names already, is not named again."""

    if standing.state == QUEUED and who is not None and who.approved_by not in ("", named):
        return say(t"Approved by {Quoted(who.approved_by)}")
    return _phrase(standing.beside(named).sentence, str(standing.stated) if standing.state == FAILED else "")


@rewords
def _phrase(note: str, told: str) -> str:
    """``note`` and what failed work ``told``, in its host's own words, however a machine wrote them."""

    note, told = note.removesuffix("."), told.removesuffix(".")
    return Quoted(f"{note}: {lower_first(told)}" if note and told else note or told)


def asked_row(held: ApprovalRequest, instance: str, *, among: bool = False) -> Finding:
    """A held request's row while it waits for a person, as the row of the
    instance it is filed in, or its own ``among`` several that wait there:
    what it asks, on the page of what it is about, as long as it waits."""

    ending, about = ends(held), _subjects().get(str(held.pk))
    workflow, _, key = instance.partition(":")
    return Finding(
        rule=workflow,
        subject=key,
        part=str(held.pk) if among else "",
        crossed=Level(Tone.ATTENTION, "An agent asked for this change."),
        claim=title(held),
        gist=change_said(held),
        evidence=((ENDS_ON, ending),) if ending else (),
        primary=opens("", waits_for_person(held).url),
        subject_link=read_link("subject", Quoted(about.label), about.url) if about else None,
        names_itself=True,
        since=held.created_at,
        held=True,
        instance=instance,
    )


# What a press is refused with when the instance its link names no longer offers it.
STALE_INSTANCE: Final = "This changed since you opened the page. Reload it and try again."
# What a call is refused with that names a workflow HQ has none of.
NO_WORKFLOW: Final = "No workflow answers to that name. The `sequences` read names each instance."
# What a press of a workflow whose instances are its offers is refused with where none offers it.
NOT_OFFERED: Final = "No workflow offers this press now."


def file_in(work: OperationRequest | ApprovalRequest, flow: Flow | None) -> None:
    """Make ``work``, an operation or a held request, a step of ``flow``; one
    a person or an agent asked in none, of the workflow that takes such work
    under its own id, as ``SequenceSpec.asks`` says."""

    asked = isinstance(work, ApprovalRequest) or work.requested_interface in ASKERS
    if flow is None and asked:
        flow = own_flow(work)
    if flow is None:
        return
    row = opened_in(flow, work, _asked_first(work) if asked else "")
    _made_of(work, row)
    if not isinstance(work, OperationRequest) or (held := work.approval) is None or held.instance_id == row.pk:
        return
    if not OperationRequest.objects.filter(approval=held, instance=held.instance_id).exists():
        # The request is a step of the instance the first work it approved is in, wherever it was asked.
        left = held.instance_id
        _made_of(held, row)
        if left is not None:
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
                _refuse(spec, capability, call)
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
    if spec is None:
        raise RecordNotFound(NO_WORKFLOW)
    if spec.presses(capability) and _went_by(spec, key):
        raise PolicyError(STALE_INSTANCE)
    offers = spec.offers(capability, reader, key).get(key) if spec.presses(capability) else None
    if not offers:
        if spec.presses(capability):
            _refuse(spec, capability, None, key)
        raise PolicyError(STALE_INSTANCE)
    return spec, key, offers


def _went_by(spec: SequenceSpec[Any], key: str) -> bool:
    """Whether ``key`` names one time a subject went through ``spec``
    (``SequenceSpec.filed_as``), that instance ended, and its subject waits on
    nobody there since (``SequenceSpec.waits_at``), so no press opens on it."""

    found = spec.subject_of(key)
    if found is None or found[0] == key:
        return False
    row = newest(spec.name, key)
    return row is not None and row.ended_at is not None and not spec.waits_at(key)


def _refuse(spec: SequenceSpec[Any], capability: str, call: Named | None, key: str = "") -> None:
    """Refuse a press no instance offers as its step says (``SequenceSpec.refusing``),
    answered with the work under way there. One that names no instance and
    meets no such work is its command's to refuse first (``capabilities.refused_now``)."""

    if (found := spec.refusing(capability, call, key)) is None:
        return
    filed, refused = found
    row = open_row(spec.name, filed)
    if row is not None and (work := under_way(row)):
        raise HostRefusal(replace(refused, details={"holding": serialize_operation(work[0])}))
    if key:
        raise HostRefusal(refused)


@projected
def _taken() -> dict[str, SequenceSpec[Any]]:
    return {step.takes: spec for spec in reversed(declared()) for step in spec.steps if step.takes}


def taken_by(capability: str) -> SequenceSpec[Any] | None:
    """The workflow one of whose steps ``capability`` is the press of, whose
    form is opened only from that step; None for a press no step takes."""

    return _taken().get(capability)


def unoffered(capability: str, call: Named, reader: Principal) -> Refused | None:
    """Why a press of ``capability`` naming ``call`` is refused, where a
    workflow's step takes it (``taken_by``) and none of its instances offers
    it ``reader`` now: in the words of the step that takes it, on the instance
    the call names. Every door and every drawing of the press asks this
    (``capabilities.refusal``), so a record's page offers it only where its
    instance does. A call that names nothing is no instance's: it is
    pressed from its step. None where one offers it, no step takes it, or
    the call names no subject of its workflow."""

    spec = taken_by(capability)
    if spec is None:
        return None
    if not call:
        step = next(step for step in spec.steps if step.takes == capability)
        said = f"{command_spec(capability).label} is pressed from its {lower_first(step.title)} step."
        return Refused(said)
    if spec.offering is not None:
        offered = any(each.takes(call) for offers in spec.offers(capability, reader).values() for each in offers)
        return None if offered else Refused(NOT_OFFERED)
    # A call naming nothing the workflow holds is its command's to answer (a record not there).
    found = spec.refusing(capability, call)
    return found[1] if found is not None else None


def unoffered_as_drawn(capability: str, named: Named) -> Refused | None:
    """``unoffered`` as a page draws the press, whoever reads it (``stored_for_a_page``)."""

    if taken_by(capability) is None:
        return None
    return stored_for_a_page(_unoffered, capability, named if isinstance(named, str) else tuple(sorted(named.items())))


@derivation("instances.unoffered", reads=NOTIFICATION_READS)
def _unoffered(capability: str, named: str | tuple[tuple[str, Any], ...]) -> Refused | None:
    return unoffered(capability, named if isinstance(named, str) else dict(named), cli_principal())


def record_way(kind: str) -> SequenceSpec[Any] | None:
    """The workflow whose subjects are records of ``kind``, None where none is."""

    return next((spec for spec in declared() if spec.record == kind), None)


def of_record(kind: str, key: str) -> Sequence | None:
    """The way of the record ``key`` names, where a workflow's subjects are records of ``kind``."""

    spec = record_way(kind)
    way = spec.of(subject, key) if spec is not None and (subject := spec.now().get(key)) is not None else None
    # A record whose way passes through no step has none.
    return way if way is not None and way.steps else None


def explained_by(finding: Finding, estate: FindingEstate) -> tuple[str, ...]:
    """The finding of the workflow whose way explains every fault of the
    record ``finding`` is about, by its key, while that way raises one."""

    thing = estate.things.get((finding.subject, finding.part))
    key = thing.key if thing is not None else ""
    for resource in enabled_resources():
        if resource.key != key or (spec := record_way(resource.kind)) is None:
            continue
        subject = spec.explaining(resource)
        lines = spec.raised(key, subject) if subject is not None else None
        if lines is not None and isinstance(lines.finds, Finds):
            return (matter_key(lines.finds.rule, finding.subject, finding.part),)
    return ()
