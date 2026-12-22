"""All the work HQ started, as one list: its jobs and its queued automation work, in the same words and row shape.

Each stays its own record, since the runner's lock and the worker's lease need
it as it is. The list is a database union, so a page costs the same however
much work has run.
"""

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from django.db.models import BooleanField, Case, CharField, Exists, F, OuterRef, Q, QuerySet, Value, When
from django.db.models.expressions import RawSQL
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce, Collate, Concat, NullIf
from django.db.models.lookups import Exact
from django.utils import timezone
from django.utils.text import get_text_list

from hq.domains.control_plane.models import (
    OPERATION_LAPSE,
    UNENDED,
    ManagedResource,
    OperationHost,
    OperationRequest,
    OperationState,
)
from hq.domains.jobs.models import LAPSE as JOB_LAPSE, Job, JobState
lazy from hq.domains.jobs.runner import AUDIT_TYPE as JOB_AUDIT_TYPE, SCHEDULER

from .asks import DONE, FAILED, LIVE, UNSTATED, Standing, read_standing
from .automation_runs import CHECK, RUN_END, RUN_START, capability_name, run_title
from .conditions import PROBLEMS, READY, held_since, holding
from .doors import NOBODY, Attribution
from .projection import Combined, projected, read_once
from .quoted import Quoted
from .run_evidence import STOPPED_REPORTING, RunEvidence, run_events, run_said, stated, stopped_at
from .run_outcome import OUTCOME, Ending
from .security import CONTROLLER_INTERFACE, Capability, Principal
from .tone import Phrase, Tone, Toned
lazy from . import automation_adoption, held_answer, pages
lazy from .automation_runs import claimant, run_authority, run_profile
lazy from .cadence import AUTOMATION_WORK, CONTROLLER_REFRESH, automation_standing, swept
lazy from .capabilities import capability_spec
lazy from .controller import held
lazy from .derivations import as_of
lazy from .entity_links import entity_link, kind_label, record_name
lazy from .history import Acts, asked_by, asking, who_did_each
lazy from .labels import dotted
lazy from .outbound_work import job_names
lazy from .read_requests import read_request_lifetime
lazy from .references import Kind
lazy from .resource_operations import ACTION_CAPABILITY, FOLLOWED

if TYPE_CHECKING:
    from .entity_links import EntityLink
    from .pages import PageAction
    from .read_requests import ForcedRead

type Source = Literal["job", "run"]
JOB: Source = "job"
RUN: Source = "run"
# A read asked of the controller, which no list of work unions.
READ: Literal["read"] = "read"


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
# A kind of work whose latest run ended so is one to look at.
ENDED_BADLY = (JobState.FAILED, JobState.LOST)

# Newest first, with a stable tie-break.
NEWEST = ("-created_at", "-id")
# How many runs a machine's or an operation's page shows.
RECENT = 10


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
    evidence: RunEvidence = field(default_factory=RunEvidence)
    # How far along a job is, where it knows.
    percent: int | None = None
    # The id of the procedure a run runs; empty for a job or any other operation.
    procedure: str = ""
    # A run's effect as its playbook's record pins it, which asking for one,
    # and cancelling one, takes the authority of; empty for a job.
    effect: str = ""
    # What its reader may do to it where it is listed (``listed_with_actions``).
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
    def record(self) -> EntityLink | None:
        """The record an operation is queued against, linked where it is shown,
        so a reader that only judges how the run stands reads no names."""

        return self.reads or (entity_link(Kind.RESOURCE, self.resource) if self.resource else None)

    @property
    def url(self) -> str:
        """Its own page, for any operation; "" for a job, which has none."""

        return run_url(self.id) if self.source == RUN else ""


@dataclass(frozen=True, slots=True)
class WorkKind:
    """A kind of work by its latest run: the name the list filters it by, what
    it is called, how that run is seen (``JobState``'s value), and whether it
    is still failing (``_failing``)."""

    kind: str
    title: str
    state: str
    failing: bool = False


def job_seen_state(now: datetime) -> Case:
    """``Job.seen_state`` as SQL, so a list filters and orders by what it shows."""

    return Case(When(JOB_LAPSE.q(now), then=Value(JobState.LOST)), default=F("state"), output_field=CharField())


