"""All the work HQ started, as one list: its jobs and its queued automation work, in the same words and row shape.

Each stays its own record, since the runner's lock and the worker's lease need
it as it is. The list is a database union, so a page costs the same however
much work has run.
"""

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict

from django.db.models import Case, CharField, Exists, F, IntegerField, OuterRef, Q, QuerySet, Value, When
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce, Collate, Concat, NullIf
from django.db.models.lookups import Exact
from django.utils import timezone
from django.utils.text import get_text_list
from pydantic import Field, with_config

from hq.domains.control_plane.models import OPERATION_LAPSE, OperationHost, OperationRequest, OperationState
from hq.domains.jobs.models import LAPSE as JOB_LAPSE, Job, JobState
lazy from hq.domains.control_plane.observations import OBSERVATIONS, ObservationSpec
lazy from hq.domains.jobs.runner import AUDIT_TYPE as JOB_AUDIT_TYPE

from .asks import DONE, FAILED, LIVE, QUEUED, RUNNING, Standing, read_standing
from .automation_runs import CHECK, capability_name, run_title
from .conditions import PROBLEMS, holding
from .display_words import Code
from .doors import NOBODY, Attribution
from .projection import Combined, read_once
from .quoted import Quoted
from .run_outcome import LEFT_OUT, OUTCOME, Ending
from .run_readings import Reading, StatedKind, worded
from .tone import Tally, Tone, Toned
from .ui import agreed, counted
lazy from . import automation_adoption
lazy from .app_update_approval import PULLED, PULLED_KIND, RECEIPT, RECEIPT_KIND
lazy from .automation_runs import run_profile
lazy from .cadence import AUTOMATION_WORK, CONTROLLER_REFRESH, automation_standing, swept
lazy from .controller import held
lazy from .entity_links import entity_link
lazy from .history import Acts, asked_by, asking, who_did_each
lazy from .host_recap import RECAP, RECAP_KIND
lazy from .labels import dotted, lower_first
lazy from .outbound_work import job_names
lazy from .read_requests import read_request_lifetime
lazy from .references import Kind
lazy from .resource_operations import FOLLOWED

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

    from .entity_links import EntityLink
    from .read_requests import ForcedRead

    class _Seen(TypedDict):
        seen: str
        title: str

    # An operation as ``seen_as_runs`` reads it.
    type SeenRun = WithAnnotations[OperationRequest, _Seen]

type Source = Literal["job", "run"]
JOB: Source = "job"
RUN: Source = "run"
# A read asked of the controller, which no list of work unions.
READ: Literal["read"] = "read"


class TaskOutcome(Toned):
    """What a run's task did on one host (the bridge's ``RunEvent``), in the
    tone a run's state takes for the same news: started while it is under way."""

    STARTED = "started", JobState.RUNNING.tone
    OK = "ok", Tone.GOOD
    CHANGED = "changed", Tone.GOOD
    SKIPPED = "skipped", Tone.NEUTRAL
    FAILED = "failed", Tone.SERIOUS
    UNREACHABLE = "unreachable", Tone.SERIOUS
    # The machine answered and refused the login's key.
    REFUSED = "refused", Tone.SERIOUS


@with_config(extra="forbid")
class RunEvent(TypedDict):
    """One task on one machine: started while it is under way, else how it ended."""

    host: Annotated[str, Field(max_length=253)]
    task: Annotated[str, Field(max_length=200)]
    outcome: Annotated[
        TaskOutcome,
        Field(
            description="How the task ended on its machine, or started while it is under way: refused where the "
            "machine answered and refused the login's key, unreachable where it could not be reached at all."
        ),
    ]
    message: Annotated[str, Field(max_length=500)]
    warnings: Annotated[
        list[Annotated[str, Field(max_length=500)]],
        Field(
            max_length=10,
            description="Each warning Ansible gave of the task, each in one line; empty when it gave none.",
        ),
    ]
    data: Annotated[
        str,
        Field(
            max_length=500,
            description="The task's message as JSON when it said data rather than words, with message empty; "
            "empty when it said words or nothing.",
        ),
    ]


@with_config(extra="forbid")
class RunProgress(TypedDict, total=False):
    """What a claimant says of its work as it renews the lease: a run's tasks so far."""

    events: Annotated[
        list[RunEvent],
        Field(
            max_length=200,
            description="A run's tasks so far, in the order they started, replacing what HQ held of them; left "
            "out, what HQ holds stands. An operation other than a run sends none.",
        ),
    ]


# Where a run's result holds its tasks so far, each a ``RunEvent``: written
# by its worker's renewals alone (``controller.renew_operation``) and read by
# ``run_events`` alone.
RUN_EVENTS = "events"
# How work in each state stands for a control that follows it (``asks.Standing``).
STANDS = {
    JobState.QUEUED: QUEUED,
    JobState.RUNNING: RUNNING,
    JobState.SUCCEEDED: DONE,
    JobState.FAILED: FAILED,
    JobState.LOST: FAILED,
    JobState.CANCELLED: FAILED,
}
# What a run says whose worker stopped reporting before it ended, so what it
# changed is unknown: while its lease has run out, and once HQ ends it
# (``Ending.UNKNOWN``).
STOPPED_REPORTING = "Stopped reporting"


