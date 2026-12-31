"""How one subject's way through a workflow stands: its steps in order, each
as its record says it (``Step``), the way they make (``Sequence``), what a
finding says of it (``Lines``), and the instance an operation is queued in
(``Flow``). ``sequences.SequenceSpec`` is what declares a workflow and reads
its subjects into these, and every page, notification row, finding and answer reads
them, none of which needs the declarations."""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

lazy from hq.domains.control_plane.models import ApprovalState

from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .entity_links import EntityLink, declared_link
from .findings.steps import Do
from .labels import Listed, capfirst, dotted, lower_first, prose, restates
from .tone import Phrase, Tone
from .ui import ended, unended
lazy from .moments import Span, when
lazy from .projection import iso
lazy from .routes import routed_to

if TYPE_CHECKING:
    from .instance_rows import Carried
    from .sequence_reads import PartAnswer, StepAnswer
    from .sequences import Found

# The mover of a step that is the person's to take; every other mover is a
# provider, by the key HQ admits it under.
PERSON: Final = "person"
# The mark a part is drawn with, by how it stands.
_MARKS = {DONE: "check-circle", FAILED: "x-circle", RUNNING: "clock", QUEUED: "clock", IDLE: "circle"}


@dataclass(frozen=True, slots=True)
class Step:
    """One step: its title, how it stands (its word, its sentence and the
    page that holds it), the parts it is made of (each check, each app) and
    who moves it on."""

    title: str
    standing: Standing
    parts: tuple[Step, ...] = ()
    by: str = PERSON
    # The moment it waits for (``Read.until``) while that is still to come.
    until: datetime | None = None
    # The held request its words tell of, by id, which decides who is told them; "" for none.
    held: str = ""
    # Whether it may still move by itself once it failed, so its failure ends no instance.
    retried: bool = False
    # The held request it waits on or was settled by, by id, which its answer
    # names and its words never tell of; "" for none.
    approval: str = ""
    # The run that failed here before one of another instance settled it, by id; "" for none.
    instead: str = ""
    # The instance of another workflow its work is filed in, by name, whose row stands
    # for this one's, or gives way to it where that work is this one's ``alone``; "" for none.
    within: str = ""
    alone: bool = False
    # Its runs that failed before the one it stands on, newest first, by id.
    failures: tuple[str, ...] = ()

    @property
    def done(self) -> bool:
        return self.standing.state == DONE

    @property
    def turned_down(self) -> bool:
        """Whether a person's step ended rejected, which leaves nobody anything to do."""

        return self.standing.mark is ApprovalState.REJECTED

    @property
    def live(self) -> bool:
        """Whether it or a part of it is under way, so what draws it asks again until it ends."""

        return self.standing.live or any(part.live for part in self.parts)

    @property
    def mark(self) -> str:
        """The icon of how it stands; one that waits on its reader is at work, never yet to be reached."""

        waited = self.standing.state == IDLE and self.standing.tone
        return _MARKS[RUNNING if waited else self.standing.state]

    @property
    def awaited(self) -> Step:
        """It as the step the person is waited on for: its own word, in the tone that asks."""

        if self.standing.state != IDLE or self.standing.tone:
            return self
        return replace(self, standing=replace(self.standing, word=Phrase(self.standing.label, Tone.ATTENTION)))

    @property
    def opens(self) -> bool:
        """Whether it is under way or a part of it failed, so its parts are drawn open: what the person must see first."""

        return self.standing.live or any(part.standing.state == FAILED for part in self.parts)

    @property
    def said(self) -> str:
        """Its title and its word, as a card's line and a finding's claim say
        them: ``Checks running``, or its word alone where that holds its title:
        "Needs approval" of Approval."""

        word = self._word
        return word if restates(word, self.title, inside=True) else prose(self.title, lower_first(word))

    @property
    def _word(self) -> str:
        """Its word as said beside its title, which it never says again:
        "Merge refused" of Merge is "Refused"."""

        label = self.standing.label
        if not restates(label, self.title, opening=True):
            return label
        return capfirst(" ".join(label.split()[len(self.title.split()) :]))

    @property
    def words(self) -> str:
        """Its word where its mark does not say it: none once done, and none
        that only names its state."""

        own = replace(self.standing, word="").label
        return "" if self.done or self.standing.label == own else self._word

    @property
    def line(self) -> str:
        """What it says beyond its mark as one line, where it folds its parts under it."""

        return str(dotted(self.words, self._detail(followed=self.ended is not None)))

    @property
    def detail(self) -> str:
        """Its sentence and what its work said, under its title's line where that says its word."""

        return str(self._detail(followed=self.ended is not None and not self.words))

    def _detail(self, *, followed: bool) -> Listed[str]:
        """``detail`` as a run, its sentence without its stop where more
        follows it: what its work said, or when it finished (``followed``)."""

        note, stated = self.standing.sentence, self.standing.stated
        return dotted(unended(note) if stated or followed else note, stated)

    def beside(self, named: str) -> Step:
        """It as said in a row that already names ``named`` (``Standing.beside``)."""

        return replace(self, standing=self.standing.beside(named))

    @property
    def ended(self) -> datetime | None:
        """When it finished, which its line says of every step that did."""

        return self.standing.ended if self.standing.state in (DONE, FAILED) else None

    @property
    def took(self) -> Span | None:
        """How long its work ran, where both of its ends are known and tell a second apart."""

        since, ended = self.standing.since, self.ended
        if since is None or ended is None or ended - since < timedelta(seconds=1):
            return None
        return Span(ended - since)

    @property
    def link(self) -> EntityLink | None:
        """Its title as a link to the page that holds it, None where none does."""

        url = "" if self.words_link or self.detail_link else self.standing.url
        return declared_link(self.title, url) if url else None

    @property
    def words_link(self) -> EntityLink | None:
        """Its words as a link to what holds it back (its checks' run), while
        it waits and says so; a request it waits on is its own page, its title's link."""

        held = self.standing.url if self.standing.state == IDLE and not self.held else ""
        return declared_link(self.words, held) if held and self.words else None

    @property
    def replaced_by(self) -> str:
        """The workflow its page is, where one superseded it with no request of its own to open; "" for none."""

        stale = self.standing.mark is ApprovalState.STALE and not self.held and not self.approval
        found = routed_to(self.standing.url) if stale and self.standing.url else None
        return found.named.get("key", "") if found is not None else ""

    @property
    def detail_link(self) -> EntityLink | None:
        """Its sentence as a link to what replaced it."""

        return declared_link(self.detail, self.standing.url) if self.replaced_by and self.detail else None

    @property
    def part(self) -> PartAnswer:
        return {"title": self.title, "standing": self.standing.as_json(), "ended": iso(self.ended) or "", "by": self.by}

    def as_json(self) -> StepAnswer:
        """It as the API and MCP answer it, the same the page draws."""

        return {
            **self.part,
            "parts": [part.part for part in self.parts],
            "request": self.held or self.approval,
            "failed_before": len(self.failures),
            "last_failed": next(iter(self.failures), ""),
        }