def run_seen_state(now: datetime) -> Case:
    """A run's state as a job's is said, which ``OperationState`` shares but
    for a claim, where a run whose worker stopped reporting has stopped
    early: claimed with its lease run out, whether or not the next claim has
    ended it yet, as a job nothing has heard from has, and once HQ ends it
    (``Ending.UNKNOWN``)."""

    state, ending = _UNHEARD
    return Case(
        When(
            OPERATION_LAPSE.q(now) | Q(state=state, **{f"result__{OUTCOME}__ending": ending}), then=Value(JobState.LOST)
        ),
        When(state=OperationState.CLAIMED, then=Value(JobState.RUNNING)),
        default=F("state"),
        output_field=CharField(),
    )


# The state and ending of a run HQ ended once its worker stopped reporting.
_UNHEARD = (OperationState.CANCELLED, Ending.UNKNOWN)


def seen_state(operation: OperationRequest, now: datetime) -> JobState:
    """``run_seen_state`` of one operation already read, from the same lapse
    and ending, so a row is built from what its caller holds."""

    state, ending = _UNHEARD
    outcome = (operation.result or {}).get(OUTCOME) or {}
    if OPERATION_LAPSE.holds(operation, now) or (operation.state == state and outcome.get("ending") == ending):
        return JobState.LOST
    return JobState.RUNNING if operation.state == OperationState.CLAIMED else JobState(operation.state)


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


# Work on a record HQ keeps of its own (a source, its logins), named by its
# action alone, as its page is; a try of logins by the profile that plays them too.
_ITS_OWN = (OperationRequest.Action.SCAN, OperationRequest.Action.TRY_LOGINS)
_TRIES = OperationRequest.Action.TRY_LOGINS
_BETWEEN = ": "


def record_words(resource: ManagedResource) -> str:
    """A record as its page names it: its kind's label, then its name where that says more."""

    label = kind_label(resource.kind)
    name = record_name(resource.kind, resource.spec or {}, resource.key)
    return label if name == label else f"{label} {name}"


def operation_name(operation: OperationRequest) -> str:
    """What ``operation`` is called: a playbook's run by its title, any other
    by what it does and the record it does it to. The one name Runs, a run's
    own page and the audit log give it; ``operation_titles`` is the same in
    SQL, from the same words."""

    asked = operation.input or {}
    if operation.action == OperationRequest.Action.RUN:
        return run_title(
            str(asked.get("operation") or ""), automation_adoption.playbook_titles(), check=asked.get(CHECK) is True
        )
    if operation.action == _TRIES and operation.resource is not None:
        return f"{operation.get_action_display()}{_BETWEEN}{run_profile(operation)}"
    if operation.action in _ITS_OWN or operation.resource is None:
        return operation.get_action_display()
    return f"{operation.get_action_display()}{_BETWEEN}{record_words(operation.resource)}"


def verbs() -> Case:
    """Each operation's action in its label's words, as SQL."""

    return Case(
        *(When(action=action, then=Value(action.label)) for action in OperationRequest.Action), output_field=CharField()
    )


@projected
def _records() -> dict[object, tuple[str, str]]:
    """``record_words`` of each record any operation was asked of, and the
    profile a try of its logins plays as, read once for a page."""

    asked = ManagedResource.objects.filter(pk__in=OperationRequest.objects.values("resource"))
    return {
        resource.pk: (record_words(resource), claimant((resource.spec or {}).get("privilege"))) for resource in asked
    }