class Problem(Toned):
    """An operation's state no ``JobState`` says."""

    # It ended and found something wrong (a ``Degraded`` or ``Drifted``
    # condition), so it never reads as done.
    PROBLEM_FOUND = "Problem found", Tone.ATTENTION
    # It waits while no worker will take it: neither under way nor waiting its turn.
    NOT_STARTED = "Not started", Tone.ATTENTION


def run_word(label: str) -> JobState | Problem:
    """The state a run's label (``state_label``) says."""

    return next(each for each in (*JobState, *Problem) if each.label == label)


PROBLEM_FOUND = Problem.PROBLEM_FOUND
NOT_STARTED = Problem.NOT_STARTED
# What a run or scan waiting its turn says it waits on, where it is followed,
# and what any other operation, which the controller takes, says.
WORKER_DUE = "HQ's playbook worker has not taken it yet."
CONTROLLER_DUE = "The controller has not taken it yet."
# The states of a run that has no outcome to say yet.
UNENDED = frozenset({OperationState.QUEUED, OperationState.CLAIMED})
# A kind of work whose latest run ended so is one to look at.
ENDED_BADLY = (JobState.FAILED, JobState.LOST)

# Newest first, with a stable tie-break.
NEWEST = ("-created_at", "-id")
# How many runs a machine's or an operation's page shows.
RECENT = 10

# A run's procedure is named on Runs by the command it is run through: what
# ``capability_name`` puts before and after the procedure's id. Any other
# operation is named by its action.
_RUN_KIND = tuple(capability_name("\0").split("\0"))


def _stated_kinds() -> dict[str, StatedKind]:
    """The readings only a playbook states, by kind."""

    return {PULLED: PULLED_KIND, RECEIPT: RECEIPT_KIND, RECAP: RECAP_KIND}


def wording(kind: str) -> ObservationSpec | StatedKind | None:
    """What HQ declares a reading of ``kind`` means: the swept reading's
    spec, or a playbook's own (``_stated_kinds``)."""

    return OBSERVATIONS.get(kind) or _stated_kinds().get(kind)


@dataclass(frozen=True, slots=True)
class RunEvidence:
    """What a piece of work shows for itself (``partials/_run_evidence.html``):
    its machines, its asker's correlation id, the worker holding it and until
    when while it is claimed, how many tries it took, its tasks' outcomes
    (each a ``RunEvent`` with its ``tone``), each reading its playbook
    stated, what each name served of the certificate it checked, and the
    result of an operation with no page of its own.

    ``stated`` is each reading its playbook stated, a ``{host, kind,
    records}`` per machine and kind, and ``preview`` (both from ``stated``)
    what it said a change would do, a ``{host, lines}`` per machine."""

    hosts: tuple[str, ...] = ()
    # The profile whose logins it plays as, for work a profile's worker
    # claims (a run, a scan, a try of the logins); empty for any other.
    profile: str = ""
    correlation: str = ""
    worker: str = ""
    lease_until: datetime | None = None
    attempts: int = 0
    events: tuple[dict[str, Any], ...] = ()
    stated: tuple[dict[str, Any], ...] = ()
    preview: tuple[dict[str, Any], ...] = ()
    # The certificate's fingerprint, and each name's answer (``matches_expected``).
    expected: str = ""
    consumers: tuple[dict[str, Any], ...] = ()
    raw: str = ""

    def __post_init__(self) -> None:
        # Every way a run's evidence is built reads its tasks through one parser.
        object.__setattr__(self, "events", tuple(run_event(event) for event in self.events))

    @property
    def under_way(self) -> tuple[dict[str, Any], ...]:
        """The tasks started and not yet ended while a worker holds the run."""

        return (
            tuple(event for event in self.events if event.get("outcome") == TaskOutcome.STARTED) if self.worker else ()
        )

    @property
    def readings(self) -> tuple[Reading, ...]:
        """Each reading in the words its kind declares (``wording``); one of a
        kind HQ declares none for is named and counted, its records left to
        ``raw_readings``."""

        return tuple(
            worded(str(each["kind"]), str(each["host"]), each["records"], wording(str(each["kind"])))
            for each in self.stated
        )

    def _toned(self, *tones: Tone) -> tuple[tuple[str, Tone], ...]:
        return tuple((said, Tone(tone)) for reading in self.readings for said, tone in reading.told if tone in tones)

    @property
    def amiss(self) -> tuple[tuple[str, Tone], ...]:
        """Each clause its readings' kinds word in a tone to act on, with that tone."""

        return self._toned(Tone.ATTENTION, Tone.SERIOUS)

    @property
    def warned(self) -> tuple[tuple[str, Tone], ...]:
        """Each task's warnings, listed in a line, in the tone to act on."""

        # The task and what Ansible warned of it are the playbook's own words.
        return tuple(
            (Quoted(dotted(str(event.get("task") or ""), get_text_list(event["warnings"], "and"))), Tone.ATTENTION)
            for event in self.events
            if event.get("warnings")
        )

    @property
    def told(self) -> str:
        """What its readings say it did, in a sentence: each clause to act
        on, else each its kind says in a good tone; "" where none says either.
        What each record is (a revision, a digest) is the run's detail. A
        task's warnings stand beside the task, never in what the run did."""

        said = [line for line, _tone in self.amiss or self._toned(Tone.GOOD)]
        return "; ".join(said[:1] + [lower_first(line) for line in said[1:]])

    @property
    def tallied(self) -> str:
        """How many of its tasks ended and what they did, in words ("8 tasks;
        2 changed something", "3 tasks; none changed anything and 1 failed");
        "" with none ended. Each task's outcome is the run's detail."""

        tally = Tally(str(event.get("outcome") or "") for event in self.events)
        ended = sum(tally[each] for each in TaskOutcome if each != TaskOutcome.STARTED)
        if not ended:
            return ""
        changed = tally[TaskOutcome.CHANGED]
        did = (
            f"{agreed(ended, 'it', str(changed))} changed something"
            if changed
            else agreed(ended, "it changed nothing", "none changed anything")
        )
        amiss = (f"{count} {outcome}" for count, outcome in tally.drawn(TaskOutcome) if outcome.tone == Tone.SERIOUS)
        return f"{counted(ended, 'task')}; {get_text_list([did, *amiss], 'and')}"

    @property
    def raw_readings(self) -> str:
        return json.dumps(list(self.stated), indent=2, sort_keys=True) if self.stated else ""

    @property
    def affected(self) -> tuple[dict[str, Any], ...]:
        return tuple(item for item in self.consumers if item.get("matches_expected") is False)

    @property
    def matched(self) -> int:
        return sum(1 for item in self.consumers if item.get("matches_expected") is True)

    def __bool__(self) -> bool:
        return bool(
            self.hosts
            or self.correlation
            or self.worker
            or self.attempts > 1
            or self.events
            or self.stated
            or self.affected
            or self.matched
            or self.raw
        )