@dataclass(frozen=True, slots=True)
class Sequence:
    """One subject's way through a workflow: its key (``<workflow>:<subject>``),
    what it is of, each step in order, the read set a page asks again on
    while it may move, and whether the workflow ended there."""

    key: str
    about: str
    steps: tuple[Step, ...]
    follows: str = ""
    ended: bool = False
    # Whether a reading it stands on is out of date, so HQ's next read moves it, never a person.
    unread: bool = False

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
        """The one step that is the person's to take: the first not done they
        move, None once the workflow ended or one was turned down, which
        leaves no step to take."""

        if self.ended or any(step.turned_down for step in self.steps):
            return None
        return next((step for step in self.steps if not step.done and step.by == PERSON), None)

    @property
    def live(self) -> bool:
        return any(step.live for step in self.steps)

    @property
    def moves(self) -> bool:
        """Whether it may read otherwise at any moment, so what draws it
        follows it: a step is under way, or HQ, a provider, a host or a person
        may take the one it stands at, which waits for no moment of its own."""

        return self.live or (self.at is not None and self.at.until is None)

    @property
    def under_way(self) -> bool:
        """Whether it stands at a step that has not failed: on its way, nothing wrong."""

        return self.at is not None and self.at.standing.state != FAILED

    @property
    def stopped(self) -> bool:
        """Whether it stands failed at a step no press of the person's takes on, while no other is under way."""

        return self.at is not None and not self.under_way and self.next is None and not self.live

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
            if yours and yours.standing.label and not yours.standing.sentence
            else "",
        )
        return prose(*map(ended, lines))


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

        return ended(self.step.standing.sentence)

    @property
    def under_way(self) -> Standing | None:
        """How the work moving it stands while that is under way, a step HQ has yet to
        start and stalls on among it, which its card asks again on until it ends."""

        idle = self.step.standing.state == IDLE and self.step.until is None and not self.sequence.unread
        awaited = self.stalls_after is not None and idle
        return self.step.standing if (self.step.live or awaited) and self.sequence.at_work else None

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
            *((("Timeout", Span(self.stalls_after)),) if self.stalls_after and not self.failed else ()),
        )


# What opens a workflow instance's page, wherever a row or a press does (``SequenceSpec.opens``).
OPEN: Final = "Open workflow"
# What a person does about work HQ or a provider carries on its own.
UNLESS_STALLED: Do = Do("Open it if it stalls.", label=OPEN)


@dataclass(frozen=True, slots=True)
class Flow:
    """The workflow an operation is queued as a step of, by its name, and the
    key of the instance HQ files it in there (``instance_rows.opened``), with
    what that carries where its subject cannot say it yet."""

    sequence: str
    key: str
    carries: Carried | None = field(default=None, compare=False)
    # The finding its work is started from, by key; "" for none.
    finding: str = ""
    # What the work hands the step after it, which the instance holds (``Carried.hands``).
    hands: Mapping[str, Any] = field(default_factory=dict, compare=False)

    @property
    def name(self) -> str:
        """The instance's name, as its row says it (``WorkflowInstance.name``)."""

        return f"{self.sequence}:{self.key}"


# The query a link HQ built names the workflow instance its press belongs to
# by, as ``<workflow>:<key>`` (``SequenceSpec.press_url``).
INSTANCE: Final = "flow"