def operation_titles() -> Collate:
    """``operation_name`` as SQL, for a list that sorts and searches by it. Case-blind, so it sorts as it reads."""

    operation, titles = KT("input__operation"), automation_adoption.playbook_titles()

    def runs(check: bool) -> Case:
        titled = (
            When(Exact(operation, Value(playbook)), then=Value(run_title(playbook, titles, check=check)))
            for playbook in titles
        )
        unadopted = Concat(Value(run_title("", {}, check=check)), operation, output_field=CharField())
        return Case(*titled, default=unadopted, output_field=CharField())

    run = Case(When(Q(**{f"input__{CHECK}": True}), then=runs(True)), default=runs(False), output_field=CharField())
    # A record no longer there, or asked of after the page's read, leaves the verb alone.
    record, profile = (
        Case(
            *(When(resource=pk, then=Value(f"{_BETWEEN}{said[which]}")) for pk, said in _records().items()),
            default=Value(""),
            output_field=CharField(),
        )
        for which in (0, 1)
    )
    done = Case(
        When(action=_TRIES, then=Concat(verbs(), profile)),
        When(action__in=_ITS_OWN, then=verbs()),
        default=Concat(verbs(), record),
        output_field=CharField(),
    )
    return Collate(
        Case(When(action=OperationRequest.Action.RUN, then=run), default=done, output_field=CharField()), "NOCASE"
    )


def _run_procedure() -> Case:
    """A run's procedure, "" for any other operation, as SQL."""

    run = When(action=OperationRequest.Action.RUN, then=KT("input__operation"))
    return Case(run, default=Value(""), output_field=CharField())


def _run_kind() -> Case:
    """``_kind_of`` as SQL, with ``capability_name``'s words either side of the procedure."""

    run = Concat(Value(RUN_START), KT("input__operation"), Value(RUN_END), output_field=CharField())
    return Case(When(action=OperationRequest.Action.RUN, then=run), default=F("action"), output_field=CharField())


def _jobs_latest() -> Exists:
    """Where a job is its kind's latest run."""

    return ~Exists(Job.objects.filter(kind=OuterRef("kind"), created_at__gt=OuterRef("created_at")))


def _runs_latest() -> Exists:
    """Where an operation is the latest of its action on its record: a run its procedure's, a scan its source's."""

    later = OperationRequest.objects.filter(
        resource=OuterRef("resource"), action=OuterRef("action"), created_at__gt=OuterRef("created_at")
    )
    return ~Exists(later)


def _superseded(now: datetime) -> list[str]:
    """Each operation, latest of its action on its record and ended badly,
    whose record has read Ready since it ended: what it was asked to make
    true holds, so it fails no more though its run keeps its state. Read
    once for a page."""

    def build() -> list[str]:
        ended = OperationRequest.objects.annotate(seen=run_seen_state(now)).filter(_runs_latest(), seen__in=ENDED_BADLY)
        return [
            str(operation.pk)
            for operation in ended.select_related("resource")
            if operation.resource is not None
            and (ready := held_since(operation.resource.conditions, READY)) is not None
            and ready > (operation.completed_at or operation.updated_at)
        ]

    return read_once("work_runs.superseded", build)


def _failing(latest: Exists, now: datetime) -> Q:
    """Where a row is its kind's latest run and ended badly, and nothing has
    superseded it since (``_superseded``): what Runs names as still failing,
    and leads with."""

    return latest & Q(seen__in=ENDED_BADLY) & ~Q(pk__in=_superseded(now))


def _holds(condition: Q) -> Case:
    """Whether a row meets ``condition``, as a column of its own."""

    return Case(When(condition, then=Value(True)), default=Value(False), output_field=BooleanField())


def _routine() -> Q:
    """A job that is HQ's own bookkeeping: started by its schedule, ended
    well and saying nothing it did, which Runs leaves out until asked."""

    return Q(actor=SCHEDULER, state=JobState.SUCCEEDED, note="")


def _routine_run() -> Q:
    """An operation that is HQ's own upkeep, as ``_routine`` is a job's: its
    controller asked for it, and it ended well changing nothing and finding
    no problem."""

    problem = RawSQL(
        "EXISTS (SELECT 1 FROM json_each(result, '$.conditions') AS said"
        " WHERE json_extract(said.value, '$.status') = 1"
        " AND json_extract(said.value, '$.type') IN (SELECT value FROM json_each(%s)))",
        (json.dumps(PROBLEMS),),
        output_field=BooleanField(),
    )
    asked = Q(requested_interface=CONTROLLER_INTERFACE, state=OperationState.SUCCEEDED, result__changed=False)
    return asked & ~Q(problem)


# What the list keeps while its routine toggle is off.
NOT_ROUTINE = Q(routine=False)