@dataclass(frozen=True, slots=True)
class WorkRun:
    """One piece of work in the row every list of work draws."""

    source: Source | Literal["read"]
    id: str
    # What it is in words, and the name the list filters it by: a job's kind,
    # or the command a run's procedure is run through.
    title: str
    kind: str
    # Its state as seen (``JobState``'s value), and in words.
    state: str
    word: JobState | Problem
    # What it is doing or how it ended, in a sentence.
    note: str
    # Who asked for it, through which door, and who approved it, from its audit row.
    by: Attribution
    created_at: datetime
    started: datetime | None
    finished: datetime | None
    duration: float | None
    # What a run shows for itself; empty for a job.
    evidence: RunEvidence = RunEvidence()
    # How far along a job is, where it knows.
    percent: int | None = None
    # A run's effect as its playbook's record pins it, which asking for one,
    # and cancelling one, takes the authority of; empty for a job.
    effect: str = ""
    # What its reader may do to it where it is listed (``automation_runs.listed_with_actions``).
    actions: tuple[Any, ...] = ()
    # The key of the record an operation is queued against; empty for a job.
    resource: str = ""
    # What a read asked of the controller reads, which is no record's key.
    reads: EntityLink | None = None
    # A run in check mode, which changes nothing (``RunCommand.check``).
    preview: bool = False

    @property
    def tone(self) -> Tone:
        return self.word.tone

    @property
    def live(self) -> bool:
        """Whether it has yet to end, so a list showing it reads otherwise later."""

        return self.state in LIVE

    @property
    def stopped(self) -> tuple[str, str]:
        """The task it stopped on, once it ended badly, and what that said; the
        task "" where it stopped before any ran, said by its note."""

        failed = next(
            (
                event
                for event in self.evidence.events
                if event.get("outcome") in (TaskOutcome.FAILED, TaskOutcome.UNREACHABLE, TaskOutcome.REFUSED)
            ),
            None,
        )
        if failed is None:
            return "", self.note
        return str(failed.get("task") or ""), Quoted(str(failed.get("message") or ""))

    @property
    def record(self) -> EntityLink | None:
        """The record an operation is queued against, linked where it is shown,
        so a reader that only judges how the run stands reads no names."""

        return self.reads or (entity_link(Kind.RESOURCE, self.resource) if self.resource else None)

    @property
    def url(self) -> str:
        """Its own page, for a run, a scan or a try of the logins; "" for a job
        or any other operation (a merge, a reconcile), which has none."""

        return (
            run_url(self.id) if self.source == RUN and (operation_of(self.kind) or self.kind in AUTOMATION_WORK) else ""
        )


@dataclass(frozen=True, slots=True)
class WorkKind:
    """A kind of work by its latest run: the name the list filters it by, what
    it is called, and how that run is seen (``JobState``'s value)."""

    kind: str
    title: str
    state: str


def job_seen_state(now: datetime) -> Case:
    """``Job.seen_state`` as SQL, so a list filters and orders by what it shows."""

    return Case(When(JOB_LAPSE.q(now), then=Value(JobState.LOST)), default=F("state"), output_field=CharField())


