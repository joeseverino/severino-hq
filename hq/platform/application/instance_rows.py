"""The stored row of each time through a workflow (``WorkflowInstance``): what
it is opened with, its steps as they were last said, and the two functions
that write one, ``opened`` as work is filed in it and ``close_ended`` as a
run ends, a request is decided or a report is stored. An open instance's
steps are read live (``SequenceSpec.live``); an ended one's are the row's, and
what a reader may see of either is decided as they read (``way``)."""

import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import replace
from datetime import datetime
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.db.models import Exists, F, OuterRef, Prefetch, Q, QuerySet
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, TypeAdapter

from hq.domains.control_plane.models import (
    OPERATION_LAPSE,
    ApprovalRequest,
    ApprovalState,
    ManagedResource,
    OperationRequest,
    WorkflowEnd,
    WorkflowInstance,
)
from hq.domains.control_plane.providers import PROVIDERS
from hq.domains.jobs.models import JobState
from hq.platform.core.database import ROWS, serialized

from . import askers
from .asks import DONE, FAILED, IDLE, Standing, decided, declared_word
from .card_items import Answer
from .display_words import Code
from .entity_links import EntityLink, declared_link
from .labels import Listed, as_opening, dotted, say
from .projection import projected, projection_scope, shares
from .quoted import Quoted
from .sequence_steps import PERSON, Flow, Sequence, Step
from .sequences import SequenceSpec, declared, named
from .tone import Phrase, words_and_tone
lazy from .acts import asked_by
lazy from .agent_access import client_names
lazy from .automation_manifest import REVISION_INPUT
lazy from .automation_verdict import told as would_change
lazy from .derivations import as_of
lazy from .doors import Attribution
lazy from .finding_flow import said_of
lazy from .held_answer import held_in, reads_every_hold, unread_since
lazy from .host_recap import InSync
lazy from .moments import as_yesterday_began
lazy from .resource_operations import REPLACES
lazy from .run_evidence import CHECK
lazy from .security import WEB_INTERFACE
lazy from .tables import Cell
lazy from .work_runs import ACTION_NEEDED, seen_state

if TYPE_CHECKING:
    from .security import Principal


