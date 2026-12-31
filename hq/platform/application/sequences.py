"""A workflow that crosses outside systems, declared once as the steps it
goes through in order (``SequenceSpec``): each step read from the one record
that holds its state, and moved on by the person or by a provider HQ admits,
named by its key. A declaration turns its subject into a ``Sequence``, the
one value the card, Notifications, a finding, the API and MCP read (``read``,
``answer``), and the ``steps`` part draws. Each step stands as asked-for work
does (``asks.Standing``), so a step done, under way, failed or waiting reads
and colors the same wherever one is drawn. A step keeps no state of its own:
it is what its reader finds in a record HQ already keeps. A domain declares
its workflows as it declares its commands, through its integration's
``sequences``."""

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST
lazy from hq.domains.control_plane.provider_adapters import CONNECTIONS, INBOUND, OBSERVATIONS

from .action_links import Press
from .answer_clock import reached
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing, approval_of
from .conditions import DEGRADED, holding
from .findings.steps import Remedy, Yours
from .labels import dotted, restates
from .record_errors import PolicyError, Refused
from .sequence_steps import INSTANCE, OPEN, PERSON, Flow, Lines, Sequence, Step
from .tone import Tone
lazy from . import integration_specs
lazy from .app_update_approval import NAMED_WHOLE
lazy from .command_routes import command_url
lazy from .domains import host_specs
lazy from .doors import NOBODY
lazy from .entity_links import entity_link
lazy from .findings import model as finding_model
lazy from .freshness import last_read
lazy from .held_answer import holds_of
lazy from .infrastructure import enabled_resources
lazy from .instance_rows import asked_beside, open_row, open_rows
lazy from .moments import Span, when_at
lazy from .plugins import plugin_sequences
lazy from .projection import projection_scope, read_once
lazy from .routes import reverse
lazy from .ui import ended
lazy from .url_query import with_query
lazy from .work_runs import standing

if TYPE_CHECKING:
    from hq.domains.control_plane.models import ApprovalRequest, ManagedResource, WorkflowInstance

    from .findings.model import Finding, FindingEstate, FindingRule, Held
    from .freshness import Freshness
    from .instance_rows import Carried
    from .integration_specs import Named, Offer
    from .security import Principal
    from .sequence_reads import SequenceAnswer
    from .workflow_contracts import ActionLink

# The held requests a workflow is read with, by the key of the instance each
# waits in: those its reader may read (``held_answer.holds_of``), else none.
type Holds = Mapping[str, ApprovalRequest]
# What a step says once it has stood under way past its ``stalls_after``.
STALLED: Final = "Stalled"
# The states a step stands at while it is not done, and those it may stall in.
_OPEN = (IDLE, QUEUED, RUNNING, FAILED)
_UNDER_WAY = (IDLE, QUEUED, RUNNING)


def _admitted(mover: str) -> bool:
    providers = {spec.provider for spec in OBSERVATIONS.values()} | CONNECTIONS.keys() | INBOUND.keys()
    return mover == PERSON or mover in providers


@dataclass(frozen=True, slots=True)
class Read:
    """What a step's reader says of it: how it stands, its parts, whether the
    subject makes the step the person's, and the moment it waits for, before
    which it stands idle until then."""

    standing: Standing
    parts: tuple[Step, ...] = ()
    yours: bool = False
    until: datetime | None = None
    # The moment its record was read, as of which its wait and its stall are judged; None for now.
    as_of: datetime | None = None
    # The held request it tells of, by id; "" for none.
    held: str = ""
    # The provider that moves the step for this subject, where that varies by
    # subject (the provider that sent an event); "" for the step's declared one.
    by: str = ""
    # The held request that was approved for it, by id, which it only names; "" for none.
    approval: str = ""
    # The run that failed here before one of another instance settled it, by id; "" for none.
    instead: str = ""
    # The instance of another workflow its work is filed in, by name, whose row stands
    # for this one's, or gives way to it where that work is this one's ``alone``; "" for none.
    within: str = ""
    alone: bool = False

    def __post_init__(self) -> None:
        if self.by and not _admitted(self.by):
            raise ValueError(f"A step is moved by {self.by!r}, which is no admitted provider.")

    @classmethod
    def asked_of(cls, held: ApprovalRequest) -> Read:
        """A step that stands as the request ``held`` for it does."""

        return cls(approval_of(held), held=str(held.pk))

    @classmethod
    def approved(cls, work: OperationRequest) -> Read:
        """The person's step as ``work``, which their approval queued, settled
        it: who took it, and the held request they approved, if any."""

        at, who = work.created_at, asked_beside(work).get(str(work.pk), NOBODY)
        return cls(
            Standing(DONE, by=who.approver, since=at, word="Approved", ended=at), approval=str(work.approval_id or "")
        )

    def reached(self, moment: datetime) -> bool:
        """Whether ``moment`` had come when the record was read: a fact of the
        record, which holds no answer on the clock. Held until a moment that
        passed after the read, an answer would be spent before it was stored."""

        return self.as_of >= moment if self.as_of is not None else reached(moment)