def _rows(rows: QuerySet, source: Source) -> QuerySet:
    """One source's side of the union, unordered as a compound statement's parts must be."""

    return rows.annotate(source=Value(source, output_field=CharField())).values_list(*_COLUMNS).order_by()


def work(search: str = "") -> Combined:
    """Every job and run as ``_COLUMNS`` rows, those whose words hold
    ``search``, each part narrowed by ``seen`` (a ``JobState`` value as seen)
    and ``kind`` (a job's kind or a run's command name) and cut in the
    database; ``hydrated`` turns a page of it into ``WorkRun`` rows."""

    now = timezone.now()
    jobs = Job.objects.annotate(seen=job_seen_state(now), title=_job_title(), routine=_holds(_routine()))
    runs = seen_as_runs(OperationRequest.objects.all(), now).annotate(kind=_run_kind(), routine=_holds(_routine_run()))
    if search:
        jobs = jobs.filter(Q(label__icontains=search) | Q(note__icontains=search))
        runs = runs.annotate(procedure=KT("input__operation"), said=KT("result__message")).filter(
            Q(procedure__icontains=search) | Q(title__icontains=search) | Q(said__icontains=search)
        )
    # Each source in two parts, what still fails (``lead`` 0) and the rest, so
    # each part is read newest first from its index and the union reads a page
    # of each, never every row (sqlite.org/queryplanner.html#_sorting_by_index).
    return Combined(
        tuple(
            _rows(part.annotate(lead=Value(lead)), source)
            for rows, failing, source in (
                (jobs, _failing(_jobs_latest(), now), JOB),
                (runs, _failing(_runs_latest(), now), RUN),
            )
            for part, lead in ((rows.filter(failing), 0), (rows.exclude(failing), 1))
        )
    )


def on_hosts(hosts: Iterable[str]) -> Q:
    """The work that acted on any of the machines ``hosts`` names, by their
    canonical names: by subquery, so a run on two of them is one row. A job
    acts on none, and its id is never a run's."""

    return Q(pk__in=OperationHost.objects.filter(host__in=hosts).values("operation"))


@projected
def work_kinds() -> list[WorkKind]:
    """Each kind of work that has run, once by what it is called, A to Z, by
    its latest run: what the list is filtered by, and what failed on its last
    run, read once for a page that asks both.

    Kinds that share a title are one kind of work to a reader (the job that
    files a try of the logins and the tries it files), so they stand as one,
    named by all their kinds as the filter takes several, in the worse of
    their states."""

    kinds: dict[str, list[WorkKind]] = {}
    for found in sorted(_kinds(), key=lambda found: found.kind):
        kinds.setdefault(found.title, []).append(found)
    return sorted(
        (
            WorkKind(
                ",".join(found.kind for found in alike),
                title,
                next((found.state for found in alike if found.failing), alike[0].state),
                any(found.failing for found in alike),
            )
            for title, alike in kinds.items()
        ),
        key=lambda found: found.title.casefold(),
    )


def _kinds() -> list[WorkKind]:
    """Each kind of work that has run, by its latest run."""

    now = timezone.now()
    columns = ("named", "title", "seen", "procedure", "failing")
    jobs = (
        Job.objects.annotate(seen=job_seen_state(now), title=_job_title(), named=F("kind"), procedure=Value(""))
        .filter(_jobs_latest())
        .annotate(failing=_holds(_failing(_jobs_latest(), now)))
        .values_list(*columns)
        .order_by()
    )
    runs = (
        OperationRequest.objects.annotate(
            seen=run_seen_state(now), title=verbs(), named=_run_kind(), procedure=_run_procedure()
        )
        .filter(_runs_latest())
        .annotate(failing=_holds(_failing(_runs_latest(), now)))
        .values_list(*columns)
        .order_by()
    )
    titles = automation_adoption.playbook_titles()
    latest: dict[str, WorkKind] = {}
    for named, title, seen, procedure, failing in jobs.union(runs, all=True).order_by():
        # A kind asked of several records (a restart) stands as its worst latest
        # run, and of two latest made in the same instant one names it.
        if named not in latest or failing:
            latest[named] = WorkKind(named, run_title(procedure, titles) if procedure else title, seen, bool(failing))
    return list(latest.values())


