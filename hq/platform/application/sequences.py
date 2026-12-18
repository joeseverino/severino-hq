"""A workflow that crosses outside systems, declared once as the steps it
goes through in order (``SequenceSpec``): each step read from the one record
that holds its state, and moved on by the person or by a provider HQ admits,
named by its key. A declaration turns its subject into a ``Sequence``, the
one value the card, the queue, a finding, the API and MCP read (``read``,
``answer``), and the ``steps`` part draws. Each step stands as asked-for work
does (``asks.Standing``), so a step done, under way, failed or waiting reads
and colors the same wherever one is drawn. A step keeps no state of its own:
it is what its reader finds in a record HQ already keeps. A domain declares
its workflows as it declares its commands, through its integration's
``sequences``."""

import hashlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, Final, TypedDict

lazy from hq.domains.control_plane.models import ApprovalRequest, Filing, OperationRequest
lazy from hq.domains.control_plane.provider_adapters import CONNECTIONS, INBOUND, OBSERVATIONS

from .answer_clock import reached
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing, StandingAnswer
from .conditions import DEGRADED, holding
from .describe import Describe
from .entity_links import EntityLink, declared_link, provider_label
from .findings.steps import Do, Does, Remedy, Yours
from .labels import capfirst, dotted, lower_first, restates
from .record_errors import PolicyError, worded
from .tone import Tone
from .ui import ended
lazy from .command_routes import command_reach, command_url
lazy from .domains import host_specs
lazy from .entity_links import entity_link
lazy from .findings.model import Finding, FindingEstate, FindingRule, Held, Notice, opens, records_by_part
lazy from .infrastructure import enabled_resources
lazy from .moments import Span, when, when_at
lazy from .plugins import plugin_sequences
lazy from .projection import projection_scope, read_once
lazy from .references import Kind
lazy from .resource_operations import serialize_operation
lazy from .routes import reverse
lazy from .security import cli_principal
lazy from .topology import derive_topology
lazy from .url_query import with_query
lazy from .work_runs import operation_name, run_url, standing as work_standing

if TYPE_CHECKING:
    from hq.domains.control_plane.models import ManagedResource

    from .findings.model import Finding as Raised
    from .integration_specs import Named
    from .security import Principal
    from .workflow_contracts import ActionLink

# What a step queues once the operation it asked ends, however it ended:
# handed that operation and what it carries, the record of what it queued.
type FollowOn = Callable[[Any, dict[str, Any]], dict[str, Any]]
# The key of what an operation carries that names the workflow it follows on in.
SEQUENCE: Final = "sequence"
# The mover of a step that is the person's to take; every other mover is a
# provider, by the key HQ admits it under.
PERSON: Final = "person"
# What a step says once it has stood under way past its ``stalls_after``.
STALLED: Final = "Stalled"
# What a step says while it waits, unless its declaration words its wait.
# The states a step stands at while it is not done, and those it may stall in.
_OPEN = (IDLE, QUEUED, RUNNING, FAILED)
_UNDER_WAY = (IDLE, QUEUED, RUNNING)
# The mark a part is drawn with, by how it stands.
_MARKS = {DONE: "check-circle", FAILED: "x-circle", RUNNING: "clock", QUEUED: "clock", IDLE: "circle"}


def _admitted(mover: str) -> bool:
    providers = {spec.provider for spec in OBSERVATIONS.values()} | CONNECTIONS.keys() | INBOUND.keys()
    return mover == PERSON or mover in providers


class PartAnswer(TypedDict):
    title: Annotated[str, Describe("What it is, in the words its page shows.")]
    standing: StandingAnswer
    by: Annotated[str, Describe("Who moves it on: `person`, or the key of the provider HQ admits.")]
    told: Annotated[bool, Describe("Whether an event told HQ how it stands since its record was last read.")]


class StepAnswer(PartAnswer):
    parts: Annotated[list[PartAnswer], Describe("What it is made of, such as each check; empty for none.")]


class SequenceAnswer(TypedDict):
    """One subject's way through a declared workflow, as its page draws it."""

    key: Annotated[str, Describe("`<workflow>:<subject>`, the key to read one by.")]
    sequence: Annotated[str, Describe("The workflow's name, such as `app_update` or `deploy`.")]
    about: Annotated[str, Describe("What the subject's way is of, in the words its page leads with.")]
    said: Annotated[str, Describe("Its status and the operator's next step, as its page's first line.")]
    at: Annotated[str | None, Describe("The current step's title. Null once every step is done.")]
    next: Annotated[str | None, Describe("The title of the step that is the person's to take; null for none.")]
    live: Annotated[bool, Describe("Whether a step is under way. Read again until it ends.")]
    steps: Annotated[list[StepAnswer], Describe("Each step in order, with the state its own record gives.")]
    audit: Annotated[str, Describe("The audit log narrowed to its subject's record; empty where it names none.")]