def run_seen_state(now: datetime) -> Case:
    """A run's state as a job's is said, which ``OperationState`` shares but
    for a claim, where a run whose worker stopped reporting has stopped
    early: claimed with its lease run out, whether or not the next claim has
    ended it yet, as a job nothing has heard from has, and once HQ ends it
    (``Ending.UNKNOWN``)."""

    return Case(
        When(
            OPERATION_LAPSE.q(now)
            | Q(state=OperationState.CANCELLED, **{f"result__{OUTCOME}__ending": Ending.UNKNOWN}),
            then=Value(JobState.LOST),
        ),
        When(state=OperationState.CLAIMED, then=Value(JobState.RUNNING)),
        default=F("state"),
        output_field=CharField(),
    )


def operation_of(kind: str) -> str:
    """The procedure a run kind names, or "" when it names none."""

    start, end = _RUN_KIND
    return kind[len(start) : -len(end)] if kind.startswith(start) and kind.endswith(end) else ""


# What each side of the union selects, in its order.
_COLUMNS = ("source", "id", "seen", "created_at", "title", "lead")


def _job_title() -> Case:
    """What a job is called: its declaration's name, else what its run stored,
    else its kind. Case-blind, so the list sorts by it as it reads."""

    declared = (When(kind=kind, then=Value(name)) for kind, name in job_names().items())
    return Collate(
        Case(*declared, default=Coalesce(NullIf(F("label"), Value("")), F("kind")), output_field=CharField()),
        "NOCASE",
    )


def _run_title() -> Collate:
    """``run_title`` of a run, a preview's included, or any other operation's
    action in words (a scan's among them), as SQL. Case-blind, so the list
    sorts by it as it reads."""

    operation, titles = KT("input__operation"), automation_adoption.playbook_titles()

    def runs(check: bool) -> Case:
        titled = (
            When(Exact(operation, Value(playbook)), then=Value(run_title(playbook, titles, check=check)))
            for playbook in titles
        )
        unadopted = Concat(Value(run_title("", {}, check=check)), operation, output_field=CharField())
        return Case(*titled, default=unadopted, output_field=CharField())

    run = Case(When(Q(**{f"input__{CHECK}": True}), then=runs(True)), default=runs(False), output_field=CharField())
    acted = (
        When(action=action, then=Value(action.label))
        for action in OperationRequest.Action
        if action != OperationRequest.Action.RUN
    )
    return Collate(Case(*acted, default=run, output_field=CharField()), "NOCASE")


def _run_kind() -> Case:
    """``capability_name`` of the run's procedure, or any other operation's action, as SQL."""

    start, end = _RUN_KIND
    return Case(
        When(
            action=OperationRequest.Action.RUN,
            then=Concat(Value(start), KT("input__operation"), Value(end), output_field=CharField()),
        ),
        default=F("action"),
        output_field=CharField(),
    )


def _jobs_latest() -> Exists:
    """Where a job is its kind's latest run."""

    return ~Exists(Job.objects.filter(kind=OuterRef("kind"), created_at__gt=OuterRef("created_at")))


def _runs_latest() -> Exists:
    """Where an operation is the latest of its action on its record: a run its procedure's, a scan its source's."""

    later = OperationRequest.objects.filter(
        resource=OuterRef("resource"), action=OuterRef("action"), created_at__gt=OuterRef("created_at")
    )
    return ~Exists(later)


def _lead(latest: Exists) -> Case:
    """0 where the row is its kind's latest run and it ended badly, else 1."""

    return Case(When(latest & Q(seen__in=ENDED_BADLY), then=Value(0)), default=Value(1), output_field=IntegerField())


def _rows(rows: QuerySet, source: Source) -> QuerySet:
    """One source's side of the union, unordered as a compound statement's parts must be."""

    return rows.annotate(source=Value(source, output_field=CharField())).values_list(*_COLUMNS).order_by()


def work(search: str = "") -> Combined:
    """Every job and run as ``_COLUMNS`` rows, those whose words hold
    ``search``, each part narrowed by ``seen`` (a ``JobState`` value as seen)
    and ``kind`` (a job's kind or a run's command name) and cut in the
    database; ``hydrated`` turns a page of it into ``WorkRun`` rows."""

    now = timezone.now()
    jobs = Job.objects.annotate(seen=job_seen_state(now), title=_job_title())
    runs = seen_as_runs(OperationRequest.objects.all(), now).annotate(kind=_run_kind())
    if search:
        jobs = jobs.filter(Q(label__icontains=search) | Q(note__icontains=search))
        runs = runs.annotate(procedure=KT("input__operation"), said=KT("result__message")).filter(
            Q(procedure__icontains=search) | Q(title__icontains=search) | Q(said__icontains=search)
        )
    return Combined(
        (_rows(jobs.annotate(lead=_lead(_jobs_latest())), JOB), _rows(runs.annotate(lead=_lead(_runs_latest())), RUN))
    )


def on_hosts(hosts: Iterable[str]) -> Q:
    """The work that acted on any of the machines ``hosts`` names, by their
    canonical names: by subquery, so a run on two of them is one row. A job
    acts on none, and its id is never a run's."""

    return Q(pk__in=OperationHost.objects.filter(host__in=hosts).values("operation"))