def seen_as_runs(operations: QuerySet, now: datetime | None = None) -> QuerySet:
    """``operations`` with the state each is seen in (``run_seen_state``) and
    what each is called, for a list that filters or orders by them."""

    return operations.annotate(seen=run_seen_state(now or timezone.now()), title=operation_titles())


def _untaken(operation: OperationRequest, seen: JobState) -> str:
    """What a run or scan that waits is waiting for, in a sentence, while the
    playbook worker that takes it does not report; "" while it does, or
    for anything else. Read once per profile for a page."""

    if seen != JobState.QUEUED or operation.action not in AUTOMATION_WORK:
        return ""
    profile = run_profile(operation)
    return read_once(f"work_runs.untaken.{profile}", lambda: automation_standing(profile).cannot(""))


def _held(operation: OperationRequest, seen: JobState) -> str:
    """Why queued work a controller does is offered to no claim
    (``controller.held``), "" for any other. Read once for a page."""

    if seen != JobState.QUEUED or operation.action in AUTOMATION_WORK:
        return ""
    return read_once("work_runs.held", lambda: held(OperationRequest.objects.exclude(action__in=AUTOMATION_WORK))).get(
        str(operation.pk), ""
    )


def run_rows(operations: Iterable[OperationRequest]) -> list[WorkRun]:
    """Operations as the row every list of work draws, built from what the
    caller read, who asked for each read in one query."""

    found = list(operations)
    return _built(found, asked_by(OperationRequest, found))


def standings(operations: Iterable[OperationRequest], now: datetime | None = None) -> list[Standing]:
    """How each operation stands, as ``standing_of`` says it, reading no
    audit row: a derivation that shows only how a run stands is then not
    derived again by every audited write."""

    return [standing_of(run) for run in _built(list(operations), {}, now)]


def standing(operation: OperationRequest) -> Standing:
    """How one operation stands (``standings``): the one reading of whether
    a run passed, failed or is under way, for every reader of one."""

    return standings((operation,))[0]


def _built(found: list[OperationRequest], who: Mapping[str, Attribution], now: datetime | None = None) -> list[WorkRun]:
    now = now or as_of(OPERATION_LAPSE, found)
    return [_run_row(operation, now, who.get(str(operation.pk), NOBODY)) for operation in found]


def controllers_waiting() -> list[WorkRun]:
    """The first fifty operations the controller has to take or is taking,
    oldest first: every action but a run or a scan, which HQ's playbook
    worker takes. One no claim is offered yet says why (``controller.held``)."""

    waiting = OperationRequest.objects.filter(state__in=UNENDED).exclude(action__in=AUTOMATION_WORK)
    return run_rows(waiting.select_related("resource").order_by("created_at")[:50])


def run_of(operation_id: str) -> tuple[WorkRun, OperationRequest] | None:
    """The operation ``operation_id`` names as its page shows it, with its
    record; None for an id no operation has."""

    found = OperationRequest.objects.filter(pk=operation_id).select_related("resource").first()
    return None if found is None else (run_rows((found,))[0], found)


def run_url(operation_id: str) -> str:
    """The page of the run or scan ``operation_id``."""

    return entity_link(Kind.RUN, operation_id).url


def run_hosts() -> list[str]:
    """Each machine a run has acted on, by its canonical name, A to Z: a scan acts on none."""

    return list(OperationHost.objects.order_by("host").values_list("host", flat=True).distinct())