@dataclass(frozen=True, slots=True)
class Step:
    """One step: its title, how it stands (its word, its sentence and the
    page that holds it), the parts it is made of (each check, each app), who
    moves it on, and whether an event told HQ how it stands since its record
    was last read, which that record's next read replaces."""

    title: str
    standing: Standing
    parts: tuple[Step, ...] = ()
    by: str = PERSON
    told: bool = False
    # The moment it waits for (``Read.until``) while that is still to come.
    until: datetime | None = None

    @property
    def done(self) -> bool:
        return self.standing.state == DONE

    @property
    def live(self) -> bool:
        """Whether it or a part of it is under way, so what draws it asks again until it ends."""

        return self.standing.live or any(part.live for part in self.parts)

    @property
    def mark(self) -> str:
        return _MARKS[self.standing.state]

    @property
    def opens(self) -> bool:
        """Whether a part of it failed, so its parts are drawn open: what the person must see first."""

        return any(part.standing.state == FAILED for part in self.parts)

    @property
    def said(self) -> str:
        """Its title and its word, as a card's line and a finding's claim say them: ``Checks running``."""

        return f"{self.title} {lower_first(self._word)}".rstrip()

    @property
    def _word(self) -> str:
        """Its word as said beside its title, which it never says again:
        "Merge refused" of Merge is "Refused"."""

        label = str(self.standing.label)
        if not restates(label, self.title, opening=True):
            return label
        return capfirst(" ".join(label.split()[len(self.title.split()) :]))

    @property
    def words(self) -> str:
        """Its word where its mark does not say it: none once done, and none
        that only names its state."""

        own = replace(self.standing, word="").label
        return "" if self.done or str(self.standing.label) == str(own) else self._word

    @property
    def line(self) -> str:
        """What it says beyond its mark as one line, where it folds its parts under it."""

        return str(dotted(self.words, self.detail))

    @property
    def detail(self) -> str:
        """Its sentence and what its work said, then who told HQ of it while an event says more than the last read."""

        return str(dotted(self.standing.note, self.standing.stated, self.told_by))

    @property
    def told_by(self) -> str:
        """Who told HQ how it stands, while an event says more than its last read; "" otherwise."""

        return f"told by {provider_label(self.by)}" if self.told else ""

    @property
    def link(self) -> EntityLink | None:
        """Its title as a link to the page that holds it, None where none does."""

        return declared_link(self.title, self.standing.url) if self.standing.url else None

    @property
    def words_link(self) -> EntityLink | None:
        """Its words as a link to the page that holds it, where it says any and one does."""

        return declared_link(self.words, self.standing.url) if self.standing.url and self.words else None

    @property
    def part(self) -> PartAnswer:
        return {"title": self.title, "standing": self.standing.as_json(), "by": self.by, "told": self.told}

    def as_json(self) -> StepAnswer:
        """It as the API and MCP answer it, the same the page draws."""

        return {**self.part, "parts": [part.part for part in self.parts]}


@dataclass(frozen=True, slots=True)
class Sequence:
    """One subject's way through a workflow: its key (``<workflow>:<subject>``),
    what it is of, each step in order, and the read set a page asks again on
    while a step is under way."""

    key: str
    about: str
    steps: tuple[Step, ...]
    follows: str = ""

    @property
    def anchor(self) -> str:
        """Its region's id on any page that draws it, so two ways on one page are each found alone."""

        return f"sequence-{hashlib.sha256(self.key.encode()).hexdigest()[:12]}"

    @property
    def at(self) -> Step | None:
        """The step it stands at: the first that failed, else the first not
        done; None once every step is."""

        failed = next((step for step in self.steps if step.standing.state == FAILED), None)
        return failed or next((step for step in self.steps if not step.done), None)

    @property
    def next(self) -> Step | None:
        """The one step that is the person's to take: the first not done they move."""

        return next((step for step in self.steps if not step.done and step.by == PERSON), None)

    @property
    def live(self) -> bool:
        return any(step.live for step in self.steps)

    @property
    def under_way(self) -> bool:
        """Whether it stands at a step that has not failed: on its way, nothing wrong."""

        return self.at is not None and self.at.standing.state != FAILED

    @property
    def at_work(self) -> bool:
        """Whether HQ or a provider is moving it now, or moved it, so nothing is
        asked of anyone: the person's steps are done and none failed, or the one
        they pressed is under way."""

        at = self.at
        ended = self.next is None and (at is None or at.standing.state != FAILED)
        return bool(self.steps) and (ended or (at is not None and at.by == PERSON and at.live))

    @property
    def yours(self) -> Step | None:
        """The step whose press a page offers the person now: their next,
        while nothing is at work on it; None while work stands."""

        return None if self.at_work else self.next

    @property
    def later(self) -> tuple[Step, ...]:
        """The steps it has not reached: waiting, neither the one it stands at
        nor the person's to take, so their place in the order says all of it."""

        at, yours = self.at, self.yours
        return tuple(step for step in self.steps if step.standing.state == IDLE and step not in (at, yours))

    @property
    def said(self) -> str:
        """Where it stands and the person's next step, each in its few words,
        as a finding and an answer say them: ``Checks running. Approve:
        waiting on run 0a1b2c3d.``; its last step once every step is done.
        What each says beyond its word is its step's, never repeated here,
        and a next step with a sentence of its own (why its press waits, what
        it does) says itself in its line, beside its press."""

        at, yours = self.at or (self.steps[-1] if self.steps else None), self.next
        if at is None:
            return ""
        lines = (
            at.said if at is not yours else "",
            f"{yours.title}: {lower_first(yours.standing.label)}"
            if yours and yours.standing.label and not yours.standing.note
            else "",
        )
        return " ".join(ended(line) for line in lines if line)