def work_kinds() -> list[WorkKind]:
    """Each kind of work that has run, once by what it is called, A to Z, by
    its latest run: what the list is filtered by, and what failed on its last
    run, read once for a page that asks both.

    Kinds that share a title are one kind of work to a reader (the job that
    files a try of the logins and the tries it files), so they stand as one,
    named by all their kinds as the filter takes several, in the worse of
    their states."""

    return read_once("work_runs.kinds", _titled)


def _titled() -> list[WorkKind]:
    kinds: dict[str, list[WorkKind]] = {}
    for found in sorted(_kinds(), key=lambda found: found.kind):
        kinds.setdefault(found.title, []).append(found)
    return sorted(
        (
            WorkKind(
                ",".join(found.kind for found in alike),
                title,
                next((found.state for found in alike if found.state in ENDED_BADLY), alike[0].state),
            )
            for title, alike in kinds.items()
        ),
        key=lambda found: found.title.casefold(),
    )


def _kinds() -> list[WorkKind]:
    """Each kind of work that has run, by its latest run."""

    now = timezone.now()
    jobs = (
        Job.objects.annotate(seen=job_seen_state(now), title=_job_title(), named=F("kind"))
        .filter(_jobs_latest())
        .values_list("named", "title", "seen")
        .order_by()
    )
    runs = (
        OperationRequest.objects.annotate(seen=run_seen_state(now), title=_run_title(), named=_run_kind())
        .filter(_runs_latest())
        .values_list("named", "title", "seen")
        .order_by()
    )
    titles = automation_adoption.playbook_titles()
    latest: dict[str, WorkKind] = {}
    for named, title, seen in jobs.union(runs, all=True).order_by():
        # A kind asked of several records (a restart) stands as its worst latest
        # run, and of two latest made in the same instant one names it.
        if named not in latest or seen in ENDED_BADLY:
            operation = operation_of(named)
            latest[named] = WorkKind(named, run_title(operation, titles) if operation else title, seen)
    return list(latest.values())


def seen_as_runs(operations: QuerySet, now: datetime | None = None) -> QuerySet:
    """``operations`` with the state each is seen in (``run_seen_state``) and
    what each is called, as ``run_rows`` reads them."""

    return operations.annotate(seen=run_seen_state(now or timezone.now()), title=_run_title())


def _untaken(operation: OperationRequest, seen: JobState, said: dict[str, str]) -> str:
    """What a run or scan that waits is waiting for, in a sentence, while the
    playbook worker that takes it does not report; "" while it does, or
    for anything else. ``said`` keeps each profile's, so a list asks once."""

    if seen != JobState.QUEUED or operation.action not in AUTOMATION_WORK:
        return ""
    profile = run_profile(operation)
    if profile not in said:
        said[profile] = automation_standing(profile).cannot("")
    return said[profile]


def _held(operation: OperationRequest, seen: JobState, said: dict[str, str]) -> str:
    """Why queued work a controller does is offered to no claim
    (``controller.held``), "" for any other. ``said`` keeps every held one's,
    so a list asks once."""

    if seen != JobState.QUEUED or operation.action in AUTOMATION_WORK:
        return ""
    if _HELD not in said:
        said[_HELD] = ""
        said.update(held(OperationRequest.objects.exclude(action__in=AUTOMATION_WORK)))
    return said.get(str(operation.pk), "")


# Where ``said`` notes that ``_held`` has asked.
_HELD = "controller.held"


def run_rows(operations: Iterable[SeenRun], now: datetime | None = None) -> list[WorkRun]:
    """Operations read through ``seen_as_runs`` as the row every list of work
    draws, who asked for each read in one query."""

    found = list(operations)
    return _seen_rows(found, now, asked_by(OperationRequest, found))


def standings(operations: Iterable[SeenRun], now: datetime | None = None) -> list[Standing]:
    """How each operation read through ``seen_as_runs`` stands, as
    ``standing_of`` says it, reading no audit row: a derivation that shows
    only how a run stands is then not derived again by every audited write."""

    return [standing_of(run) for run in _seen_rows(list(operations), now, {})]


def _seen_rows(found: list[SeenRun], now: datetime | None, who: Mapping[str, Attribution]) -> list[WorkRun]:
    now = now or timezone.now()
    said: dict[str, str] = {}
    return [
        _run_row(
            operation,
            JobState(operation.seen),
            operation.title,
            now,
            who.get(str(operation.pk), NOBODY),
            untaken=_untaken(operation, JobState(operation.seen), said),
            held=_held(operation, JobState(operation.seen), said),
        )
        for operation in found
    ]


def controllers_waiting(limit: int = 50) -> list[WorkRun]:
    """The operations the controller has to take or is taking, oldest first:
    every action but a run or a scan, which HQ's playbook worker takes. One
    no claim is offered yet says why (``controller.held``)."""

    waiting = OperationRequest.objects.filter(state__in=UNENDED).exclude(action__in=AUTOMATION_WORK)
    return run_rows(seen_as_runs(waiting.select_related("resource").order_by("created_at"))[:limit])