@dataclass(frozen=True, slots=True)
class Finds:
    """The finding a subject raises while its way stands at a step: the
    rule's name and title, how it is settled (``Remedy``), what clears
    it, and the bar at each severity: while it stands there, and once the
    step failed or stalled. ``notice``: while it stands there it is news
    about what its subject carries (the commit on its way), which a dismissal
    keeps gone until the subject carries another."""

    rule: str
    title: str
    remedy: Remedy
    clears: str
    under_way: str
    failed: str
    # How it is settled once the step failed or stalled, by that step; ``remedy`` where none is given.
    mends: Callable[[Step], Remedy] | None = None
    notice: Callable[[Any], str] | None = None
    # What raises it, where its subjects are no records.
    detects: Callable[[FindingEstate], tuple[Finding, ...]] | None = None
    # Whether it is raised while the step waits for its moment (``Read.until``).
    waiting: bool = True

    @property
    def levels(self) -> tuple[finding_model.Level, ...]:
        failed = (finding_model.Level(Tone.SERIOUS, self.failed),) if self.failed else ()
        return (finding_model.Level(Tone.ATTENTION, self.under_way), *failed)


# The finding that speaks of a step: one the workflow raises, or the name of
# the rule another module raises about the same record (``github-waiting``).
type Found = Finds | str