@dataclass(frozen=True, slots=True)
class Read:
    """What a step's reader says of it: how it stands, its parts, whether an
    event told it, whether the subject makes the step the person's, and the
    moment it waits for, before which it stands idle until then."""

    standing: Standing
    parts: tuple[Step, ...] = ()
    told: bool = False
    yours: bool = False
    until: datetime | None = None
    # The moment its record was read, as of which its wait and its stall are judged; None for now.
    as_of: datetime | None = None
    # The provider that moves the step for this subject, where that varies by
    # subject (the provider that sent an event); "" for the step's declared one.
    by: str = ""

    def __post_init__(self) -> None:
        if self.by and not _admitted(self.by):
            raise ValueError(f"A step is moved by {self.by!r}, which is no admitted provider.")

    def reached(self, moment: datetime) -> bool:
        """Whether ``moment`` had come when the record was read: a fact of the
        record, which holds no answer on the clock. Held until a moment that
        passed after the read, an answer would be spent before it was stored."""

        return self.as_of >= moment if self.as_of is not None else reached(moment)


def held_step(approval_id: object, since: datetime | None = None) -> Read:
    """A step a request held for a person asks for: "Asked", linked to that request."""

    entry = reverse("core:approval_entry", kwargs={"approval_id": approval_id})
    return Read(Standing(IDLE, since=since, word="Asked", url=entry))


@dataclass(frozen=True, slots=True)
class Lines:
    """What a subject's way says where a finding speaks of it, the one wording
    of a way every finding reads (``SequenceSpec.lines``): the step it is said
    by (the one it stands at, else its last once HQ moved it through them all)."""

    sequence: Sequence
    step: Step
    # How long the step may stand under way before it stalls; None where it never does.
    stalls_after: timedelta | None = None
    # The finding that speaks of the step as it stands (``StepSpec.finds``,
    # else the workflow's once it failed); None for none.
    finds: Found | None = None

    @property
    def failed(self) -> bool:
        return self.step.standing.state == FAILED

    @property
    def claim(self) -> str:
        return self.step.said

    @property
    def explanation(self) -> str:
        """What the step says beyond its word in HQ's words, as a sentence; ""
        where it says nothing more. What its work said is a fact (``facts``)."""

        return ended(dotted(self.step.standing.note, self.step.told_by))

    @property
    def under_way(self) -> Standing | None:
        """How the work moving it stands while that is under way, which its card asks again on until it ends."""

        return self.step.standing if self.step.live and self.sequence.at_work else None

    @property
    def stopped(self) -> tuple[tuple[str, Any], ...]:
        """The step it stopped at, failed or last once moved, as a fact linked to the page that holds it."""

        if not (self.failed or (self.sequence.at_work and not self.sequence.live)):
            return ()
        said = self.step.standing
        return ((self.step.title, declared_link(said.label, said.url) if said.url else ended(said.label)),)

    @property
    def facts(self) -> tuple[tuple[str, Any], ...]:
        """What the step's work said in its own words, since when it stands at
        its step, and how long it may before it stalls."""

        said = self.step.standing
        since = said.since
        return (
            *(((self.step.title, said.stated),) if said.stated else ()),
            *((("Since", when(since)),) if since else ()),
            *((("Stalls after", Span(self.stalls_after)),) if self.stalls_after and not self.failed else ()),
        )


# What a person does about work HQ or a provider carries on its own.
UNLESS_STALLED: Do = Do("Nothing, unless it stalls: then open it and read why.", label="Open run")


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
    notice: Callable[[Any], str] | None = None
    # Whether it is raised while the step waits for its moment (``Read.until``).
    waiting: bool = True
    # The rules whose findings on the same record it says more of (``FindingRule.subsumes``).
    subsumes: tuple[str, ...] = ()


# The finding that speaks of a step: one the workflow raises, or the name of
# the rule another module raises about the same record (``github-waiting``).
type Found = Finds | str