def run_of(operation_id: str, now: datetime | None = None) -> tuple[WorkRun, OperationRequest] | None:
    """The run or scan ``operation_id`` names as its page shows it, with its
    record; None for an id no listed run has."""

    now = now or timezone.now()
    listed = OperationRequest.objects.filter(pk=operation_id, action__in=AUTOMATION_WORK).select_related("resource")
    found = seen_as_runs(listed, now).first()
    if found is None:
        return None
    who = asked_by(OperationRequest, (found,)).get(str(found.pk), NOBODY)
    seen = JobState(found.seen)
    return _run_row(found, seen, found.title, now, who, untaken=_untaken(found, seen, {})), found


def run_url(operation_id: str) -> str:
    """The page of the run or scan ``operation_id``."""

    return entity_link(Kind.RUN, operation_id).url


def run_row(operation: OperationRequest) -> WorkRun:
    """One operation, read again, as the row every list of work draws."""

    return run_rows(seen_as_runs(OperationRequest.objects.filter(pk=operation.pk).select_related("resource")))[0]


def run_hosts() -> list[str]:
    """Each machine a run has acted on, by its canonical name, A to Z: a scan acts on none."""

    return list(OperationHost.objects.order_by("host").values_list("host", flat=True).distinct())


def asked_with(correlations: Iterable[str]) -> Q:
    """The runs asked for with any of ``correlations``, by subquery as
    ``on_hosts`` reads: a job carries none."""

    return Q(pk__in=OperationRequest.objects.filter(input__correlation__in=list(correlations)).values("pk"))


def run_correlations() -> list[str]:
    """Each correlation id a run was asked with, A to Z."""

    said = OperationRequest.objects.filter(action__in=AUTOMATION_WORK).values_list("input__correlation", flat=True)
    return sorted({str(each) for each in said.distinct() if each})


def hydrated(rows: Iterable[Sequence[Any]]) -> list[WorkRun]:
    """A page of ``work_rows`` as ``WorkRun`` rows, in its order, read with one query per source."""

    page = list(rows)
    ids: dict[str, list[Any]] = {JOB: [], RUN: []}
    for source, pk, *_rest in page:
        ids[source].append(pk)
    jobs = Job.objects.in_bulk(ids[JOB]) if ids[JOB] else {}
    runs = OperationRequest.objects.select_related("resource").in_bulk(ids[RUN]) if ids[RUN] else {}
    # Who started each, from the audit row each wrote first, both kinds in one read.
    who = dict(
        zip(
            (JOB, RUN),
            who_did_each(Acts((JOB_AUDIT_TYPE,), ids[JOB]), asking(OperationRequest, runs.values())),
            strict=True,
        )
    )
    now = timezone.now()
    said: dict[str, str] = {}
    built: list[WorkRun] = []
    for source, pk, seen, _created, title, _lead in page:
        by = who[source].get(str(pk), NOBODY)
        if source == JOB:
            built.append(job_run(jobs[pk], title, by))
        else:
            run, stands = runs[pk], JobState(seen)
            untaken, held_by = _untaken(run, stands, said), _held(run, stands, said)
            built.append(_run_row(run, stands, title, now, by, untaken=untaken, held=held_by))
    return built


def job_run(job: Job, title: str = "", by: Attribution = NOBODY) -> WorkRun:
    """A job as the row every list of work draws, called ``title`` (its kind
    when none is given) and started by ``by``."""

    seen = JobState(job.seen_state)
    return WorkRun(
        source=JOB,
        id=str(job.pk),
        title=title or job.kind,
        kind=job.kind,
        state=seen.value,
        word=seen,
        note=Quoted(job.seen_error if seen in ENDED_BADLY else job.note),
        by=by,
        created_at=job.created_at,
        started=job.started_at,
        finished=job.finished_at,
        duration=job.duration_seconds,
        percent=100 if seen == JobState.SUCCEEDED else job.percent,
    )


def read_run(read: ForcedRead) -> WorkRun:
    """A read asked of the controller, waiting its turn since it was asked, by what it reads."""

    return WorkRun(
        source=READ,
        id="",
        title=CONTROLLER_REFRESH.words(),
        kind=CONTROLLER_REFRESH.name,
        state=JobState.QUEUED.value,
        word=JobState.QUEUED,
        note="",
        by=NOBODY,
        created_at=read.requested_at,
        started=None,
        finished=None,
        duration=None,
        reads=read.reads,
    )


def standing_of(run: WorkRun) -> Standing:
    """How a job or a run stands, for a control that follows it and every
    card that names it: waiting its turn, the worker it waits on; under way,
    the task its worker runs now and how far it has got. A run that will not
    start while no worker takes it has ended, so no page follows it."""

    state = FAILED if run.word == NOT_STARTED else STANDS[JobState(run.state)]
    now = get_text_list(
        [dotted(str(event.get("task") or ""), event["message"]) for event in run.evidence.under_way], "and"
    )
    controllers = run.kind in OperationRequest.Action.values and run.kind not in AUTOMATION_WORK
    waits = (CONTROLLER_DUE if controllers else WORKER_DUE) if state == QUEUED and run.source == RUN else ""
    note = run.note or now or waits
    return Standing(state, note, since=run.created_at, percent=run.percent, word=run.word.label, url=run.url)