class _Stored(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Said(_Stored):
    """One step as it was last said, with the id of the held request its
    words tell of, "" for none, which decides who is told them."""

    title: str
    by: str = PERSON
    state: str = IDLE
    word: str = ""
    tone: str = ""
    note: str = ""
    stated: str = ""
    since: datetime | None = None
    ended: datetime | None = None
    url: str = ""
    run: str = ""
    held: str = ""
    approval: str = ""
    instead: str = ""
    within: str = ""
    alone: bool = False
    decided_by: str = ""
    parts: tuple[Said, ...] = ()

    @classmethod
    def of(cls, step: Step) -> Said:
        said = step.standing
        word, tone = words_and_tone(said.word)
        return cls(
            title=step.title,
            by=step.by,
            state=said.state,
            word=word,
            tone=str(tone),
            note=str(said.note),
            stated=str(said.stated),
            since=said.since,
            ended=said.ended,
            url=said.url,
            run=said.run,
            held=step.held,
            approval=step.approval,
            instead=step.instead,
            within=step.within,
            alone=step.alone,
            decided_by=said.by,
            parts=tuple(map(cls.of, step.parts)),
        )

    def step(self) -> Step:
        word = declared_word(self.word, self.tone) if self.tone else self.word
        stated = Quoted(self.stated)
        standing = Standing(
            self.state,
            self.note,
            self.since,
            by=self.decided_by,
            word=word,
            url=self.url,
            run=self.run,
            stated=stated,
            ended=self.ended,
        )
        return Step(
            self.title,
            standing,
            tuple(part.step() for part in self.parts),
            self.by,
            held=self.held,
            approval=self.approval,
            instead=self.instead,
            within=self.within,
            alone=self.alone,
        )


class Move(_Stored):
    """One thing an instance changes, from what to what: ``pin`` the image it
    is moved to, as written, and ``url`` its release's page, "" for none.
    ``settings`` where its files change and its image stays, between two commits."""

    what: str
    before: str = ""
    after: str = ""
    pin: str = ""
    url: str = ""
    settings: bool = False
    # Whether it is a field of the thing the title names, which is then always said.
    field: bool = False

    @property
    def said(self) -> str:
        """What it changes, in a row's few words: its versions, or that its settings did."""

        return "Settings changed" if self.settings else self.versions

    @property
    def versions(self) -> str:
        """``2.16.0 to 2.17.1``, or what it moves to alone where nothing says
        what ran; "" where nothing names that, or its image stays."""

        if self.settings:
            return ""
        return say(t"{Code(self.before)} to {Code(self.after)}") if self.before and self.after else Code(self.after)


def moves_said(moves: tuple[Move, ...]) -> tuple[tuple[Move, str], ...]:
    """Each of ``moves`` in the words every page says it in: named where there
    are several, as a title names one, or where it is a field of that."""

    return tuple((each, f"{each.what} {each.said}" if len(moves) > 1 or each.field else each.said) for each in moves)


class Place(_Stored):
    """One thing an instance acts on or weighs, by the page that is its own,
    and what stands beside it on its line."""

    name: str
    url: str = ""
    detail: str = ""
    beside: tuple[Place, ...] = ()

    @classmethod
    def of(cls, line: Any) -> Place:
        one, *beside = line if isinstance(line, Listed) else (line,)
        rest = tuple(map(cls.of, beside))
        if isinstance(one, EntityLink):
            return cls(name=one.label, url=one.url, detail=one.detail, beside=rest)
        return cls(name=str(Cell.saying(one).text), beside=rest)

    @property
    def line(self) -> Any:
        one = replace(declared_link(self.name, self.url), detail=self.detail) if self.url else self.name
        return dotted(one, *(each.line for each in self.beside)) if self.beside else one


class Weighed(_Stored):
    """One thing its reader weighs before they approve, as a fact answers it
    (``card_items.Answer``): the answer, why, and each thing it counts. A
    stored word has no kind, so the answer is kept with its first letter as it
    opens and read back as written."""

    label: str
    said: str
    tone: str = ""
    because: str = ""
    each: tuple[Place, ...] = ()

    @classmethod
    def of(cls, label: str, answer: Answer) -> Weighed:
        said, tone = words_and_tone(as_opening(answer.lead))
        because = str(dotted(*answer.worded))
        return cls(label=label, said=said, tone=str(tone), because=because, each=tuple(map(Place.of, answer.each)))

    @property
    def answer(self) -> Answer:
        lead = Phrase(self.said, self.tone, as_written=True)
        return Answer(lead, (self.because,), each=tuple(one.line for one in self.each))


class Carried(_Stored):
    """What an instance was opened with, which a later reading may no longer say."""

    # What finds its subject again in a reading, each by its name (a repository, a pull request).
    names: dict[str, str] = {}
    moves: tuple[Move, ...] = ()
    on: tuple[Place, ...] = ()
    weighed: tuple[Weighed, ...] = ()
    # The steps already taken as it was asked, as they stood then.
    steps: tuple[Said, ...] = ()
    # What each operation filed in it hands the step after it, by the operation's id.
    hands: dict[str, dict[str, str | list[str]]] = {}

    @property
    def stored(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_defaults=True)


_STEPS = TypeAdapter(tuple[Said, ...])
# How GitHub and Forgejo address a pull request.
_PULL = re.compile(r"/pulls?/\d+$")


def carried(row: WorkflowInstance) -> Carried:
    return Carried.model_validate(row.carries)


def named_by(work: OperationRequest) -> Mapping[str, str]:
    """What the instance ``work`` is of names its subject by (``Carried.names``), nothing for work in none."""

    return carried(work.instance).names if work.instance is not None else {}


def handed(work: OperationRequest) -> Mapping[str, str | list[str]]:
    """What ``work`` hands the step after it, as it was filed (``Flow.hands``)."""

    return carried(work.instance).hands.get(str(work.pk), {}) if work.instance is not None else {}


# The key of an operation's result saying what HQ does after it: what it
# queued, else why it refused to (``REFUSED``), else what it waits for before
# it goes on (``WAITS``), which whatever is filed next in its workflow ends.
THEN = "then"
REFUSED = "refused"
WAITS = "waits"
# Beside what it queued: why nothing it queued follows other work, by that work's id.
LEFT = "left"
# Beside that: the loads that went with a setup.
LOADS = "loads"
# Set beside a refusal where its asker called off what was to follow.
CALLED_OFF = "called_off"
# Beside that, that what it waited for failed, which nobody and no rule refused.
FELL = "fell"


def go_on(work: OperationRequest, said: Mapping[str, Any]) -> None:
    """Keep on ``work``, which ended or begins, what HQ does after it, as ``said``."""

    work.result = {**(work.result or {}), THEN: dict(said)}
    OperationRequest.objects.filter(pk=work.pk).update(result=work.result)


def _then(work: OperationRequest | None, key: str) -> Any:
    then = (work.result or {}).get(THEN) if work is not None else None
    return then.get(key) if isinstance(then, dict) else None


def released_by(merge: OperationRequest) -> str:
    """The run that releases what ``merge`` made, by its id, "" before HQ queued it."""

    return str(_then(merge, "run") or "")


def started(run: OperationRequest) -> list[str] | None:
    """What ``run`` started of what goes with a setup (``WithSetup.starts``), by id, None before it did."""

    return _then(run, LOADS)


def left(ended: OperationRequest, work: OperationRequest) -> str:
    """Why HQ queued nothing to follow ``work`` as ``ended`` did; "" where it said nothing."""

    return str((_then(ended, LEFT) or {}).get(str(work.pk), ""))


def refusal(work: OperationRequest | None) -> Standing | None:
    """How what follows ``work`` stands where HQ refused to queue it: failed,
    in the refusal's words, or called off; None where it did not."""

    said = str(_then(work, REFUSED) or "")
    word = JobState.CANCELLED if _then(work, CALLED_OFF) else JobState.FAILED if _then(work, FELL) else "Refused"
    return Standing(FAILED, said, word=word) if said else None


def filed_after(work: OperationRequest) -> QuerySet[OperationRequest]:
    """What was filed under the workflow and key of ``work`` since it was asked, the first first."""

    row = work.instance
    if row is None:
        return OperationRequest.objects.none()
    at = {"instance__workflow": row.workflow, "instance__key": row.key}
    return OperationRequest.objects.filter(**at, created_at__gt=work.created_at).order_by("created_at", "pk")


def taken_on(work: OperationRequest) -> OperationRequest | None:
    """The operation that ended the wait of ``work``, whoever asked it; None while it waits, or never did."""

    return filed_after(work).first() if _then(work, WAITS) else None


def waiting(among: QuerySet[OperationRequest]) -> QuerySet[OperationRequest]:
    """Those of ``among`` that wait to go on (``waits``), in one query however many ever did."""

    at = {each: OuterRef(each) for each in ("instance__workflow", "instance__key")}
    later = OperationRequest.objects.filter(**at, created_at__gt=OuterRef("created_at"))
    return among.filter(~Exists(later), **{f"result__{THEN}__has_key": WAITS})


def waits(work: OperationRequest) -> str:
    """What ``work``, which ended, waits for before HQ goes on from it, "" for nothing."""

    said = str(_then(work, WAITS) or "")
    return said if said and not filed_after(work).exists() else ""


def steps_said(row: WorkflowInstance) -> tuple[Said, ...]:
    return _STEPS.validate_python(row.steps)


def pull_request(row: WorkflowInstance) -> str:
    """The page of the pull request its work landed by, as its steps say; "" for none."""

    return next((each.url for each in steps_said(row) if _PULL.search(each.url)), "")


def rows() -> QuerySet[WorkflowInstance]:
    """Every instance with the work filed in it, in three queries however many."""

    runs = Prefetch("operations", OperationRequest.objects.select_related("approval", "resource"))
    return WorkflowInstance.objects.prefetch_related(runs, "approvals").order_by("opened_at", "pk")


@projected
def recent_rows() -> tuple[WorkflowInstance, ...]:
    """Each instance that is open or ended today or the day before, oldest first, in one read for every asker."""

    # Found by their end and sorted here: SQLite, asked to sort them, reads every instance by when it opened.
    found = rows().filter(Q(ended_at=None) | Q(ended_at__gte=as_yesterday_began())).order_by()
    return tuple(sorted(found, key=lambda row: (row.opened_at, row.pk)))


@projected
def open_rows() -> Mapping[str, Mapping[str, WorkflowInstance]]:
    """Each open instance, by its workflow and key."""

    found: dict[str, dict[str, WorkflowInstance]] = {}
    for row in recent_rows():
        if row.ended_at is None:
            found.setdefault(row.workflow, {})[row.key] = row
    return found


@projected
def _standing() -> Mapping[str, UUID]:
    """The one instance each name says now, by its id: the open one, else the last that ended."""

    by_end = sorted(recent_rows(), key=lambda row: (row.ended_at is None, row.ended_at or row.opened_at))
    return {row.name: row.pk for row in by_end}


def ref(row: WorkflowInstance) -> str:
    """What names ``row`` and no other: its workflow and key while those say
    it, its id once another was opened under them. What joins a row, a
    held request and a title is this, never the name two may share."""

    return row.name if _standing().get(row.name, row.pk) == row.pk else str(row.pk)


def beside(work: OperationRequest) -> tuple[OperationRequest, ...]:
    """The work of every open instance of the workflow ``work`` is filed in,
    itself among it, so what one needs is read once for all; ``work`` alone where its own is not open."""

    rows = open_rows().get(work.instance.workflow, {}).values() if work.instance is not None else ()
    every = tuple(run for row in rows for run in row.runs)
    return every if work in every else (work,)


def asked_beside(*works: OperationRequest) -> dict[str, Attribution]:
    """Who asked for each of ``works``, by id, read once for all the work ``beside`` it."""

    return asked_by(OperationRequest, dict.fromkeys((*beside(works[0]), *works)))


def _among_recent(matches: Callable[[WorkflowInstance], bool]) -> WorkflowInstance | None:
    """The open instance that ``matches``, else the last such that ended, of
    those the answer in progress has read; None where it read none."""

    found = [row for row in recent_rows() if matches(row)] if shares(recent_rows) else ()
    return max(found, key=lambda row: (row.ended_at is None, row.ended_at or row.opened_at), default=None)


def newest(workflow: str, key: str) -> WorkflowInstance | None:
    """The instance under ``key`` that is open, else the last that ended; None for none."""

    held = _among_recent(lambda row: row.key == key and row.workflow == workflow)
    named = rows().filter(workflow=workflow, key=key)
    return held or named.order_by(F("ended_at").desc(nulls_first=True), "-opened_at").first()


def open_row(workflow: str, key: str) -> WorkflowInstance | None:
    """The open instance under ``key``, read alone unless every open one is read; None for none."""

    if shares(recent_rows):
        return open_rows().get(workflow, {}).get(key)
    return rows().filter(workflow=workflow, key=key, ended_at=None).first()


def by_id(key: str) -> WorkflowInstance | None:
    """The instance whose id is ``key``; None for none, or for text that is no id."""

    try:
        named = UUID(key)
    except ValueError:
        return None
    return _among_recent(lambda row: row.pk == named) or rows().filter(pk=named).first()


def opened(flow: Flow, work: OperationRequest | ApprovalRequest, asker: str) -> WorkflowInstance:
    """The open instance ``work`` is filed in as ``flow`` says, opened with it
    where none is: asked for by the first person or agent to, titled by the
    finding it was started from, which may stand no more once it runs, and
    carrying what its subject says of it (``SequenceSpec.carries``) and what
    each work filed in it hands on (``handed``)."""

    if (spec := named(flow.sequence)) is None:
        raise ValueError(f"No workflow is named {flow.sequence!r}.")
    row = open_row(spec.name, flow.key) or _gone_back_to(spec, flow.key)
    if row is None:
        row = WorkflowInstance(workflow=spec.name, key=flow.key, finding=flow.finding, title=said_of(flow.finding))
        # Read as ``work`` opens it, before either is stored.
        row.runs, row.requests = ((work,), ()) if isinstance(work, OperationRequest) else ((), (work,))
    kept = flow.carries or carried(row)
    hands = carried(row).hands | ({str(work.pk): dict(flow.hands)} if flow.hands else {})
    row.carries = kept.stored
    with projection_scope():
        subject = spec.being(row, None if isinstance(work, OperationRequest) else work)
        if flow.carries is None and spec.carries is not None and subject is not None:
            kept = spec.carries(subject) or kept
    row.carries = kept.model_copy(update={"hands": hands}).stored
    row.asked_by = row.asked_by or asker
    row.save()
    return row


def _gone_back_to(spec: SequenceSpec[Any], key: str) -> WorkflowInstance | None:
    """The instance under ``key`` that another took the place of, open again
    where its subject came back and waits there (``SequenceSpec.waits_at``):
    what is filed goes on from the work it holds. None for any other."""

    row = newest(spec.name, key)
    if row is None or row.ended_as != WorkflowEnd.SUPERSEDED or not spec.waits_at(key):
        return None
    _open_again(row)
    return open_row(spec.name, key)


def ended_at(*at: str, reader: Principal, limit: int) -> tuple[WorkflowInstance, ...]:
    """The newest instances that ended and moved something of what ``at`` names, each by the
    key they are filed under or by the page of what they act on, of those ``reader`` may be
    told of. A load of what git holds already moves nothing, and is none."""

    here = (Q(carries__on__icontains=f'"{each}"') for each in at)
    moved = Q(carries__moves__0__has_any_keys=("before", "after", "settings"))
    found = WorkflowInstance.objects.filter(Q(*here, key__in=at, _connector=Q.OR), moved, told(reader)).exclude(
        ended_at=None
    )
    found = found.exclude(ended_as=WorkflowEnd.SUPERSEDED).order_by("-ended_at")
    # Whoever reads every held request is told who asked without them (``asker``).
    return tuple((found if reads_every_hold(reader) else found.prefetch_related("approvals"))[:limit])


def may_read(row: WorkflowInstance, reader: Principal | None) -> bool:
    """Whether ``reader`` may be told of ``row`` at all: a run in it is every
    reader's, one that holds only requests is told to those who may read one
    of them, one whose work was all pruned to those who read every held
    request, and to HQ itself, None, only the first."""

    if row.runs or reader is None:
        return bool(row.runs)
    return any(reads(str(held.pk), reader) for held in row.requests) if row.requests else reads_every_hold(reader)


def told(reader: Principal) -> Q:
    """``may_read`` as the condition a list keeps the instances ``reader`` may be told of by."""

    if reads_every_hold(reader):
        return Q()
    runs = OperationRequest.objects.exclude(instance=None)
    asked = ApprovalRequest.objects.filter(**askers.asked_as(reader)).exclude(instance=None)
    return Q(pk__in=runs.values("instance")) | Q(pk__in=asked.values("instance"))


def reads(held: str, reader: Principal | None) -> bool:
    """Whether ``reader`` may be told of the held request ``held``, by its id, as its own read says."""

    if reader is None:
        return False
    return reads_every_hold(reader) or askers.own(ApprovalRequest, held, principal=reader) is not None


def asker(row: WorkflowInstance, reader: Principal) -> str:
    """Who asked for ``row``, by name, as ``reader`` may be told: never who
    asked a request they may not read, which nobody approved."""

    first = None if reads_every_hold(reader) else next(reversed(row.requests), None)
    hidden = first is not None and first.state != first.State.APPROVED and not reads(str(first.pk), reader)
    # A person reading what they asked is named as they sign in, never an agent's client.
    own = reader.interface == WEB_INTERFACE and row.asked_by == reader.actor
    return "" if hidden else row.asked_by if own else client_names().get(row.asked_by, row.asked_by)


def way(spec: SequenceSpec[Any], row: WorkflowInstance, reader: Principal | None = None) -> Sequence | None:
    """The way of ``row`` as ``reader`` may read it: live while it is open,
    as it was last said once it ended; None where they may not."""

    if not may_read(row, reader):
        return None
    if row.ended_at is None:
        sequence = spec.live(row, reader)
    else:
        sequence = Sequence(row.name, row.title, tuple(each.step() for each in steps_said(row)), ended=True)
    return named_to(replace(sequence, steps=tuple(map(_settled, sequence.steps))), reader, row)


def _settled(step: Step) -> Step:
    """``step``, done but for work of its parts that failed, as done once later runs did all of that."""

    if step.standing.mark is not ACTION_NEEDED:
        return step
    failed = {part.standing.run for part in step.parts if part.standing.state == FAILED} - {""}
    if not failed or len(past(OperationRequest.objects.filter(pk__in=failed))) < len(failed):
        return step
    parts = (
        replace(part, standing=replace(part.standing, word=ApprovalState.STALE, note=""))
        if part.standing.run in failed
        else part
        for part in step.parts
    )
    return replace(step, standing=replace(step.standing, word=""), parts=tuple(parts))


def named_to(sequence: Sequence, reader: Principal | None, row: WorkflowInstance | None = None) -> Sequence:
    """``sequence``, the way of ``row`` or of a subject with none, as ``reader``
    may be told of each step (``_told``), each naming the held request it
    waits on or was settled by, where they may read that, and its runs that
    failed before the one it stands on."""

    runs = row.runs if row is not None else ()
    waits = held_in(reader).get(row.name, ()) if row is not None and reader is not None else ()

    def named(step: Step) -> Step:
        approval = str(waits[0].pk) if waits and step is sequence.next else step.approval
        told = replace(step, approval=approval if approval and reads(approval, reader) else "")
        return _told(replace(told, failures=_failures(step, runs)), reader)

    return replace(sequence, steps=tuple(map(named, sequence.steps)))


def _failures(step: Step, runs: tuple[OperationRequest, ...]) -> tuple[str, ...]:
    """The runs among ``runs``, newest first, that failed at what ``step``
    does before the one it stands on: the same act on the same record."""

    if step.standing.state == IDLE or (step.by == PERSON and not step.instead):
        return ()
    ids = [str(run.pk) for run in runs]
    if step.standing.run in ids:
        at = ids.index(step.standing.run)
        earlier = runs[at + 1 :]
    elif step.instead in ids:
        at = ids.index(step.instead)
        earlier = runs[at:]
    else:
        return ()
    if not earlier:
        return ()
    now, did = as_of(OPERATION_LAPSE, earlier), does(runs[at])
    failed = (run for run in earlier if does(run) == did and seen_state(run, now) in (JobState.FAILED, JobState.LOST))
    return tuple(str(run.pk) for run in failed)


def does(run: OperationRequest) -> tuple[Any, ...]:
    """What ``run`` does and to what, the same for a run that tries it again."""

    return run.action, run.resource_id, CHECK in (run.input or {})


def did_again(failed: WorkflowInstance, later: WorkflowInstance) -> bool:
    """Whether work of ``later`` did what failed in ``failed`` (``_did``)."""

    return (was := failed_in(failed)) is not None and any(_did(was, run) for run in later.runs)


def past(failed: Iterable[OperationRequest], listed: Collection[str] = ()) -> set[UUID]:
    """Which of ``failed``, by id, ask nothing any more: a later run did what each was to, whichever
    workflow it is filed in, or took that up in one of ``listed`` (``ref``), which tells it."""

    found = set[UUID]()
    for some in batched(failed, ROWS, strict=False):
        # From when each was asked, so what its record did before is never read.
        since = (Q(action=was.action, resource=was.resource_id, created_at__gte=was.created_at) for was in some)
        later = OperationRequest.objects.filter(Q(*since, _connector=Q.OR)).select_related("instance")
        for run in later.iterator(chunk_size=ROWS):
            told = run.instance is not None and bool(listed) and ref(run.instance) in listed
            found |= {was.pk for was in some if was.pk not in found and _tells(was, run, listed=told)}
    return found


def _tells(was: OperationRequest, run: OperationRequest, *, listed: bool) -> bool:
    """Whether ``run`` ended after ``was`` and did what that was to, or, ``listed``, was asked for it since."""

    # Work nobody heard from again has no end of its own until HQ gives it one.
    ended = was.completed_at or was.updated_at
    if run.pk == was.pk:
        return False
    if run.completed_at is not None and run.completed_at > ended and _did(was, run):
        return True
    return listed and run.created_at >= ended and _same_work(was, run)


def _did(was: OperationRequest, run: OperationRequest) -> bool:
    """Whether ``run`` did what ``was`` was to (``_same_work``), which one that waits did not
    yet. Where that acts, a preview did it only if it found nothing to change."""

    if run.state != run.State.SUCCEEDED or _then(run, WAITS):
        return False
    return _same_work(was, run, or_previewed=CHECK in (run.input or {}) and isinstance(would_change(run), InSync))


def _same_work(was: OperationRequest, run: OperationRequest, *, or_previewed: bool = False) -> bool:
    """Whether ``run`` is to do what ``was`` was to: the same act on the same
    record, asked the same but for the commit it runs at, on every machine that was to have it.
    A preview is not what acts, unless ``or_previewed``."""

    if (run.action, run.resource_id) != (was.action, was.resource_id):
        return False
    (asked, hosts), (given, on) = _asked(was), _asked(run)
    # The record of a publish goes as it ends, so what it was asked is all that names its work.
    if was.resource_id is None and not asked:
        return False
    same = asked == given if was.action == was.Action.RUN else asked.items() <= given.items()
    return same and hosts <= on and (or_previewed or CHECK in (was.input or {}) or CHECK not in (run.input or {}))


def failed_in(row: WorkflowInstance) -> OperationRequest | None:
    """The newest work of ``row`` where it ended badly, None where it did not."""

    run = next(iter(row.runs), None)
    return run if run is not None and run.completed_at and run.state != run.State.SUCCEEDED else None


def _asked(run: OperationRequest) -> tuple[dict[str, Any], set[str]]:
    """What ``run`` was asked with, but for the commit it runs at, and the machines it was for: of
    any act but a playbook's run, what it was to do, whoever approved it."""

    given = run.input or {}
    if run.action != run.Action.RUN:
        how = ("generation", "approved", "compares", REPLACES)
        return {key: value for key, value in given.items() if value is not None and key not in how}, set()
    parameters = given.get("parameters") or {}
    return {key: value for key, value in parameters.items() if key != REVISION_INPUT}, set(given.get("hosts") or ())


def _told(step: Step, reader: Principal | None) -> Step:
    """``step`` as ``reader`` may be told of it: where they may not read the
    request it stands as, its title and whether it was done."""

    if not step.held or reads(step.held, reader):
        return step
    return Step(step.title, Standing(DONE if step.done else IDLE), by=step.by)


def unended(row: WorkflowInstance) -> tuple[OperationRequest, ...]:
    """The work of ``row`` whose end HQ has not recorded: under way, or
    claimed with a lease that ran out, which the next claim ends or puts back
    in the work queue (``claims.release_lapsed``)."""

    return tuple(each for each in row.runs if each.completed_at is None)


def under_way(row: WorkflowInstance) -> tuple[OperationRequest, ...]:
    """The work that moves ``row`` now: waiting its turn, or claimed with its
    lease still held (``OPERATION_LAPSE``)."""

    if not (work := unended(row)):
        return ()
    now = as_of(OPERATION_LAPSE, work)
    return tuple(each for each in work if not OPERATION_LAPSE.holds(each, now))


def _waited_on(row: WorkflowInstance) -> bool:
    """Whether work of ``row`` has not ended, or a request in it waits."""

    return bool(unended(row)) or any(held.state == held.State.PENDING for held in row.requests)


def over(sequence: Sequence) -> bool:
    """Whether nothing is left for anyone to move: every step done, or one
    failed that no press of the person's takes on while no other is under
    way. One that may still move by itself (``Step.retried``) ends nothing."""

    return sequence.at is None or (sequence.stopped and not sequence.at.retried)


def _ended_as(sequence: Sequence) -> WorkflowEnd:
    """How ``sequence``, which nothing moves now, ended: by the step it stands at."""

    if (at := sequence.at) is None:
        return WorkflowEnd.DONE
    match at.standing.mark:
        case ApprovalState.STALE:
            return WorkflowEnd.SUPERSEDED
        case JobState.LOST:
            return WorkflowEnd.LOST
        case JobState.CANCELLED | ApprovalState():
            return WorkflowEnd.CANCELLED
        case _:
            return WorkflowEnd.FAILED


def work_ended(row: WorkflowInstance, steps: tuple[Step, ...]) -> datetime | None:
    """When ``row``, none of whose work is ``unended``, ended standing at
    ``steps``: its last work, its last request or the last of its steps (a
    reading that settles it), else when its last step stood."""

    ends = [
        *(each.completed_at for each in row.runs),
        *(each.decided_at for each in row.requests),
        *(step.ended for step in steps),
    ]
    return max((end for end in ends if end), default=steps[-1].standing.since if steps else None)


def close_ended(work: OperationRequest | ApprovalRequest | None = None) -> None:
    """End each open instance whose own steps ended, or whose failure is
    behind it (``_passed``), or only those of the workflow ``work`` is filed
    in, or whose runs another's later steps are (``SequenceSpec.beside``),
    keeping its title and its steps as they are said now: called where such a
    fact arrives, never by a read. What was done ends first, since another's
    failure may be behind it, and only a row still open is written."""

    waiting = rows().filter(ended_at=None)
    if work is not None:
        if work.instance is None:
            return
        ended = work.instance.workflow
        waiting = waiting.filter(workflow__in=[ended, *(each.name for each in declared() if each.beside == ended)])
    with projection_scope(apart=True):
        stood = [
            (row, spec, spec.live(row)) for row in waiting if (spec := named(row.workflow)) and not _waited_on(row)
        ]
        _close([(row, _last_said(row, spec, way) or way) for row, spec, way in stood if way.at is None])
        passed = _passed([each for each in stood if (at := each[2].at) and at.standing.state == FAILED])
        ends = [(row, passed.get(row.pk) or _last_said(row, spec, way)) for row, spec, way in stood if way.at]
        _close([(row, way) for row, way in ends if way is not None])


def _close(closing: list[tuple[WorkflowInstance, Sequence]]) -> None:
    for some in batched(closing, ROWS, strict=False):
        serialized(partial(_end, some))


def _passed(failed: list[tuple[WorkflowInstance, SequenceSpec[Any], Sequence]]) -> dict[UUID, Sequence]:
    """The way each of ``failed`` ends with, by its row, where its failure is
    behind it: failed as its run did where a later instance went through its
    work and ended done (``SequenceSpec.again``), superseded where the record
    it is a change or a time through of is gone (``_gone``)."""

    if not failed:
        return {}
    since = min(row.opened_at for row, *_ in failed)
    workflows = {spec.name for _row, spec, _way in failed if spec.again is not None}
    done = tuple(rows().filter(workflow__in=workflows, ended_as=WorkflowEnd.DONE, opened_at__gt=since))
    found = {}
    for row, spec, way in failed:
        later = (each for each in done if each.workflow == spec.name and each.opened_at > row.opened_at)
        by = next((each for each in later if spec.again is not None and spec.again(row, each)), None)
        if by is not None:
            found[row.pk] = way
        elif (spec.record or spec.asks) and row.runs and _gone(row.runs[-1].resource):
            found[row.pk] = _superseded(way, work_ended(row, way.steps) or row.opened_at)
    return found


def _gone(record: ManagedResource | None) -> bool:
    """Whether the record work was queued on is no more: deleted, or dropped
    by its source and kept as the anchor of that work alone (``ProviderSpec.retired``)."""

    return record is None or ((kind := PROVIDERS.get(record.kind)) is not None and kind.retired(record))


def _superseded(way: Sequence, when: datetime, url: str = "") -> Sequence:
    """``way`` ended ``when`` something took its place at the step it stands
    at, by its page ``url``, "" for none, naming the run that failed there (``Step.instead``)."""

    if (at := way.at) is None:
        return way
    stands = Standing(FAILED, since=when, word=ApprovalState.STALE, url=url, ended=when)
    left = replace(at, standing=stands, held="", approval="", parts=(), instead=at.standing.run)
    return replace(way, steps=(*way.steps[: way.steps.index(at)], left))


def replacing(row: WorkflowInstance, url: str) -> Callable[[], None] | None:
    """What ends ``row``, None for nothing, as its subject goes through its workflow again under
    another key at ``url``: where it stands failed, else, while nothing in it acted,
    superseded at the step it had reached. A request that waited
    there is stale once it ends (``held_answer.stands``); what acted ends as its work does."""

    with projection_scope(apart=True):
        row, spec = rows().get(pk=row.pk), named(row.workflow)
        if spec is None or row.ended_at is not None:
            return None
        way = spec.live(row)
    if way.at is None:
        return None
    if not way.stopped:
        if any(CHECK not in (run.input or {}) for run in row.runs):
            return None
        way = _superseded(way, timezone.now(), url)
    elif unended(row):
        return None
    return partial(_end, [(row, way)])


def reopen(work: OperationRequest) -> None:
    """Open the instance ``work`` is filed in again, as ``work`` HQ had given up on
    ends as it really did, unless another under its key is open."""

    row = work.instance
    if row is not None and open_row(row.workflow, row.key) is None:
        _open_again(row)


def _open_again(row: WorkflowInstance) -> None:
    WorkflowInstance.objects.filter(pk=row.pk).update(ended_at=None, ended_as=None, steps=[])


def _end(closing: Iterable[tuple[WorkflowInstance, Sequence]]) -> None:
    for row, sequence in closing:
        said = [Said.of(step).model_dump(mode="json", exclude_defaults=True) for step in sequence.steps]
        WorkflowInstance.objects.filter(pk=row.pk, ended_at=None).update(
            title=sequence.about,
            steps=said,
            ended_at=work_ended(row, sequence.steps) or row.opened_at,
            ended_as=_ended_as(sequence),
        )


def _last_said(row: WorkflowInstance, spec: SequenceSpec[Any], sequence: Sequence) -> Sequence | None:
    """The way ``row``, in which nothing waits, ends with, None while it has
    not ended: a step is left, or it stands failed by a reading
    (``SequenceSpec.stands_on``) that may be unread (``unread_since``), as
    HQ's own work never is. One whose only request
    was refused, or taken back, ends at the step that asked it, whatever is unread."""

    if not row.runs and row.requests and (held := row.requests[0]).state != ApprovalRequest.State.APPROVED:
        # One asked once its subject went all the way is the person's step again.
        left = (step for step in sequence.steps if not step.done)
        at = next(left, None) or next((step for step in sequence.steps if step.by == PERSON), sequence.steps[-1])
        steps = (Step(step.title, decided(held), held=str(held.pk)) if step is at else step for step in sequence.steps)
        return replace(sequence, steps=tuple(steps))
    if not over(sequence):
        return None
    if (
        sequence.at is None
        or sequence.at.standing.own
        or spec.stands_on is None
        or (subject := spec.being(row)) is None
    ):
        return sequence
    kinds = {age.kind for age in spec.stands_on(subject) if age is not None}
    return None if unread_since(row.opened_at, f"{row.key} {row.carries}", kinds) else sequence