@dataclass(frozen=True, slots=True)
class StepSpec[Subject]:
    """One step as its workflow declares it: its title, the reader of the one
    record it stands on, and who moves it on, which a reader may say is the
    person (``Read.yours``) where the subject makes the step theirs."""

    title: str
    # None where the subject's way does not pass through the step.
    reads: Callable[[Subject], Read | None]
    by: str
    # What it waits for while it stands at it idle with no word, where its
    # place in the order does not say it (``Once it is due``); "" for none.
    waiting: str = ""
    # The press that takes it, so it is the person's only while the subject
    # offers that press (``SequenceSpec.press``); "" for a step no press takes.
    takes: str = ""
    # How long it may stand under way since its standing began before it
    # reads failed, ``STALLED``; None for a step that never stalls.
    stalls_after: timedelta | None = None
    # The finding that speaks of a subject standing at it; None for the
    # workflow's, which speaks only once it failed.
    finds: Found | None = None
    # Whether the subject's way passes through it, where only some subjects'
    # do (the kinds it applies to); None for every subject's.
    applies: Callable[[Subject], bool] | None = None
    # What asks for it, where the person does not move it and it never
    # stalls: an earlier step of its workflow, whose end HQ moves it on from;
    # the action whose operation queues it as it starts or ends (a key of its
    # workflow's ``starts`` or ``follow_ons``); a press a step takes; or
    # ``PERSON``, the person's press or decision, where its workflow has one.
    asked: StepSpec[Subject] | str = ""

    def __post_init__(self) -> None:
        if not _admitted(self.by):
            raise ValueError(f"The step {self.title!r} is moved by {self.by!r}, which is no admitted provider.")

    def of(self, subject: Subject, press: str = "") -> Step | None:
        """Its step for ``subject``, whose one press is ``press``."""

        if (self.applies is not None and not self.applies(subject)) or (read := self.reads(subject)) is None:
            return None
        standing, until = (
            read.standing,
            read.until if read.until is not None and not read.reached(read.until) else None,
        )
        if until is not None:
            standing = replace(standing, state=IDLE, word=f"Until {when_at(until)}")
        elif (
            self.stalls_after
            and standing.state in _UNDER_WAY
            and standing.since
            and read.reached(standing.since + self.stalls_after)
        ):
            stood = f"{standing.label} for more than {Span(self.stalls_after)}"
            standing = replace(standing, state=FAILED, word=STALLED, note=str(dotted(stood, standing.note)))
        if standing.state == IDLE and not standing.word and self.waiting:
            standing = replace(standing, word=self.waiting)
        yours = read.yours and self.takes == press
        return Step(self.title, standing, read.parts, PERSON if yours else read.by or self.by, read.told, until)


@dataclass(frozen=True, slots=True)
class Example:
    """A subject a seed leaves at one step: the seed by its name
    (``hq.platform.core.seeds``), the subject's key (the key its work is
    filed under, once that work moved the subject on), and the step it stands at
    with the state it stands in there; no step once every step is done; and
    the step whose press its pages offer there (``Sequence.yours``), None for
    none; and where its row is on Needs you."""

    seed: str
    key: str
    at: StepSpec[Any] | None = None
    state: str = ""
    yours: StepSpec[Any] | None = None
    # The group of Needs you its one row stands under there (``decisions.Doing``), "" where it has none.
    row: str = ""

    def __post_init__(self) -> None:
        if (self.at is None) != (self.state == "") or (self.at is not None and self.state not in _OPEN):
            raise ValueError(f"An example stands at a step in one of {_OPEN}, or at none once all are done.")


@dataclass(frozen=True, slots=True)
class Flow:
    """The workflow an operation is queued as a step of, by its name, and the
    keys HQ files it under there (``Filing``)."""

    sequence: str
    keys: tuple[str, ...]


def file_in(work: OperationRequest | ApprovalRequest, flows: Iterable[Flow]) -> None:
    """File ``work``, an operation or a held request, under each key of each
    of ``flows``, once each; a held request in none, as ``SequenceSpec.asks`` says."""

    filed = dict.fromkeys((flow.sequence, key) for flow in flows for key in flow.keys)
    if not filed and isinstance(work, ApprovalRequest):
        filed = dict.fromkeys((spec.name, str(work.pk)) for spec in declared() if spec.asks)
    target = {"operation": work} if isinstance(work, OperationRequest) else {"approval": work}
    Filing.objects.bulk_create(Filing(**target, sequence=sequence, key=key) for sequence, key in filed)


# The query a link HQ built names the workflow instance its press belongs to
# by, as ``<workflow>:<key>`` (``SequenceSpec.press_url``).
INSTANCE: Final = "flow"
# What a press is refused with when the instance its link names no longer offers it.
STALE_INSTANCE: Final = "This press is no longer offered where it was opened. Start again from that page."
# What a press is refused with while the work its step asked is under way, which ends by itself.
UNDER_WAY: Final = worded(
    "The work this step asks is already under way; details.holding is that work. Ask again once it ends."
)