@dataclass(frozen=True, slots=True)
class Followed:
    """How the newest operation asked of one record for one verb stands, and
    whether the part of a page that shows it still follows it once it ended
    well: until the reading of its record's kind taken after it is in, which
    shows what it changed, and then it is idle."""

    standing: Standing
    settling: bool = False


_ASKED = "work_runs.asked_operations"


def _asked_operations() -> dict[tuple[str, str], tuple[WorkRun, OperationRequest]]:
    """The newest operation of each record and followed verb asked for while
    a read it asks for stands, read once for every control a page draws.

    A control reads only how each stands (``standing_of``), so the run is
    built without what a list of work names: its title and who asked.
    """

    now = timezone.now()
    found = OperationRequest.objects.filter(created_at__gte=now - read_request_lifetime(), action__in=FOLLOWED)
    seen = found.select_related("resource").annotate(seen=run_seen_state(now)).order_by("created_at")
    newest = {(operation.resource.key, operation.action): operation for operation in seen}
    said: dict[str, str] = {}
    return {
        key: (_run_row(operation, stands, "", now, NOBODY, held=_held(operation, stands, said)), operation)
        for key, operation in newest.items()
        for stands in (JobState(operation.seen),)
    }


def asked_operation(key: str, action: str) -> Followed:
    """How the operation last asked of the record ``key`` for ``action`` stands."""

    found = read_once(_ASKED, _asked_operations).get((key, action))
    if found is None:
        return Followed(Standing())
    run, operation = found
    standing = standing_of(run)
    kind = operation.resource.kind
    if standing.state != DONE or not swept(kind):
        return Followed(standing)
    read = read_standing((kind,), operation.completed_at or operation.updated_at)
    return Followed(standing, settling=True) if read.live else Followed(Standing())


def standing_tone(state: str, word: str) -> str:
    """The tone of the job state ``word`` names, else of the one ``state`` stands for; "" for idle."""

    seen = next((seen for seen in JobState if seen.label == word), None)
    seen = seen or next((seen for seen, stands in STANDS.items() if stands == state), None)
    return seen.tone if seen else ""


def standing_word(state: str) -> str:
    """A control's state (``asks.Standing``) in the word its job state is said in; "" for idle."""

    return next((seen.label for seen, stands in STANDS.items() if stands == state), "")


def _run_row(
    operation: OperationRequest,
    seen: JobState,
    title: str,
    now: datetime,
    by: Attribution,
    *,
    untaken: str = "",
    held: str = "",
) -> WorkRun:
    """One operation as the row every list of work draws; one that waits
    while no worker will take it (``untaken``) says it has not started, and
    why, and one no claim is offered yet (``held``) says why."""

    asked = operation.input or {}
    result = operation.result or {}
    status = result.get("status") or {}
    # None once the record it was done to is gone, as a merge's pull request is.
    record = operation.resource
    claimed = operation.state == OperationState.CLAIMED
    lapsed = seen == JobState.LOST and claimed
    stuck = seen == JobState.QUEUED and bool(untaken)
    problem = next(iter(holding(result.get("conditions"), *PROBLEMS)), None) if seen == JobState.SUCCEEDED else None
    word = NOT_STARTED if stuck else PROBLEM_FOUND if problem else seen
    started, finished = operation.claimed_at, operation.completed_at
    evidence = RunEvidence(
        hosts=tuple(asked.get("hosts") or ()),
        profile=run_profile(operation) if operation.action in AUTOMATION_WORK else "",
        correlation=str(asked.get("correlation") or ""),
        worker=operation.claimed_by if claimed else "",
        lease_until=operation.lease_expires_at if claimed else None,
        attempts=operation.attempt_count,
        events=run_events(result),
        **stated(result),
        expected=str(status.get("expected_fingerprint_sha256") or ""),
        consumers=tuple(status.get("consumers") or ()),
        # A run or a scan has a page of its own, where its record is.
        raw=""
        if operation.action in AUTOMATION_WORK or not result
        else json.dumps(shown_result(result), indent=2, sort_keys=True, default=str),
    )
    return WorkRun(
        source=RUN,
        id=str(operation.pk),
        # As the author wrote it (``quoted.Quoted``), which SQL's copy is not.
        title=str(operation) if operation.action == OperationRequest.Action.RUN else title,
        kind=_kind_of(operation.action, str(asked.get("operation") or "")),
        state=seen.value,
        word=word,
        # A run not yet ended says only its state, in the State column, unless
        # it will not start.
        note=untaken
        if stuck
        else STOPPED_REPORTING
        if lapsed
        else held
        if operation.state in UNENDED
        else _said(operation, problem, evidence),
        by=by,
        created_at=operation.created_at,
        started=started,
        finished=finished,
        # A lapsed run was last heard from when its lease ran out.
        duration=_seconds(started, finished or (operation.lease_expires_at if lapsed else now)),
        evidence=evidence,
        effect=str((record.spec or {}).get("effect", "")) if record else "",
        resource=record.key if record else "",
        preview=asked.get(CHECK) is True,
    )