@dataclass(frozen=True, slots=True)
class HeldBack:
    """Work that nothing began to apply, so it can be taken back, and the run
    HQ queued to apply it, which is called off with it; None for none."""

    work: OperationRequest
    queued: OperationRequest | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class WithSetup:
    """What of a workflow's goes with a setup its commit brings: approved by
    the one press that applies that, and started once it is done. Each is
    named by its server and the git blob that was read ("edge-01 3f2a…")."""

    # Each that waits for the preview it is handed to be applied, by server.
    waits: Callable[[OperationRequest], list[str]] = lambda _preview: []
    # Starts each named, once the run that was to be applied first ended well: the work, by id.
    starts: Callable[[OperationRequest, Iterable[str]], list[str]] = lambda _run, _named: []
    # Each file one named changes, and how, as a diff.
    shows: Callable[[str], list[tuple[str, str]]] = lambda _named: []
    # How the work that loads one stands, in what its server said of it.
    stands: Callable[[OperationRequest, Standing], Standing] = lambda _load, standing: standing
    # The command that approves one by itself, which whoever applies the setup may use too.
    approved_by: str = ""
    # What is read again as a setup may no longer wait, so what waited for it starts.
    reads: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Then:
    """What a step's work starts: the action of the operation that work is,
    and what HQ queues after it, handed the operation as a worker begins it
    and again once it ended, however it ended, which its state says. It
    answers what it queued (``resource_operations.follow``)."""

    action: str
    starts: Callable[[OperationRequest], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class StepSpec[Subject]:
    """One step as its workflow declares it: its title, the reader of the one
    record it stands on, and who moves it on, which a reader may say is the
    person (``Read.yours``) where the subject makes the step theirs."""

    title: str
    # None where the subject's way does not pass through the step.
    reads: Callable[[Subject], Read | None]
    by: str
    # What leads the moment it waits for (``Read.until``).
    until_said: str = "Until"
    # The press that takes it, so it is the person's only while the subject
    # offers that press (``SequenceSpec.press``); "" for a step no press takes.
    takes: str = ""
    # How long it may stand under way since its standing began before it
    # reads failed, ``STALLED``; None for a step that never stalls.
    stalls_after: timedelta | None = None
    # Whether a later check may find it passed once it failed, as one that stalled may still move.
    retried: bool = False
    # The finding that speaks of a subject standing at it; None for the
    # workflow's, which speaks only once it failed.
    finds: Found | None = None
    # Whether the subject's way passes through it, where only some subjects'
    # do (the kinds it applies to); None for every subject's.
    applies: Callable[[Subject], bool] | None = None
    # What asks for it, where the person does not move it and it never
    # stalls: an earlier step of its workflow, whose end HQ moves it on from;
    # a press a step takes; or ``PERSON``, the person's press or decision,
    # where its workflow has one.
    asked: StepSpec[Subject] | str = ""
    # What its work starts; None where nothing follows it by itself.
    then: Then | None = None
    # What its title says it is done on ("Running on edge-01"), where that is the subject's own.
    on: Callable[[Subject], str] | None = None

    def __post_init__(self) -> None:
        if not _admitted(self.by):
            raise ValueError(f"The step {self.title!r} is moved by {self.by!r}, which is no admitted provider.")

    def declares(self, step: Step) -> bool:
        return step.title == self.title or (self.on is not None and step.title.startswith(f"{self.title} on "))

    def of(self, subject: Subject, press: str = "") -> Step | None:
        """Its step for ``subject``, whose one press is ``press``."""

        if (self.applies is not None and not self.applies(subject)) or (read := self.reads(subject)) is None:
            return None
        standing, until = (
            read.standing,
            read.until if read.until is not None and not read.reached(read.until) else None,
        )
        if until is not None:
            standing = replace(standing, state=IDLE, word=f"{self.until_said} {when_at(until)}")
        elif (
            self.stalls_after
            and standing.state in _UNDER_WAY
            and standing.since
            and read.reached(standing.since + self.stalls_after)
        ):
            stood = f"{standing.label} for more than {Span(self.stalls_after)}"
            standing = replace(standing, state=FAILED, word=STALLED, note=str(dotted(stood, standing.note)))
        yours = read.yours and self.takes == press
        mover = PERSON if yours else read.by or self.by
        retried = self.retried or standing.word == STALLED
        title = f"{self.title} on {self.on(subject)}" if self.on is not None else self.title
        return Step(
            title,
            standing,
            read.parts,
            mover,
            until,
            read.held,
            retried,
            read.approval,
            read.instead,
            read.within,
            read.alone,
        )


@dataclass(frozen=True, slots=True)
class Example:
    """A subject a seed leaves at one step: the seed by its name
    (``hq.platform.core.seeds``), the subject's key (the key its work is
    filed under, once that work moved the subject on), and the step it stands at
    with the state it stands in there; no step once every step is done; and
    the step whose press its pages offer there (``Sequence.yours``), None for
    none; and where its row is in Notifications."""

    seed: str
    key: str
    at: StepSpec[Any] | None = None
    state: str = ""
    yours: StepSpec[Any] | None = None
    # The group of Notifications its one row stands under there (``decisions.Doing``), "" where it has none.
    row: str = ""
    # What that step, or its last once all are done, says of why it stands so, where the example is of that.
    says: str = ""

    def __post_init__(self) -> None:
        if (self.at is None) != (self.state == "") or (self.at is not None and self.state not in _OPEN):
            raise ValueError(f"An example stands at a step in one of {_OPEN}, or at none once all are done.")


@dataclass(frozen=True, slots=True)
class Filed:
    """What one subject is read from: its key, the open instance of that key,
    None before any work is filed, the held request its reader may read in
    it, and its record (``SequenceSpec.records``), None where there is none."""

    key: str
    row: WorkflowInstance | None = None
    held: ApprovalRequest | None = None
    record: Any = None

    @property
    def runs(self) -> tuple[OperationRequest, ...]:
        """The operations filed in it, newest first."""

        return self.row.runs if self.row is not None else ()


def _no_press(_subject: object) -> Press | None:
    """The press of a subject whose workflow offers none."""

    return None


def _unread(steps: tuple[Step, ...], stale: Iterable[datetime]) -> tuple[Step, ...]:
    """``steps`` as they stand while the readings taken at ``stale`` are out of
    date: the one it stands at says when it was last read, and none left is
    anyone's or stalls. None of them where nothing is stale or left, or while
    HQ's own work or a held request moves one, which no reading's age changes."""

    taken = min(stale, default=None)
    left = next((step for step in steps if not step.done), None)
    if taken is None or left is None or any(step.held or (step.standing.own and step.standing.live) for step in steps):
        return ()
    return tuple(
        step
        if step.done
        else replace(
            step,
            standing=Standing(IDLE, word=last_read(taken) if step is left else "", url=step.standing.url),
            by=HOST,
            until=None,
            retried=True,
        )
        for step in steps
    )


@dataclass(frozen=True, slots=True)
class _Pressed[Subject]:
    """The press of one subject: what its work is filed under, what the press
    names, its way, and whether that waits on the press now (``_yours``)."""

    key: str
    subject: Subject
    offer: Offer
    way: Sequence
    yours: bool


@dataclass(frozen=True, slots=True)
class SequenceSpec[Subject]:
    """A workflow declared once: its steps in order, what a subject is said
    as, each subject by its key, and the subjects its examples leave at each
    step, which the walk of every seed checks (``test_seeds``) and each page draws."""

    name: str
    steps: tuple[StepSpec[Subject], ...]
    about: Callable[[Subject], str]
    # What a subject is, from all it is read from: the one way any is made,
    # alone or among every other (``now``), and never asked of one with none
    # of it, or of a record that is gone. None where that says none.
    subject: Callable[[Filed], Subject | None]
    # How old each reading its steps are read from is: once one is out of
    # date the way waits on HQ's next read (``_unread``), whatever a step's
    # reader says. None for a workflow read from HQ's own records alone.
    stands_on: Callable[[Subject], Iterable[Freshness | None]] | None
    # What a subject is of beside its instance, by its key: all of them for
    # None, else at least the one that instance is of. None reads the enabled
    # records of the kind ``record``, and nothing where there is no kind.
    records: Callable[[Filed | None], Mapping[str, Any]] | None = None
    examples: Mapping[str, Example] = field(default_factory=dict)
    # The one press a subject offers, on its key where it names no target,
    # which only the step that takes it (``StepSpec.takes``) makes the person's.
    # A field's default, never a bare class attribute, which reads as a method.
    press: Callable[[Subject], Press | None] = field(default=_no_press)
    # The press beside that one, which turns down what it approves; None for a workflow with none.
    rejects: Callable[[Subject], Press | None] | None = None
    # The read set (``core.live``) a page asks again on while its way may move (``Sequence.moves``).
    follows: str = "estate"
    # The kind of record each subject is, by its key, where one is: its page
    # draws the subject's way, its health reads under way while that is,
    # and a step's finding is about it.
    record: str = ""
    # The key a subject's operations are filed under (``flow``), "" for one
    # that files none yet, where it is not the subject's own: a record that
    # goes through again files each time under ``<record>@<which>``.
    filed_as: Callable[[Subject], str] | None = None
    # Each instance offering a press of a capability now, by its key, with
    # each such press, as a reader sees it, where its instances are not its
    # subjects (a finding a run is started from): the one a key names alone
    # where one does; None to read it from each subject's ``press``.
    offering: Callable[[str, Principal, str], Mapping[str, tuple[Offer, ...]]] | None = None
    # What an instance opened on a subject carries (``instance_rows.Carried``), None where it adds nothing.
    carries: Callable[[Subject], Carried | None] | None = None
    # What its press would change, a labeled line each, for the open row that offers it.
    tells: Callable[[Subject], Iterable[tuple[str, str]]] | None = None
    # Whether each held request, and each run a person or an agent asked, that
    # no other workflow takes is an instance of it (``file_in``).
    asks: bool = False
    # Whether a subject still needs the capability a request held as its press asks, where
    # that ends before it does (a restart whose flag went); None while it stands.
    needs: Callable[[Subject, str], bool] | None = None
    # Whether the second instance, which ended done, went through the work of
    # the first again, opened before it under another key. None where work is
    # tried again under its own key, whose one open instance takes it.
    again: Callable[[WorkflowInstance, WorkflowInstance], bool] | None = None
    # What speaks of a step that failed and declares no finding of its own,
    # which a workflow of a record declares so that no failure goes unsaid.
    finds: Found | None = None
    # The reasons of the record's own ``Degraded`` conditions its way
    # explains (a renewal, ``ExpiringSoon``): while it stands at a step its
    # finding speaks for them, and its health reads under way while that is.
    explains: frozenset[str] = frozenset()
    # The press an instance's page offers once it ended: what takes it back, or asks for it again; None for none.
    once_ended: Callable[[WorkflowInstance], Press | None] | None = None
    # What an open one did that nothing began to apply, which that press takes back then too; None once something did.
    takes_back: Callable[[WorkflowInstance], HeldBack | None] | None = None
    # The workflow the runs of its later steps are filed in, so it ends as one of those does; "" for none.
    beside: str = ""
    # What it has HQ queue as a preview of a head ends, where that waits for no one; {} for nothing.
    on_preview: Callable[[OperationRequest], dict[str, Any]] | None = None
    # What of its work goes with a setup the same commit brings; None for nothing.
    with_setup: WithSetup | None = None
    # What an open instance is called once nothing HQ reads says its way but its own work; "" for as that work is.
    called: Callable[[WorkflowInstance], str] | None = None
    # Whether its subjects run on a clock of their own (a timer's unit), so one
    # that runs or is due is at rest, and only one that failed is news.
    clocked: bool = False

    def __post_init__(self) -> None:
        if bare := [step.title for step in self.steps if not self._asks(step)]:
            raise ValueError(
                f"The steps {bare} of {self.name} wait on nobody: name what asks for each (StepSpec.asked), "
                "or how long it may stand under way (stalls_after)."
            )
        actions = [step.then.action for step in self.steps if step.then]
        if len(set(actions)) != len(actions):
            raise ValueError(f"Two steps of {self.name} say what follows one action of {actions}; one does.")
        if any(step.takes for step in self.steps) and self.press is _no_press and self.offering is None:
            raise ValueError(f"{self.name} has a step a press takes: declare when a subject offers it (press).")
        if strays := [name for name, each in self.examples.items() if each.at and each.at not in self.steps]:
            raise ValueError(f"The examples {strays} of {self.name} stand at a step it does not declare.")
        declares = any(finds is not None for finds in self._finds if not getattr(finds, "detects", None))
        if not self.record and (declares or self.explains):
            raise ValueError(f"{self.name} raises a finding, which is about a record it names none of.")
        if self.record and not self.finds and (bare := [step.title for step in self.steps if not step.finds]):
            raise ValueError(f"The steps {bare} of {self.name} say nothing should they fail: declare its finds.")

    def _asks(self, step: StepSpec[Subject]) -> bool:
        """Whether ``step`` names what asks for it (``StepSpec.asked``), or
        needs none: it is the person's or stalls, and no work of its starts any."""

        if step.takes or (step.then is None and (step.by == PERSON or step.stalls_after)):
            return True
        earlier = self.steps[: self.steps.index(step)]
        if isinstance(step.asked, StepSpec):
            return step.asked in earlier
        pressed = self.offering is not None or any(each.by == PERSON for each in self.steps)
        taken = {each.takes for each in self.steps if each.takes}
        return step.asked in {*taken, *((PERSON,) if pressed else ())}

    def of(self, subject: Subject, key: str = "") -> Sequence:
        """The way of ``subject``, whose key is ``key``, its steps' readers
        sharing every read (``projection_scope``). A page draws only a way
        read with its key, which its region's id comes from (``Sequence.anchor``)."""

        with projection_scope():
            press = self.press(subject)
            pressed = press.capability if press is not None else ""
            steps = tuple(step for step in (step.of(subject, pressed) for step in self.steps) if step is not None)
            ages = self.stands_on(subject) if self.stands_on is not None else ()
            unread = _unread(
                steps, [age.observed_at for age in ages if age is not None and age.stale and age.observed_at]
            )
        found = self._followed(
            Sequence(f"{self.name}:{key}", self.about(subject), unread or steps, unread=bool(unread))
        )
        yours = found.yours
        return replace(found, steps=tuple(step.awaited if step is yours else step for step in found.steps))

    def _followed(self, way: Sequence) -> Sequence:
        return replace(way, follows=self.follows if way.moves else "")

    def now(self, reader: Principal | None = None) -> Mapping[str, Subject]:
        """Each subject by its key, as ``reader`` may read it: with the held
        requests they may read, and with none where no reader is named, so
        what HQ derives for everyone (a finding, a row, an offer) says nothing
        of a hold. One read for each such set in a projection scope."""

        holds = self._holds(reader)

        def every() -> dict[str, Subject]:
            records, rows = self._records(None), {} if self.record else self.open()
            keys = dict.fromkeys((*records, *rows, *holds))
            found = {key: self._made(Filed(key, rows.get(key), holds.get(key), records.get(key))) for key in keys}
            return {key: subject for key, subject in found.items() if subject is not None}

        return read_once(f"sequences.{self.name}{_ids(holds)}", every)

    def _holds(self, reader: Principal | None) -> Holds:
        return holds_of(self.name, reader) if reader is not None and not self.record else {}

    def _records(self, filed: Filed | None) -> Mapping[str, Any]:
        if self.records is not None:
            return self.records(filed)
        return {each.key: each for each in enabled_resources() if each.kind == self.record} if self.record else {}

    def _made(self, filed: Filed) -> Subject | None:
        stands = filed.record or (not self.record and (filed.row or filed.held))
        return self.subject(filed) if stands else None

    def answer(self, sequence: Sequence, instance: str | WorkflowInstance) -> SequenceAnswer:
        """``sequence``, the way of ``instance``, as the API, MCP and its page say it."""

        at, yours = sequence.at, sequence.next
        key = sequence.key.partition(":")[2]
        audit = with_query(reverse("core:audit_list"), {"about": key}) if self.record else ""
        return {
            "key": sequence.key,
            "sequence": self.name,
            "about": sequence.about,
            "said": sequence.said,
            "at": at.title if at else None,
            "next": yours.title if yours else None,
            "live": sequence.live,
            "steps": [step.as_json() for step in sequence.steps],
            "audit": audit,
            "url": self.url(instance),
        }

    def flow(
        self, key: str, carries: Carried | None = None, finding: str = "", hands: Mapping[str, Any] | None = None
    ) -> Flow:
        """What an operation is queued with to be a step of this workflow's instance ``key``."""

        return Flow(self.name, key, carries, finding, hands or {})

    def instance(self, key: str, subject: Subject) -> str:
        """The key of the instance the subject ``key`` names is: what its
        work is filed under (``filed_as``), else its own key while HQ files none."""

        return (self.filed_as(subject) if self.filed_as is not None else "") or key

    def subject_of(
        self, instance: str, reader: Principal | None = None, row: WorkflowInstance | None = None
    ) -> tuple[str, Subject] | None:
        """The subject, and its key, whose work is filed under ``instance``,
        or whose key that is, as ``reader`` may read it (``now``), from what
        that one is read from alone, its ``row`` where that is read already;
        None for none now. Each press drawn on
        its row asks for it, so it is one read in a projection scope, as ``now`` is."""

        held = self._holds(reader).get(instance)

        def load() -> tuple[str, Subject] | None:
            stored = row or open_row(self.name, instance)
            return self._one(Filed(instance, stored if stored and stored.ended_at is None else None, held))

        return read_once(f"sequences.{self.name}.subject:{instance}:{held.pk if held is not None else ''}", load)

    def _one(self, filed: Filed) -> tuple[str, Subject] | None:
        records = self._records(filed)
        named = (filed.key, filed.key.rpartition("@")[0])
        key = next((key for key in named if key in records), filed.key)
        subject = self._made(replace(filed, record=records.get(key)))
        if subject is None or filed.key not in (key, self.instance(key, subject)):
            return None
        return key, subject

    def by_instance(self) -> Mapping[str, tuple[str, Subject]]:
        """Each subject and its key by what its work is filed under (``now``), for a walk over many instances."""

        return read_once(
            f"sequences.{self.name}.instances",
            lambda: {self.instance(key, subject): (key, subject) for key, subject in self.now().items()},
        )

    def waits_at(self, instance: str) -> bool:
        """Whether a subject waits on a person's press at ``instance`` now, as
        its finding draws that (``now``). Where that instance ended, its
        subject came back to it (a branch put back to an earlier head), and
        its page and its press are the subject's, never how that one ended."""

        found = self.by_instance().get(instance)
        return found is not None and self.of(found[1], found[0]).yours is not None

    def awaits(self, row: WorkflowInstance, held: ApprovalRequest) -> bool:
        """Whether ``row`` is open and still needs what ``held``, filed in it, asks (``needs``)."""

        subject = self.being(row, held) if row.ended_at is None else None
        return subject is not None and (self.needs is None or self.needs(subject, held.capability))

    def being(self, row: WorkflowInstance, held: ApprovalRequest | None = None) -> Subject | None:
        """The subject the open instance ``row`` is, read with ``held``; None where nothing says it now."""

        found = self._one(Filed(row.key, row, held))
        return found[1] if found is not None else None

    def carried_now(self, subject: Subject | None) -> Carried | None:
        """What ``subject`` carries as it stands now, while it can still be
        pressed, never as it stood when work was last filed."""

        return self.carries(subject) if self.carries is not None and subject is not None else None

    def live(self, row: WorkflowInstance, reader: Principal | None = None) -> Sequence:
        """The way of the open instance ``row`` as ``reader`` may read it,
        named for what it does now, or by the finding it was started from:
        said by its work alone, or by the request it was opened for, once
        nothing HQ reads says it (its record is gone), so its page always has one."""

        subject = self.being(row, self._holds(reader).get(row.key))
        if subject is not None and (sequence := self.of(subject, row.key)).steps:
            return replace(sequence, about=row.title or sequence.about)
        work = (Step(each.title, standing(each), by=HOST) for each in reversed(row.runs))
        asked = (Step(self.steps[0].title, approval_of(held), held=str(held.pk)) for held in row.requests[:1])
        newest = next(iter((*row.runs, *row.requests)), "")
        about = row.title or (self.called(row) if self.called is not None else "") or str(newest)
        return self._followed(Sequence(row.name, about, tuple(work) or tuple(asked)))

    def open(self) -> Mapping[str, WorkflowInstance]:
        """Each open instance of this workflow, by its key."""

        return open_rows().get(self.name, {})

    def presses(self, capability: str) -> bool:
        """Whether a press of ``capability`` may be a step of this workflow."""

        return self.offering is not None or any(step.takes == capability for step in self.steps)

    def offers(self, capability: str, reader: Principal, key: str = "") -> Mapping[str, tuple[Offer, ...]]:
        """Each instance offering a press of ``capability`` now, by its key,
        with each such press, as ``reader`` sees it, or only the one ``key``
        names; a subject filed under no key offers none. A request held in it
        withdraws none: a person's own press overtakes it (``approvals.overtake``)."""

        if self.offering is not None:
            return self.offering(capability, reader, key)
        return {
            each.key: (each.offer,)
            for each in self._pressed(capability, key=key)
            if each.yours and (self.filed_as is None or self.filed_as(each.subject))
        }

    def refusing(self, capability: str, call: Named | None = None, key: str = "") -> tuple[str, Refused] | None:
        """Why no instance offers a press of ``capability`` naming ``call``
        (any, for None) now, or not the one ``key`` names, in the words of the
        step that takes it, with the key of the instance that says so. None
        where one offers it, or none is of a subject with that press."""

        pressed = tuple(self._pressed(capability, call, key))
        if not pressed or any(each.yours for each in pressed):
            return None
        way = pressed[0].way
        takes = [step for step in self.steps if step.takes == capability]
        step = next((step for step in way.steps if any(each.declares(step) for each in takes)), way.at)
        if step is None:
            return None
        said = ended(dotted(step.said, step.standing.sentence))
        return pressed[0].key, Refused(said, settles=way.under_way)

    def _pressed(self, capability: str, call: Named | None = None, key: str = "") -> Iterator[_Pressed[Subject]]:
        """Each subject whose press is of ``capability`` naming ``call`` (any,
        for None), or only the one whose work is filed under ``key``: the one
        reading of whose turn a press is."""

        if self.press is _no_press:
            return
        every = filter(None, (self.subject_of(key),)) if key else self.now().items()
        for each, subject in every:
            press, filed = self.press(subject), self.instance(each, subject)
            if press is None or press.capability != capability or key not in ("", filed):
                continue
            offer = integration_specs.Offer(capability, press.target or each)
            if call is None or offer.takes(call):
                way = self.of(subject, each)
                yield _Pressed(filed, subject, offer, way, self._yours(way, capability))

    def _yours(self, sequence: Sequence, capability: str) -> bool:
        """Whether ``sequence`` waits on the person's press of ``capability``
        now: the step that takes it is theirs, and no work moves the way
        meanwhile (``Sequence.yours``). What its finding draws and what its
        instance offers are both this."""

        step = sequence.yours
        declared = self.declared(step) if step is not None else None
        return declared is not None and declared.takes == capability

    def press_url(self, key: str, capability: str, target: Named = "", **query: str | tuple[str, ...]) -> str:
        """The one link to the form of ``capability`` pressed for the instance
        ``key``: it names that instance, which the form opens holding and
        files the work it starts under (``filed_for``)."""

        named = dict(target) if isinstance(target, Mapping) else {}
        return command_url(capability, "" if named else str(target), **named, **query, **self.naming(key))

    def naming(self, key: str) -> dict[str, str]:
        """What a press's address carries to name the instance ``key`` it belongs to."""

        return {INSTANCE: f"{self.name}:{key}"}

    def pressing(
        self,
        key: str,
        capability: str,
        target: str | Mapping[str, str] = "",
        *,
        posted: bool = False,
        sends: Mapping[str, str] = frozendict(),
        intent: str = "",
    ) -> Press:
        """The press of ``capability`` a finding offers for the instance
        ``key``: its form (``press_url``), or, ``posted`` from its row or
        where it ``sends`` all its command asks, the route its command is
        reached at, which files it there just the same."""

        return Press(capability, target, self.naming(key), form=not (posted or sends), sends=sends, intent=intent)

    def offered(self, instance: str, row: WorkflowInstance | None = None) -> tuple[Press, ...]:
        """The press ``instance`` waits on, filed there, where the step it
        stands at is the person's: what its row offers, whichever finding is that row."""

        if (found := self.subject_of(instance, row=row)) is None:
            return ()
        key, subject = found
        press = self.press(subject)
        if press is None or not self._yours(self.of(subject, key), press.capability):
            return ()
        return (replace(press, given={**press.given, **self.naming(instance)}), *self._beside(subject))

    def _beside(self, subject: Subject) -> tuple[Press, ...]:
        found = self.rejects(subject) if self.rejects is not None else None
        return (found,) if found is not None else ()

    def rules(self) -> tuple[FindingRule, ...]:
        """A finding rule for each finding it raises (``finds``); one another module raises is that module's."""

        return tuple(self._rule(finds) for finds in self._finds if isinstance(finds, Finds))

    @property
    def _finds(self) -> tuple[Found | None, ...]:
        return tuple(dict.fromkeys((self.finds, *(step.finds for step in self.steps))))

    def _rule(self, finds: Finds) -> FindingRule:
        def detect(estate: finding_model.FindingEstate) -> tuple[finding_model.Finding, ...]:
            records = estate.by_key()
            found = (
                self._found(key, subject, held, finds)
                for key, subject in self.now().items()
                if (held := records.get(key)) is not None
            )
            return tuple(finding for finding in found if finding is not None)

        return finding_model.FindingRule(
            finds.rule,
            finds.title,
            finds.levels,
            finds.detects or detect,
            remedy=finds.remedy,
            clears=finds.clears,
            gathered=True,
        )

    def _found(self, key: str, subject: Subject, held: Held, finds: Finds) -> Finding | None:
        """The finding ``finds`` of ``subject``, whose record is ``held``, on
        the node the map draws it on, while it stands at a step that raises
        it; a step that is the person's offers its press."""

        lines = self.raised(key, subject)
        if lines is None or lines.finds is not finds:
            return None
        at = lines.step
        since = at.standing.since
        own = self.press(subject)
        press = own if own is not None and self._yours(lines.sequence, own.capability) else None
        # The row holds the press, so it says what its reader weighs before it too.
        now = self.carried_now(subject) if press else None
        weighed = now.weighed if now else ()
        # What it names (the servers that load a file) is in its detail, each with its page: a phone cuts the line.
        names = ((each.label, one.line) for each in weighed if each.label in NAMED_WHOLE for one in each.each)
        # The line says what asks to be read and why; all else it weighs is read in its open row.
        leads = [each.answer.beside(each.label) for each in weighed if each.tone]
        rest = tuple(
            (each.label, str(dotted(each.said, each.because)))
            for each in weighed
            if not each.tone and not (each.each and each.label in NAMED_WHOLE)
        )
        why = at.standing.sentence
        # A reason one of them says already is said once.
        why = "" if any(restates(said, why, inside=True) for said in leads) else why
        tells = tuple(self.tells(subject)) if press and self.tells is not None else ()
        lead = self.opens(self.instance(key, subject))
        mends = finds.mends(at) if finds.mends and lines.failed else None
        remedy = mends or finds.remedy
        # A press decided on a page of its own (a preview's) leads there, by the control its remedy names.
        if press and at.standing.url and isinstance(remedy, Yours):
            lead = finding_model.opens(remedy.step.label, at.standing.url)
        return finding_model.Finding(
            **held.placed,
            claim=lines.claim,
            crossed=finds.levels[1 if lines.failed else 0],
            gist=str(dotted(*leads, why)) if weighed else lines.explanation,
            evidence=(*lines.facts, *tells, *rest, *names),
            primary=lead,
            steps=(
                self.pressing(
                    self.instance(key, subject),
                    press.capability,
                    press.target or key,
                    sends=press.sends,
                    intent=press.intent,
                ),
                *self._beside(subject),
            )
            if press
            else (),
            since=since,
            instance=f"{self.name}:{self.instance(key, subject)}",
            remedy=mends,
            notice=finding_model.Notice(finds.notice(subject)) if finds.notice and not lines.failed else None,
        )

    def opens(self, instance: str | WorkflowInstance) -> ActionLink:
        """What opens ``instance``, the one way anything does: its page (``url``)."""

        return finding_model.opens(OPEN, self.url(instance))

    def url(self, instance: str | WorkflowInstance) -> str:
        """The one page of ``instance``, its row or its key: its row's, by the
        id it keeps for good, or by its key while no work is, where only
        those who may read a request in it are told of its row. One
        that is its record (a unit, a deploy) has its record's page, which
        stands as long and draws its way and its history already; one a
        record goes through again under another key (``filed_as``, each head
        of a playbook) has its own."""

        if isinstance(instance, str):
            key, row = instance, self.open().get(instance)
            row = row if row is not None and row.runs else None
        else:
            key, row = instance.key, instance
        if self.record and self.filed_as is None:
            return entity_link("resource", key).url
        return reverse("jobs:workflow", kwargs={"key": str(row.pk) if row is not None else f"{self.name}:{key}"})

    def declared(self, step: Step) -> StepSpec[Subject] | None:
        """``step`` as declared; None for one kept by a name no step has now."""

        return next((each for each in self.steps if each.declares(step)), None)

    def lines(self, sequence: Sequence) -> Lines | None:
        """What a subject's way, ``sequence``, says where a finding speaks of
        it: by the step it stands at, else its last once HQ moved it through
        every step; None for a way with no step, or one done that nothing moved."""

        step = sequence.at or (sequence.steps[-1] if sequence.at_work else None)
        if step is None:
            return None
        declared = self.declared(step)
        finds = (declared and declared.finds) or (self.finds if step.standing.state == FAILED else None)
        return Lines(sequence, step, declared.stalls_after if declared is not None else None, finds)

    def raised(self, key: str, subject: Subject) -> Lines | None:
        """What the way of ``subject`` says while it stands at a step whose
        finding it raises itself (``Finds``); None while it raises none."""

        lines = self.lines(self.of(subject, key))
        if (
            lines is None
            or lines.sequence.at is None
            or lines.sequence.unread
            or lines.step.turned_down
            or not isinstance(finds := lines.finds, Finds)
        ):
            return None
        return None if lines.step.until is not None and not finds.waiting else lines

    def explaining(self, resource: ManagedResource) -> Subject | None:
        """The subject that is ``resource``, where its way explains every
        ``Degraded`` condition the record holds (``explains``); None where it
        holds none, or one its way does not explain."""

        reasons = {str(condition.get("reason", "")) for condition in holding(resource.conditions, DEGRADED)}
        return self.now().get(resource.key) if reasons and reasons <= self.explains else None


def one_at_a_time(
    workflow: str, key: str, *, reverses: Callable[[OperationRequest], bool] | None = None
) -> HeldBack | None:
    """Refuse a change of what ``key`` names while another of it is under
    way or waits on a decision: each names what it replaces, which the one before has yet to settle.
    One that ``reverses`` work nothing began to apply is let through, and answered what it takes back."""

    row, spec = open_rows().get(workflow, {}).get(key), named(workflow)
    if row is None or not row.runs or spec is None:
        return None
    back = spec.takes_back(row) if spec.takes_back is not None else None
    if back is not None and reverses is not None and reverses(back.work):
        return back
    way = spec.live(row)
    if way.at is not None and not way.stopped:
        first = {"change": [way.about], "stands": [way.said], "workflow": [spec.url(row)]}
        raise PolicyError("Another change to this is still running. Try again when it ends.", details=first)
    return None


def _ids(holds: Holds) -> str:
    """What sets one reading of a workflow apart from another: the requests it was read with."""

    return "".join(f":{held.pk}" for held in holds.values())


def after(work: OperationRequest) -> Then | None:
    """What ``work`` starts, as the step of its instance's workflow that it is declares it; None for nothing."""

    spec = named(work.instance.workflow) if work.instance is not None else None
    steps = spec.steps if spec is not None else ()
    return next((step.then for step in steps if step.then and step.then.action == work.action), None)


def named(name: str) -> SequenceSpec[Any] | None:
    """The workflow called ``name``, None where none is."""

    found = [spec for spec in declared() if spec.name == name]
    if len(found) > 1:
        raise ValueError(f"Two workflows are named {name!r}; one is.")
    return found[0] if found else None


def offered(instance: str) -> tuple[Press, ...]:
    """The press the instance of that name, as ``<workflow>:<key>``, waits on (``SequenceSpec.offered``)."""

    name, _, key = instance.partition(":")
    return spec.offered(key) if (spec := named(name)) is not None else ()


def lines_of(instance: str) -> Lines | None:
    """What the way of the subject ``instance`` names, as ``<workflow>:<key>``, says now; None for none."""

    name, _, key = instance.partition(":")
    spec = named(name)
    found = spec.by_instance().get(key) if spec is not None else None
    return spec.lines(spec.of(found[1], found[0])) if spec is not None and found is not None else None


def own_flow(work: OperationRequest | ApprovalRequest) -> Flow | None:
    """The instance of its own that work no other workflow takes is (``SequenceSpec.asks``)."""

    return next((Flow(spec.name, str(work.pk)) for spec in declared() if spec.asks), None)


def declared() -> tuple[SequenceSpec[Any], ...]:
    """Every workflow the host's domains and the installed extensions declare."""

    return (*host_specs("sequences"), *plugin_sequences())


def with_setup() -> WithSetup:
    """What goes with a setup, of the one workflow that declares it."""

    return next((spec.with_setup for spec in declared() if spec.with_setup is not None), WithSetup())