def _aimed(aim: Named, call: Named) -> bool:
    """Whether a call that names ``call`` is the press that names ``aim``: its
    target, or every field the press names, a list in any order; any call,
    where the press names nothing."""

    def same(one: object, other: object) -> bool:
        if isinstance(one, tuple | list) and isinstance(other, tuple | list):
            return {str(each) for each in one} == {str(each) for each in other}
        return one == other

    if isinstance(aim, Mapping):
        # A dotted name fills a field of a nested object, which a call never names (``capabilities.named_by``).
        named = ((name, value) for name, value in aim.items() if "." not in name)
        return not aim or (isinstance(call, Mapping) and all(same(value, call.get(name)) for name, value in named))
    return aim == call


def filed_for(capability: str, call: Named, reader: Principal, instance: str = "") -> tuple[Flow, ...]:
    """The workflow instances a call of ``capability`` that names ``call`` is
    the press of, as ``reader`` sees them: the one ``instance`` names, where a
    link HQ built named one, refused unless it offers that press now; else,
    of each workflow that takes the press, its one instance that offers it,
    and none where several do, so work is never filed under a guess. What an
    asker sends is never read, so no asker files work where HQ offered none."""

    if instance:
        spec, key, aim = _offer(instance, capability, reader)
        if not _aimed(aim, call):
            raise PolicyError(STALE_INSTANCE)
        return (spec.flow(key),)
    found: list[Flow] = []
    for spec in declared():
        if spec.presses(capability):
            keys = [key for key, aim in spec.offers(capability, reader).items() if _aimed(aim, call)]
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
    aim = spec.offers(capability, reader, key).get(key) if spec is not None and spec.presses(capability) else None
    if spec is None or aim is None:
        if spec is not None and spec.presses(capability):
            spec.refuse_under_way(capability, None, key)
        raise PolicyError(STALE_INSTANCE)
    return spec, key, aim


def taken_by(capability: str) -> SequenceSpec[Any] | None:
    """The workflow one of whose steps ``capability`` is the press of, whose
    form is opened only from that step; None for a press no step takes."""

    return next((spec for spec in declared() for step in spec.steps if step.takes == capability), None)


def _no_press(_subject: object) -> Does | None:
    """The press of a subject whose workflow offers none."""

    return None