def asked_with(correlations: Iterable[str]) -> Q:
    """The runs asked for with any of ``correlations``, by subquery as
    ``on_hosts`` reads: a job carries none."""

    return Q(pk__in=OperationRequest.objects.filter(input__correlation__in=list(correlations)).values("pk"))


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
    return [
        job_run(jobs[pk], title, who[source].get(str(pk), NOBODY))
        if source == JOB
        else _run_row(runs[pk], now, who[source].get(str(pk), NOBODY))
        for source, pk, _seen, _created, title, _lead in page
    ]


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
    card that names it: waiting its turn, its word alone, or why it is held;
    under way, the task its worker runs now and how far it has got; failed, the
    task it stopped on and what its readings and warnings say went wrong, with the
    playbook's own words apart (``Standing.stated``). A run that will not
    start while no worker takes it has ended, so no page follows it."""

    state = FAILED if run.word == NOT_STARTED else JobState(run.state).stands
    now = get_text_list(
        [str(dotted(str(event.get("task") or ""), event["message"])) for event in run.evidence.under_way], "and"
    )
    note, stated = run.note or now, UNSTATED
    if state == FAILED:
        evidence = run.evidence
        task, message = stopped_at(evidence.events) or ("", UNSTATED)
        # A failed task's message (a receipt, however its playbook printed it) only repeats the readings it stated.
        told = () if evidence.stated else (message,)
        lines = [*told, *(line for line, _tone in (*evidence.amiss, *evidence.warned))]
        note = task or note
        if ours := [line for line in lines if not isinstance(line, Quoted)]:
            note = str(dotted(note, *ours))
        stated = Quoted(str(dotted(*(line for line in lines if isinstance(line, Quoted)))))
    word = Phrase(run.word.label, run.tone)
    return Standing(
        state,
        note,
        since=run.created_at,
        percent=run.percent,
        word=word,
        url=run.url,
        stated=stated,
        ended=run.finished,
    )


@dataclass(frozen=True, slots=True)
class Followed:
    """How the newest operation asked of one record for one verb stands, and
    whether the part of a page that shows it still follows it once it ended
    well: until the reading of its record's kind taken after it is in, which
    shows what it changed, and then it is idle."""

    standing: Standing
    settling: bool = False


@projected
def _asked_operations() -> dict[tuple[str, str], tuple[WorkRun, OperationRequest]]:
    """The newest operation of each record and followed verb asked for while
    a read it asks for stands, read once for every control a page draws.

    A control reads only how each stands (``standing_of``), so the run is
    built without what a list of work names: its title and who asked.
    """

    now = timezone.now()
    found = OperationRequest.objects.filter(created_at__gte=now - read_request_lifetime(), action__in=FOLLOWED)
    newest = {
        (each.resource.key, each.action): each for each in found.select_related("resource").order_by("created_at")
    }
    return {key: (_run_row(operation, now, NOBODY), operation) for key, operation in newest.items()}


def asked_operation(key: str, action: str) -> Followed:
    """How the operation last asked of the record ``key`` for ``action`` stands."""

    found = _asked_operations().get((key, action))
    if found is None:
        return Followed(Standing())
    run, operation = found
    standing = standing_of(run)
    kind = operation.resource.kind
    if standing.state != DONE or not swept(kind):
        return Followed(standing)
    read = read_standing((kind,), operation.completed_at or operation.updated_at)
    return Followed(standing, settling=True) if read.live else Followed(Standing())


def _run_row(operation: OperationRequest, now: datetime, by: Attribution) -> WorkRun:
    """One operation as the row every list of work draws; one that waits
    while no worker will take it (``_untaken``) says it has not started, and
    why, and one no claim is offered yet (``_held``) says why."""

    seen = seen_state(operation, now)
    untaken = _untaken(operation, seen)
    asked = operation.input or {}
    result = operation.result or {}
    status = result.get("status") or {}
    # None once the record it was done to is gone, as a merge's pull request is.
    record = operation.resource
    claimed = operation.state == OperationState.CLAIMED
    lapsed = seen == JobState.LOST and claimed
    problem = next(iter(holding(result.get("conditions"), *PROBLEMS)), None) if seen == JobState.SUCCEEDED else None
    word = NOT_STARTED if untaken else PROBLEM_FOUND if problem else seen
    started, finished = operation.claimed_at, operation.completed_at
    procedure = str(asked.get("operation") or "") if operation.action == OperationRequest.Action.RUN else ""
    evidence = RunEvidence(
        hosts=tuple(asked.get("hosts") or ()),
        profile=run_profile(operation) if operation.action in AUTOMATION_WORK else "",
        correlation=str(asked.get("correlation") or ""),
        worker=operation.claimed_by if claimed else "",
        lease_until=operation.lease_expires_at if claimed else None,
        attempts=operation.attempt_count,
        events=run_events(result),
        stated=stated(result),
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
        title=operation_name(operation),
        kind=_kind_of(operation.action, procedure),
        procedure=procedure,
        state=seen.value,
        word=word,
        note=untaken or (STOPPED_REPORTING if lapsed else _said(operation, seen, problem, evidence)),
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


def _said(operation: OperationRequest, seen: JobState, problem: dict[str, Any] | None, evidence: RunEvidence) -> str:
    """How an operation went, in a sentence: one not yet ended says only its
    state, in the State column, unless no claim is offered it (``_held``); a
    run's from how it ended (``run_said``); any other's the condition that
    says what went wrong, else what its controller said."""

    if operation.state in UNENDED:
        return _held(operation, seen)
    result = operation.result or {}
    if operation.action == OperationRequest.Action.RUN:
        return run_said(result, evidence)
    said = result.get("message") or ""
    if operation.state == OperationState.FAILED:
        active = holding(result.get("conditions"))
        return Quoted((active[0].get("message") if active else "") or said)
    return Quoted((problem or {}).get("message") or said)


def shown_result(result: dict[str, Any]) -> dict[str, Any]:
    """An operation's result less the certificate, which is on its record's
    page: a row of history is not a second copy."""

    status = result.get("status") or {}
    return {**result, "status": {k: v for k, v in status.items() if k != "certificate_pem"}} if status else result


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


# The command that cancels a run nothing has claimed (``run_cancel``).
CANCEL = "automation.run.cancel"


def _authority(kind: str, playbook: str, effect: str) -> tuple[Capability | str, ...]:
    """What asking for a run takes, and so what cancelling it does: a
    playbook's run its effect's, any other the command that asks for its
    action (``kind``), and work no command asks for, as a scan, what a run
    that changes something takes."""

    spec = None if playbook else capability_spec(ACTION_CAPABILITY.get(kind, ""))
    if spec is None:
        return (run_authority(effect),)
    required = spec.required_capability
    return required if isinstance(required, tuple) else (required,)


def _named(operation: OperationRequest) -> tuple[str, str, str]:
    """An operation as a row of Runs names it for cancelling: its action, its playbook and its effect."""

    playbook = (
        str((operation.input or {}).get("operation") or "") if operation.action == OperationRequest.Action.RUN else ""
    )
    effect = str((operation.resource.spec or {}).get("effect", "")) if operation.resource else ""
    return operation.action, playbook, effect


def cancel_authority(operation: OperationRequest) -> tuple[Capability | str, ...]:
    """What cancelling ``operation`` takes: what asking for it does."""

    return _authority(*_named(operation))


def cancel_action(
    operation_id: str, kind: str, playbook: str, state: str, effect: str, principal: Principal
) -> PageAction | None:
    """The button that cancels the run ``operation_id`` names, of action
    ``kind`` (its playbook ``playbook`` and effect ``effect`` for a playbook's
    run), posting its id: one nothing has claimed, for a person who may ask
    for it themselves; None otherwise."""

    if not (
        state == OperationRequest.State.QUEUED
        and held_answer.reads_every_hold(principal)
        and principal.permits(Capability.READ, *_authority(kind, playbook, effect))
    ):
        return None
    return pages.PageAction.post(CANCEL, sends={"operation_id": operation_id})


def operation_cancel(operation: OperationRequest, principal: Principal | None) -> PageAction | None:
    """``cancel_action`` of an operation already read, for a ``principal`` who may."""

    return (
        None if principal is None else cancel_action(str(operation.pk), *_named(operation), operation.state, principal)
    )


def holder_cancel(holding: dict[str, Any], principal: Principal | None) -> PageAction | None:
    """The button that cancels the run in the way, read as it stands now, for a ``principal`` who may."""

    if principal is None:
        return None
    holder = OperationRequest.objects.select_related("resource").filter(pk=holding.get("id")).first()
    return None if holder is None else operation_cancel(holder, principal)


def listed_with_actions(runs: Iterable[WorkRun], principal: Principal) -> list[WorkRun]:
    """``runs`` each with what ``principal`` may do to it where it is listed."""

    return [
        replace(run, actions=(action,))
        if run.source == RUN
        and (action := cancel_action(run.id, run.kind, run.procedure, run.state, run.effect, principal))
        else run
        for run in runs
    ]