def _kind_of(action: str, procedure: str) -> str:
    """What the list filters an operation by: the command a run's procedure
    is run through, else its action."""

    return capability_name(procedure) if action == OperationRequest.Action.RUN else action


def _said(operation: OperationRequest, problem: dict[str, Any] | None, evidence: RunEvidence) -> str:
    """How an ended operation went, in a sentence: a run's from how it ended
    (``run_said``); any other's the condition that says what went wrong,
    else what its controller said."""

    result = operation.result or {}
    if operation.action == OperationRequest.Action.RUN:
        return run_said(result, evidence)
    said = result.get("message") or ""
    if operation.state == OperationState.FAILED:
        active = holding(result.get("conditions"))
        return Quoted((active[0].get("message") if active else "") or said)
    return Quoted((problem or {}).get("message") or said)


def run_said(result: Mapping[str, Any], evidence: RunEvidence | None = None) -> str:
    """What an ended run did, in a sentence, from how it ended (``ended_as``),
    then what its report left out: one that ran to the end says what its
    readings say, else the result its playbook stated, else how its tasks
    ended; one that failed names the task and machine; one cancelled says
    why HQ called it off and how far its tasks got. "" for one HQ holds no
    ending of."""

    found = result.get(OUTCOME)
    if not found:
        return ""
    evidence = evidence or RunEvidence(events=run_events(dict(result)), **stated(dict(result)))
    message = Quoted(found["message"])
    task, host = found["task"], found["host"]
    match Ending(found["ending"]):
        case Ending.SUCCEEDED:
            said = evidence.told or message or (f"Ran {evidence.tallied}" if evidence.tallied else "")
        case Ending.TASK_FAILED:
            said = f"{task} failed on {host}"
        case Ending.UNREACHABLE:
            said = f"{host} could not be reached"
        case Ending.KEY_REFUSED:
            said = f"{host} refused the key for {found['message']}"
        case Ending.ERRORED | Ending.REFUSED:
            said = message
        case Ending.TIMED_OUT:
            said = "Ran past its timeout"
        case Ending.CANCELLED:
            # Why HQ called it off, where it did (``infrastructure.CALLED_OFF``).
            tallied = evidence.tallied
            said = dotted(found["message"], f"Cancelled after {tallied}" if tallied else "")
        case Ending.PAUSED:
            said = "Stopped while its asker is paused or blocked"
        case Ending.LEASE_LOST:
            said = dotted("Stopped when its lease could not be renewed", message)
        case Ending.UNKNOWN:
            said = STOPPED_REPORTING
    return dotted(said, result.get(LEFT_OUT) or "")


def shown_result(result: dict[str, Any]) -> dict[str, Any]:
    """An operation's result less the certificate, which is on its record's
    page: a row of history is not a second copy."""

    status = result.get("status") or {}
    return {**result, "status": {k: v for k, v in status.items() if k != "certificate_pem"}} if status else result


def run_events(result: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    """A run's tasks so far from its result, in the order they started."""

    return tuple(result.get(RUN_EVENTS) or ())


def run_event(reported: Mapping[str, Any]) -> dict[str, Any]:
    """One task as a page draws it: its outcome as HQ declares it
    (``TaskOutcome``), or as the bridge named it where HQ does not, what it
    said as the playbook's own words, and what it said as data as code."""

    outcome = reported.get("outcome") or ""
    outcome = next((each for each in TaskOutcome if each == outcome), outcome)
    return {
        **reported,
        "message": Quoted(reported.get("message") or ""),
        "data": Code(reported.get("data") or ""),
        "warnings": list(reported.get("warnings") or ()),
        "outcome": outcome,
        "tone": outcome.tone if isinstance(outcome, TaskOutcome) else "",
    }


class Stated(TypedDict):
    stated: tuple[dict[str, Any], ...]
    preview: tuple[dict[str, Any], ...]


def stated(result: dict[str, Any]) -> Stated:
    """What a run's playbook stated, as ``RunEvidence``'s ``stated`` and ``preview``: each
    reading by machine then kind, with its records, and what a change would do by machine,
    with its lines, each A to Z."""

    said = result.get("stated") or {}
    readings, preview = said.get("readings") or {}, said.get("preview") or {}
    return {
        "stated": tuple(
            {"host": host, "kind": kind, "records": list(records)}
            for host, kinds in sorted(readings.items())
            for kind, records in sorted(kinds.items())
        ),
        "preview": tuple({"host": host, "lines": list(lines)} for host, lines in sorted(preview.items())),
    }


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return max(timedelta(0), end - start).total_seconds()


def runs_on(host: str, limit: int = RECENT) -> list[WorkRun]:
    """The latest runs that acted on the machine ``host``, newest first."""

    return hydrated(work().kept(on_hosts((host,))).order_by(*NEWEST)[:limit])


def recent_runs(operation_id: str, limit: int = RECENT) -> list[WorkRun]:
    """The latest runs of the procedure ``operation_id``, newest first."""

    return hydrated(work().kept(Q(kind=capability_name(operation_id))).order_by(*NEWEST)[:limit])