@dataclass(frozen=True, slots=True)
class SequenceSpec[Subject]:
    """A workflow declared once: its steps in order, what a subject is said
    as, each subject by its key, and the subjects its examples leave at each
    step, which the walk of every seed checks (``test_seeds``) and each page draws."""

    name: str
    steps: tuple[StepSpec[Subject], ...]
    about: Callable[[Subject], str]
    # Each subject on its way, or that was, by its key, now: one read for them
    # all. A workflow of records declares ``subject`` instead.
    subjects: Callable[[], Mapping[str, Subject]] | None = None
    examples: Mapping[str, Example] = field(default_factory=dict)
    # The one press a subject offers, on its key where it names no target,
    # which only the step that takes it (``StepSpec.takes``) makes the person's.
    # A field's default, never a bare class attribute, which reads as a method.
    press: Callable[[Subject], Does | None] = field(default=_no_press)
    # What a step queues once the operation it asked ends, by that
    # operation's action: handed the operation and what it carries (its
    # ``then``), it answers what it queued (``resource_operations.follow``).
    follow_ons: Mapping[str, FollowOn] = field(default_factory=dict)
    # What a step asks for as the operation it asked starts, by that
    # operation's action, handed the same (``resource_operations.follow``).
    starts: Mapping[str, FollowOn] = field(default_factory=dict)
    # The read set (``core.live``) a page asks again on while a step is under way.
    follows: str = "estate"
    # The kind of record each subject is, by its key, where one is: its page
    # draws the subject's way, its health reads under way while that is,
    # and a step's finding is about it.
    record: str = ""
    # The subject each enabled record of that kind is, under the record's key.
    subject: Callable[[ManagedResource], Subject] | None = None
    # The key a subject's operations are filed under (``flow``), where its steps are operations.
    filed_as: Callable[[Subject], str] | None = None
    # Each instance offering a press of a capability now, by its key, with
    # what its form opens holding, as a reader sees it, where its instances
    # are not its subjects (a finding a run is started from): the one a key
    # names alone where one does; None to read it from each subject's ``press``.
    offering: Callable[[str, Principal, str], Mapping[str, Named]] | None = None
    # The key of the instance a finding another module raises is the row of,
    # "" for none; None for a workflow of records, whose own findings are its rows.
    row_of: Callable[[Raised], str] | None = None
    # The row an instance is drawn as in place of its way's (a held request's ask).
    draws: Callable[[Subject], Raised | None] | None = None
    # The step the newest work filed in an instance stands as once its
    # subject is gone (an applied update); None where it ends with its subject.
    moved_on: StepSpec[Subject] | None = None
    # Whether each held request no other workflow takes is an instance of it (``file_in``).
    asks: bool = False
    # What speaks of a step that failed and declares no finding of its own,
    # which a workflow of a record declares so that no failure goes unsaid.
    finds: Found | None = None
    # The reasons of the record's own ``Degraded`` conditions its way
    # explains (a renewal, ``ExpiringSoon``): while it stands at a step its
    # finding speaks for them, and its health reads under way while that is.
    explains: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if bare := [step.title for step in self.steps if not self._asks(step)]:
            raise ValueError(
                f"The steps {bare} of {self.name} wait on nobody: name what asks for each (StepSpec.asked), "
                "or how long it may stand under way (stalls_after)."
            )
        if any(step.takes for step in self.steps) and self.press is _no_press and self.offering is None:
            raise ValueError(f"{self.name} has a step a press takes: declare when a subject offers it (press).")
        if (self.subjects is None) == (self.subject is None) or (self.subject and not self.record):
            raise ValueError(f"{self.name} declares its subjects, or its record and the subject each one is.")
        if strays := [name for name, each in self.examples.items() if each.at and each.at not in self.steps]:
            raise ValueError(f"The examples {strays} of {self.name} stand at a step it does not declare.")
        declares = self.finds or any(step.finds for step in self.steps) or self.explains
        if not self.record and declares:
            raise ValueError(f"{self.name} raises a finding, which is about a record it names none of.")
        if self.record and not self.finds and (bare := [step.title for step in self.steps if not step.finds]):
            raise ValueError(f"The steps {bare} of {self.name} say nothing should they fail: declare its finds.")

    def _asks(self, step: StepSpec[Subject]) -> bool:
        """Whether ``step`` is the person's, stalls, or names what asks for it (``StepSpec.asked``)."""

        if step.by == PERSON or step.stalls_after or step.takes:
            return True
        earlier = self.steps[: self.steps.index(step)]
        if isinstance(step.asked, StepSpec):
            return step.asked in earlier
        pressed = self.offering is not None or any(each.by == PERSON for each in self.steps)
        taken = {each.takes for each in self.steps if each.takes}
        return step.asked in {*self.starts, *self.follow_ons, *taken, *((PERSON,) if pressed else ())}

    def of(self, subject: Subject, key: str = "") -> Sequence:
        """The way of ``subject``, whose key is ``key``, its steps' readers
        sharing every read (``projection_scope``). A page draws only a way
        read with its key, which its region's id comes from (``Sequence.anchor``)."""

        with projection_scope():
            press = self.press(subject)
            pressed = press.capability if press is not None else ""
            steps = tuple(step for step in (step.of(subject, pressed) for step in self.steps) if step is not None)
        live = any(step.live for step in steps)
        return Sequence(f"{self.name}:{key}", self.about(subject), steps, self.follows if live else "")

    def now(self) -> Mapping[str, Subject]:
        """Each subject by its key, read once for every reader in a projection scope."""

        return read_once(f"sequences.{self.name}", self.subjects or self._records)

    def _records(self) -> Mapping[str, Subject]:
        made = self.subject
        if made is None:
            return {}
        return {record.key: made(record) for record in enabled_resources() if record.kind == self.record}

    def read(self, key: str) -> Sequence:
        """The way of the subject ``key`` names."""

        return self.of(self.now()[key], key)

    def answer(self, key: str) -> SequenceAnswer:
        """The way of the subject ``key`` names, as the API, MCP and its page say it."""

        sequence = self.read(key)
        at, yours = sequence.at, sequence.next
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
        }

    def then(self, **carried: Any) -> dict[str, Any]:
        """What an operation carries for the step this workflow follows it
        with (``follow_on``): ``carried``, named as this workflow's."""

        return {SEQUENCE: self.name, **carried}

    def flow(self, *keys: str) -> Flow:
        """What an operation is queued with to be a step of this workflow under each of ``keys``."""

        return Flow(self.name, keys)

    def instance(self, key: str, subject: Subject) -> str:
        """The key the subject ``key`` names is filed under (``filed_as``)."""

        return self.filed_as(subject) if self.filed_as is not None else key

    def subject_of(self, instance: str) -> tuple[str, Subject] | None:
        """The subject, and its key, whose work is filed under ``instance``; None for none now."""

        def filed() -> dict[str, tuple[str, Subject]]:
            return {self.instance(key, subject): (key, subject) for key, subject in self.now().items()}

        return read_once(f"sequences.{self.name}.instances", filed).get(instance)

    def left(self, key: str) -> Sequence | None:
        """The way of the instance ``key`` whose subject is gone (``moved_on``)."""

        if self.moved_on is None or not (work := self.filed().get(key)):
            return None
        step = Step(self.moved_on.title, work_standing(work[0]), by=self.moved_on.by)
        return Sequence(f"{self.name}:{key}", operation_name(work[0]), (step,))

    def presses(self, capability: str) -> bool:
        """Whether a press of ``capability`` may be a step of this workflow."""

        return self.offering is not None or any(step.takes == capability for step in self.steps)

    def offers(self, capability: str, reader: Principal, key: str = "") -> Mapping[str, Named]:
        """Each instance offering a press of ``capability`` now, by its key,
        with what that press names, as ``reader`` sees it, or only the one
        ``key`` names; a subject filed under no key offers none."""

        if self.offering is not None:
            return self.offering(capability, reader, key)
        return {
            instance: press.target or key
            for key, subject in self._named(key)
            if (press := self.press(subject)) is not None and press.capability == capability
            if self._yours(self.of(subject, key), capability)
            if (instance := self.instance(key, subject))
        }

    def _named(self, instance: str) -> Iterable[tuple[str, Subject]]:
        """Each subject by its key, or only the one whose work is filed under ``instance``."""

        if not instance:
            return self.now().items()
        found = self.subject_of(instance)
        return (found,) if found is not None else ()

    def _yours(self, sequence: Sequence, capability: str) -> bool:
        """Whether ``sequence`` waits on the person's press of ``capability``
        now: the step that takes it is theirs, and no work moves the way
        meanwhile (``Sequence.yours``). What its finding draws and what its
        instance offers are both this."""

        step = sequence.yours
        return step is not None and self._declared(step).takes == capability

    def refuse_under_way(self, capability: str, call: Named | None, instance: str = "") -> None:
        """Refuse a press of ``capability`` naming ``call`` (any, for None)
        on an instance, the one ``instance`` names where given, whose way the
        work it asked moves now: answered with that work, which ends by
        itself, never held for a person or filed where nothing waits on it."""

        if self.press is _no_press:
            # No subject of it has a press to refuse: its offers are its offering's.
            return
        for key, subject in self._named(instance):
            press = self.press(subject)
            if press is None or press.capability != capability or not (filed := self.instance(key, subject)):
                continue
            if instance not in ("", filed) or (call is not None and not _aimed(press.target or key, call)):
                continue
            moving = next((work for work in self.filed().get(filed, ()) if work.completed_at is None), None)
            if moving is not None and not self._yours(self.of(subject, key), capability):
                raise PolicyError(UNDER_WAY, details={"holding": serialize_operation(moving)})

    def row_key(self, finding: Finding) -> str:
        """The key of the instance ``finding`` is the row of (``row_of``), ""
        where it is none's: of a workflow of records, a finding it raises
        itself about one of them."""

        if self.row_of is not None:
            return self.row_of(finding)
        own = {each.rule for each in (self.finds, *(step.finds for step in self.steps)) if isinstance(each, Finds)}
        record = _held_records().get((finding.subject, finding.part)) if finding.rule in own else None
        key = Kind.RESOURCE.identity_in(record.id) if record is not None else None
        subject = self.now().get(key) if key else None
        return self.instance(key, subject) if key and subject is not None else ""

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
        self, key: str, capability: str, target: str | Mapping[str, str] = "", *, posted: bool = False
    ) -> Does:
        """The press of ``capability`` a finding offers for the instance
        ``key``: its form (``press_url``), or, ``posted`` from its row, the
        route its command is reached at, which files it there just the same."""

        if not posted:
            return Does(capability, target, url=self.press_url(key, capability, target))
        reached, _answers_get = command_reach(capability, target)
        return Does(capability, target, url=with_query(reached, self.naming(key)), method="POST")

    def filed(self) -> Mapping[str, tuple[OperationRequest, ...]]:
        """The operations filed in this workflow (``flow``) under each key,
        newest first: one read for every subject in a projection scope."""

        return read_once(f"sequences.{self.name}.filed", self._filed)

    def filed_keys(self) -> frozenset[str]:
        """Each key anything was filed under in this workflow, an ask or a run."""

        def keys() -> frozenset[str]:
            return frozenset(Filing.objects.filter(sequence=self.name).values_list("key", flat=True))

        return read_once(f"sequences.{self.name}.keys", keys)

    def _filed(self) -> dict[str, tuple[OperationRequest, ...]]:
        flows = Filing.objects.filter(sequence=self.name).select_related("operation")
        filed: dict[str, list[OperationRequest]] = {}
        for each in flows.order_by("key", "-operation__created_at"):
            if each.operation is not None:
                filed.setdefault(each.key, []).append(each.operation)
        return {key: tuple(operations) for key, operations in filed.items()}

    def rules(self) -> tuple[FindingRule, ...]:
        """A finding rule for each finding it raises (``finds``); one another module raises is that module's."""

        found = dict.fromkeys((self.finds, *(step.finds for step in self.steps)))
        return tuple(self._rule(finds) for finds in found if isinstance(finds, Finds))

    def _rule(self, finds: Finds) -> FindingRule:
        def detect(estate: FindingEstate) -> tuple[Finding, ...]:
            records = estate.by_key()
            found = (
                self._found(key, subject, held, finds)
                for key, subject in self.now().items()
                if (held := records.get(key)) is not None
            )
            return tuple(finding for finding in found if finding is not None)

        return FindingRule(
            finds.rule,
            finds.title,
            Tone.ATTENTION,
            detect,
            remedy=finds.remedy,
            bars={Tone.ATTENTION: finds.under_way, Tone.SERIOUS: finds.failed},
            clears=finds.clears,
            subsumes=finds.subsumes,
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
        # A person's step no press here takes is decided on its page (a
        # preview's apply): it waits for that person as a held request does,
        # its lead the control its remedy names for that page.
        waits = at.by == PERSON and own is None
        lead = self.leads(key, lines.sequence)
        if waits and isinstance(finds.remedy, Yours):
            lead = opens(finds.remedy.step.label, lead.url)
        return Finding(
            rule=finds.rule,
            **held.placed,
            claim=lines.claim,
            severity=Tone.SERIOUS if lines.failed else Tone.ATTENTION,
            gist=lines.explanation,
            evidence=lines.facts,
            primary=lead,
            fixes=(self.pressing(self.instance(key, subject), press.capability, press.target or key),) if press else (),
            held=waits,
            since=since,
            under_way=lines.under_way,
            says_its_work=True,
            notice=Notice(finds.notice(subject)) if finds.notice and not lines.failed else None,
        )

    def leads(self, key: str, sequence: Sequence | None = None) -> ActionLink:
        """The page that holds the step the subject ``key`` stands at, as its
        finding and its row lead with it; the instance's own page (``page``)
        where that step has none, or once it stands at none."""

        sequence = sequence or self.read(key)
        if (at := sequence.at) is None or not at.standing.url:
            return opens(f"Open {lower_first(sequence.about)}", self.page(key))
        return opens(f"Open {lower_first(at.title)}", at.standing.url)

    def page(self, key: str) -> str:
        """The page of the instance of the subject ``key`` (or of the instance
        ``key`` whose subject is gone): its record's, for a workflow of
        records; else the newest work filed in it, a run or a held request."""

        if self.record:
            return entity_link("resource", key).url
        subject = self.now().get(key)
        filed = self.instance(key, subject) if subject is not None else key
        if work := self.filed().get(filed):
            return run_url(str(work[0].pk))
        held = Filing.objects.filter(sequence=self.name, key=filed, approval__isnull=False).order_by(
            "-approval__created_at"
        )
        asked = held.values_list("approval", flat=True).first()
        return reverse("core:approval_entry", kwargs={"approval_id": asked}) if asked is not None else ""

    def _declared(self, step: Step) -> StepSpec[Subject]:
        return next(each for each in self.steps if each.title == step.title)

    def lines(self, sequence: Sequence) -> Lines | None:
        """What a subject's way, ``sequence``, says where a finding speaks of
        it: by the step it stands at, else its last once HQ moved it through
        every step; None for a way with no step, or one done that nothing moved."""

        step = sequence.at or (sequence.steps[-1] if sequence.at_work else None)
        if step is None:
            return None
        declared = self._declared(step)
        finds = declared.finds or (self.finds if step.standing.state == FAILED else None)
        return Lines(sequence, step, declared.stalls_after, finds)

    def raised(self, key: str, subject: Subject) -> Lines | None:
        """What the way of ``subject`` says while it stands at a step whose
        finding it raises itself (``Finds``); None while it raises none."""

        lines = self.lines(self.of(subject, key))
        if lines is None or lines.sequence.at is None or not isinstance(finds := lines.finds, Finds):
            return None
        return None if lines.step.until is not None and not finds.waiting else lines

    def explaining(self, resource: ManagedResource) -> Subject | None:
        """The subject that is ``resource``, where its way explains every
        ``Degraded`` condition the record holds (``explains``); None where it
        holds none, or one its way does not explain."""

        reasons = {str(condition.get("reason", "")) for condition in holding(resource.conditions, DEGRADED)}
        return self.now().get(resource.key) if reasons and reasons <= self.explains else None


def _held_records() -> dict[tuple[str, str], Any]:
    """Each record by where a finding about it stands (``Held.placed``): on
    its own node, or as a part of the real thing it is a record of, read once
    in a projection scope."""

    def held() -> dict[tuple[str, str], Any]:
        topology = derive_topology(principal=cli_principal())
        return {(node.id, ""): node for node in topology.nodes} | records_by_part(topology)

    return read_once("sequences.held_records", held)


def follow_on(then: dict[str, Any], action: str, *, started: bool = False) -> FollowOn | None:
    """The step the workflow ``then`` names (``SequenceSpec.then``) follows an
    operation of ``action`` with, or asks for as it starts where ``started``."""

    found = named(str(then.get(SEQUENCE) or ""))
    return (found.starts if started else found.follow_ons).get(action) if found else None


def named(name: str) -> SequenceSpec[Any] | None:
    """The workflow called ``name``, None where none is."""

    found = [spec for spec in declared() if spec.name == name]
    if len(found) > 1:
        raise ValueError(f"Two workflows are named {name!r}; one is.")
    return found[0] if found else None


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


def declared() -> tuple[SequenceSpec[Any], ...]:
    """Every workflow the host's domains and the installed extensions declare."""

    return (*host_specs("sequences"), *plugin_sequences())
