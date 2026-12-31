"""All the work HQ started, as one list: its jobs and its queued automation work, in the same words and row shape.

Each stays its own record, since the runner's lock and the worker's lease need
it as it is. The list is a database union, so a page costs the same however
much work has run.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, Self, cast

from django.db.models import Case, CharField, F, Q, QuerySet, Value, When
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce, Collate, Concat, NullIf
from django.utils import timezone

from hq.domains.control_plane.models import (
    OPERATION_LAPSE,
    UNENDED,
    ApprovalRequest,
    ManagedResource,
    OperationHost,
    OperationLease,
    OperationRequest,
    OperationState,
)
from hq.domains.control_plane.provider_adapters.caddy import publish_title
from hq.domains.jobs.models import LAPSE as JOB_LAPSE, Job, JobState
from hq.platform.core.attribution import queued_with
from hq.platform.core.database import newest
lazy from hq.domains.control_plane.provider_adapters.github import DEPLOYMENT_KIND, PROPOSAL_KIND, WORKFLOW_KIND
lazy from hq.domains.control_plane.provider_adapters.github_account import ACCOUNT_KIND
lazy from hq.domains.jobs.runner import AUDIT_TYPE as JOB_AUDIT_TYPE

from .asks import DONE, FAILED, LIVE, RUNNING, UNSTATED, Standing, read_standing
from .automation_runs import RUN_END, RUN_START, capability_name, run_title
from .conditions import READY, held_since, holding, problem_in
from .doors import NOBODY, Attribution
from .moments import Fresh
from .projection import Combined, projected, read_once
from .quoted import Quoted
from .run_evidence import CHECK, STOPPED_REPORTING, RunEvidence, doing, run_events, run_said, stated, stopped_at
from .run_outcome import OUTCOME, REPORT_AWAITED, Ending
from .security import Capability, Principal
from .tone import Phrase, Tone, Toned
from .ui import counted
lazy from . import automation_adoption, held_answer, pages
lazy from .action_links import Press
lazy from .answer_clock import holding_nothing
lazy from .automation_runs import run_authority, run_profile
lazy from .cadence import AUTOMATION_WORK, automation_standing, controller_standing, swept
lazy from .capabilities import capability_spec
lazy from .controller import held
lazy from .derivations import as_of
lazy from .effects import Effect
lazy from .entity_links import entity_link, kind_label, page_url, record_name
lazy from .history import Acts, asked_by, asking, who_did_each
lazy from .instance_rows import does, filed_after, past, refusal, taken_on, waits
lazy from .instances import workflow_of
lazy from .labels import Commit, capfirst, dotted, lower_first, one, say
lazy from .moments import Span
lazy from .outbound_work import job_names
lazy from .read_requests import read_request_lifetime
lazy from .references import Kind
lazy from .resource_capabilities import controller_capability_registry
lazy from .resource_operations import ACTION_CAPABILITY, FOLLOWED
lazy from .run_reads import work_item
lazy from .web_addresses import commit_page

if TYPE_CHECKING:
    from .entity_links import EntityLink
    from .pages import PageAction

type Source = Literal["job", "run"]
JOB: Source = "job"
RUN: Source = "run"


class Problem(Toned):
    """An operation's state no ``JobState`` says."""

    # It ended and found something wrong (a ``Degraded`` or ``Drifted``
    # condition), so it never reads as done.
    PROBLEM_FOUND = "Problem found", Tone.ATTENTION
    # It waits while no worker will take it: neither under way nor waiting its turn.
    NOT_STARTED = "Not started", Tone.ATTENTION
    # It did all it could until a person approves what its server is to load.
    WAITS_FOR_APPROVAL = "Needs approval", Tone.ATTENTION
    # It did all it could, and what is left is a person's outside HQ, as its step says.
    ACTION_NEEDED = "Done, action needed", Tone.ATTENTION


def run_word(label: str) -> JobState | Problem:
    """The state a run's label (``state_label``) says."""

    return next(each for each in (*JobState, *Problem) if each.label == label)


PROBLEM_FOUND = Problem.PROBLEM_FOUND
ACTION_NEEDED = Problem.ACTION_NEEDED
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

    source: Source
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
    # How long it worked, in seconds (``_worked``).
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
    # The key of the record an operation is queued against; empty for a job.
    resource: str = ""
    # A run in check mode, which changes nothing (``RunCommand.check``).
    preview: bool = False
    # The commit a publish made live, on its host's page.
    commit: Commit | None = None
    # The page a list of work opens it on (``_page``); "" for a job, which has none.
    url: str = ""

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

        return entity_link(Kind.RESOURCE, self.resource) if self.resource else None


@dataclass(frozen=True, slots=True)
class WorkKind:
    """A kind of work: the name the list filters it by, and what it is called."""

    kind: str
    title: str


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


def _job_title() -> Collate:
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
    """What ``operation`` is called as it is asked, which it keeps
    (``OperationRequest.title``): a playbook's run by its title, any other by
    what it does and the record it does it to."""

    asked = operation.input or {}
    if operation.action == OperationRequest.Action.RUN:
        return run_title(
            str(asked.get("operation") or ""), automation_adoption.playbook_titles(), check=asked.get(CHECK) is True
        )
    if operation.action == OperationRequest.Action.PUBLISH:
        was, now = asked.get("was"), asked.get("now")
        name = (now or was or {}).get("name", "")
        renames = was["name"] if was and was["name"] != name else ""
        return publish_title(str(asked.get("server", "")), name, was=was, now=now, renames=renames)
    if operation.action == _TRIES and operation.resource is not None:
        return f"{operation.get_action_display()}{_BETWEEN}{run_profile(operation)}"
    if operation.action in _ITS_OWN or operation.resource is None:
        return operation.get_action_display()
    record = operation.resource
    if operation.action == OperationRequest.Action.MERGE:
        return f"{operation.get_action_display()} {record_name(record.kind, record.spec or {}, record.key)}"
    if operation.action == OperationRequest.Action.SAVE:
        return f"{operation.get_action_display()} {lower_first(record_words(record))}"
    if record.kind == ACCOUNT_KIND and (wants := (record.spec or {}).get("wants")):
        return f"{capfirst(wants)} {record_words(record)}"
    if record.kind in (PROPOSAL_KIND, WORKFLOW_KIND):
        return record_name(record.kind, record.spec or {}, record.key)
    # Its record is the report itself, which its label names.
    if record.kind == DEPLOYMENT_KIND:
        return record_words(record)
    if operation.action == OperationRequest.Action.RECONCILE and not record.observed_generation and _makes(record.kind):
        added = one(lower_first(kind_label(record.kind)))
        return f"Add {added}{_BETWEEN}{record_name(record.kind, record.spec or {}, record.key)}"
    does = operation.get_action_display()
    # A verb takes the record as its object; a label that names a thing already stands apart from it.
    return f"{does}{_BETWEEN}{record_words(record)}" if " " in does else f"{does} {lower_first(record_words(record))}"


def _makes(kind: str) -> bool:
    """Whether HQ makes what a record of ``kind`` declares, as it removes or
    renews it, so its first apply adds it."""

    capability = controller_capability_registry().capabilities.get(kind)
    made = {OperationRequest.Action.DELETE, OperationRequest.Action.RENEW}
    return capability is not None and not made.isdisjoint(capability.actions)


def verbs() -> Case:
    """Each operation's action in its label's words, as SQL."""

    return Case(
        *(When(action=action, then=Value(action.label)) for action in OperationRequest.Action), output_field=CharField()
    )


def _run_procedure() -> Case:
    """A run's procedure, "" for any other operation, as SQL."""

    run = When(action=OperationRequest.Action.RUN, then=KT("input__operation"))
    return Case(run, default=Value(""), output_field=CharField())


def _run_kind() -> Case:
    """``_kind_of`` as SQL, with ``capability_name``'s words either side of the procedure."""

    run = Concat(Value(RUN_START), KT("input__operation"), Value(RUN_END), output_field=CharField())
    return Case(When(action=OperationRequest.Action.RUN, then=run), default=F("action"), output_field=CharField())


# Each kind of job's latest run, and each operation's on its record: a run its procedure's, a scan its source's.
_JOBS_LATEST = Q(pk__in=newest(Job, "kind"))
_RUNS_LATEST = Q(pk__in=newest(OperationRequest, "resource", "action"))


def _superseded(now: datetime) -> list[str]:
    """Each operation, latest of its action on its record and ended badly,
    whose record has read Ready since it ended, or whose work a later one did
    (``past``): what it was asked to make true holds, so it fails no more
    though its run keeps its state. Read once for a page."""

    def ready(operation: OperationRequest) -> bool:
        since = held_since(operation.resource.conditions, READY) if operation.resource is not None else None
        return since is not None and since > (operation.completed_at or operation.updated_at)

    def build() -> list[str]:
        ended = OperationRequest.objects.annotate(seen=run_seen_state(now)).filter(_RUNS_LATEST, seen__in=ENDED_BADLY)
        found = {operation: ready(operation) for operation in ended.select_related("resource")}
        done = past(operation for operation, holds in found.items() if not holds)
        return [str(operation.pk) for operation, holds in found.items() if holds or operation.pk in done]

    return read_once("work_runs.superseded", build)


def _failing(latest: Q, now: datetime) -> Q:
    """Where a row is its kind's latest run and ended badly, and nothing has
    superseded it since (``_superseded``): what Runs names as still failing,
    and leads with."""

    return latest & Q(seen__in=ENDED_BADLY) & ~Q(pk__in=_superseded(now))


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
    jobs = Job.objects.annotate(seen=job_seen_state(now), title=_job_title())
    runs = OperationRequest.objects.annotate(seen=run_seen_state(now), kind=_run_kind())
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
                (jobs, _failing(_JOBS_LATEST, now), JOB),
                (runs, _failing(_RUNS_LATEST, now), RUN),
            )
            for part, lead in ((rows.filter(failing), 0), (rows.exclude(failing), 1))
        )
    )


def on_hosts(hosts: Iterable[str]) -> Q:
    """The work that acted on any of the machines ``hosts`` names, by their
    canonical names: by subquery, so a run on two of them is one row. A job
    acts on none, and its id is never a run's."""

    return Q(pk__in=OperationHost.objects.filter(host__in=hosts, delegated=False).values("operation"))


@projected
def work_kinds() -> list[WorkKind]:
    """Each kind of work that has run, once by what it is called, A to Z: what the list is filtered by.

    Kinds that share a title are one kind of work to a reader (the job that
    files a try of the logins and the tries it files), so they stand as one,
    named by all their kinds as the filter takes several."""

    kinds: dict[str, list[str]] = {}
    for kind, title in sorted(_kinds().items()):
        kinds.setdefault(title, []).append(kind)
    found = (WorkKind(",".join(alike), title) for title, alike in kinds.items())
    return sorted(found, key=lambda each: each.title.casefold())


def _kinds() -> dict[str, str]:
    """What each kind of work that has run is called."""

    columns = ("named", "words", "procedure")
    jobs = Job.objects.annotate(words=_job_title(), named=F("kind"), procedure=Value("")).filter(_JOBS_LATEST)
    runs = OperationRequest.objects.annotate(words=verbs(), named=_run_kind(), procedure=_run_procedure()).filter(
        _RUNS_LATEST
    )
    titles = automation_adoption.playbook_titles()
    rows = jobs.values_list(*columns).order_by().union(runs.values_list(*columns).order_by(), all=True).order_by()
    return {named: run_title(procedure, titles) if procedure else title for named, title, procedure in rows}


@dataclass(frozen=True, slots=True)
class StillFailing:
    """Work whose latest run ended badly and nothing has got past (``_failing``), as that run is called."""

    state: JobState
    title: str
    # Its page; "" for a job, which has none and is found by its ``kind``.
    url: str
    kind: str


def still_failing() -> list[StillFailing]:
    """What Runs leads with, newest first; jobs called alike stand as one, by the newest."""

    now = timezone.now()
    jobs = Job.objects.annotate(seen=job_seen_state(now), words=_job_title(), named=F("kind"))
    runs = OperationRequest.objects.annotate(seen=run_seen_state(now), words=F("title"), named=Value(""))
    columns = ("created_at", "seen", "words", "pk", "named")
    rows = jobs.filter(_failing(_JOBS_LATEST, now)).values_list(*columns).order_by()
    rows = rows.union(runs.filter(_failing(_RUNS_LATEST, now)).values_list(*columns).order_by(), all=True)
    found: dict[str, StillFailing] = {}
    for _at, seen, title, pk, kind in rows.order_by("-created_at"):
        one = StillFailing(JobState(seen), title, "" if kind else run_url(str(pk)), kind)
        found.setdefault(title if kind else one.url, one)
    return list(found.values())


def _untaken(operation: OperationRequest, seen: JobState) -> str:
    """What a queued operation waits for, in a sentence, while the worker that
    takes it (its profile's playbook worker, else the controller) does not
    report; "" for any other. Read once per worker for a page."""

    if seen != JobState.QUEUED:
        return ""
    profile = run_profile(operation) if operation.action in AUTOMATION_WORK else ""
    return read_once(
        f"work_runs.untaken.{profile}",
        lambda: (automation_standing(profile) if profile else controller_standing()).cannot(""),
    )


@projected
def _held() -> dict[str, str]:
    return held(OperationRequest.objects.all())


def run_rows(operations: Iterable[OperationRequest], who: Mapping[str, Attribution] | None = None) -> list[WorkRun]:
    """Operations as the row every list of work draws, built from what the
    caller read, who asked for each as ``who`` says, else read in one query."""

    found = list(operations)
    built = _built(found, asked_by(OperationRequest, found) if who is None else who)
    return [replace(run, url=_page(each)) for run, each in zip(built, found, strict=True)]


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


@dataclass(frozen=True, slots=True)
class CallWork:
    """The steps of one call's work, the first asked first, and the one that
    decides how all of it stands.

    It is read from the operations, never from the workflow they are steps of:
    each operation ends, since a claim nobody reports lapses, while a workflow
    goes on to a reading or to someone else's press, and may be another
    caller's as much as this one's."""

    steps: tuple[OperationRequest, ...]
    at: OperationRequest
    standing: Standing

    @property
    def first(self) -> OperationRequest:
        """The operation the call's own answer names."""

        return self.steps[0]

    @property
    def cancelled(self) -> bool:
        return self.standing.word == JobState.CANCELLED

    @property
    def said(self) -> str:
        """How it stands, naming the step that decides it where there are
        several, but never a step that was done and only what follows it refused."""

        said, refused = self.standing.said, self.standing.state == FAILED and self.at.state == OperationState.SUCCEEDED
        return said if refused or len(self.steps) == 1 else say(t"{Quoted(self.at.title)}: {Phrase(said)}")


def call_work(asked: ApprovalRequest | OperationRequest) -> CallWork | None:
    """The work the approved call ``asked``, or the call that queued ``asked``,
    started, None for one that queued none: under way while any of it is or
    waits to go on, then as the first step that failed, or that HQ refused
    what follows, then as the first that found a problem, else as its last.
    What it says once none is under way is final: nothing queues more for it."""

    steps = _steps(asked)
    # A step that waits is carried on by whatever is filed next in its workflow, whoever asked that.
    while steps and (following := taken_on(steps[-1])) is not None:
        steps = (*steps, *_steps(following))
    if not steps:
        return None
    stood = [(step, _in_a_call(step, standing)) for step, standing in zip(steps, standings(steps), strict=True)]
    # HQ asks again for what did not take, and only the last time says how it went.
    last = {does(step): (step, _followed(step, standing)) for step, standing in stood}.values()
    decides = (
        *(each for each in stood if each[1].live),
        *(each for each in last if each[1].state == FAILED),
        *(each for each in last if each[1].word != JobState.SUCCEEDED),
        stood[-1],
    )
    return CallWork(steps, *decides[0])


def _steps(asked: ApprovalRequest | OperationRequest) -> tuple[OperationRequest, ...]:
    """Each operation of the call, all of one workflow: neither one a step asked of its own (a
    deployment said to GitHub), which that step says and which is filed in nothing, nor one that
    goes on in another's (``queue_follow_up``), which may come long after or never."""

    if isinstance(asked, ApprovalRequest):
        its = Q(approval=asked)
        # Work that waited already answers a call instead of its own.
        if named := (asked.result or {}).get("operation"):
            its |= Q(pk=named["id"])
    elif asked.instance_id is None:
        return (asked,)
    else:
        its = Q(pk=asked.pk) | Q(pk__in=filed_after(asked).filter(queued_with(asked.traceparent)).values("pk"))
    found = OperationRequest.objects.filter(its).select_related("resource", "instance").order_by("created_at", "pk")
    return tuple(
        each for at, each in enumerate(found) if not at or found[0].instance_id == each.instance_id is not None
    )


def _in_a_call(step: OperationRequest, standing: Standing) -> Standing:
    """How ``step`` stands as part of a call: under way until HQ records its
    end, though its worker stopped, while the report of a run HQ gave up on
    may still come, and while it waits to go on, which it then says."""

    unheard = step.claim_attempt and step.updated_at > timezone.now() - REPORT_AWAITED
    if step.state in UNENDED or unheard:
        return standing if standing.live else replace(standing, state=RUNNING)
    return replace(standing, state=RUNNING, word=waiting, note="") if (waiting := waits(step)) else standing


def _followed(step: OperationRequest, standing: Standing) -> Standing:
    """``standing``, or how what follows ``step`` stands where HQ refused to queue that, or its asker called it off."""

    if (refused := refusal(step)) is None or (standing.state != DONE and refused.word != JobState.CANCELLED):
        return standing
    return replace(refused, url=run_url(str(step.pk)), run=str(step.pk))


def controllers_waiting() -> list[WorkRun]:
    """The first fifty operations the controller has to take or is taking,
    oldest first: every action but a run or a scan, which HQ's playbook
    worker takes. One no claim is offered yet says why (``controller.held``)."""

    waiting = OperationRequest.objects.filter(state__in=UNENDED).exclude(action__in=AUTOMATION_WORK)
    return run_rows(waiting.select_related("resource", "instance").order_by("created_at")[:50])


def run_of(operation_id: str) -> tuple[WorkRun, OperationRequest] | None:
    """The operation ``operation_id`` names as its page shows it, with its
    record; None for an id no operation has."""

    found = OperationRequest.objects.filter(pk=operation_id).select_related("resource", "instance").first()
    return None if found is None else (run_rows((found,))[0], found)


def of_run(work: OperationRequest | None) -> Standing:
    """What a step says of itself and rests on ``work`` starts from: idle, its run named and linked."""

    return Standing(url=run_url(str(work.pk)), run=str(work.pk)) if work is not None else Standing()


def _page(operation: OperationRequest) -> str:
    """The page a list opens ``operation`` on: its workflow's, else its own,
    as where that workflow's page is the record it was done to, whose history lists it."""

    link, record = workflow_of(operation), operation.resource
    own = link is None or (record is not None and link.url == page_url(Kind.RESOURCE, record.key))
    return run_url(str(operation.pk)) if link is None or own else link.url


def run_url(operation_id: str) -> str:
    """The page of the run or scan ``operation_id``."""

    return entity_link(Kind.RUN, operation_id).url


def run_hosts() -> list[str]:
    """Each machine a run has acted on, by its canonical name, A to Z: a scan acts on none."""

    return list(
        OperationHost.objects.filter(delegated=False).order_by("host").values_list("host", flat=True).distinct()
    )


def asked_with(correlations: Iterable[str]) -> Q:
    """The runs asked for with any of ``correlations``, by subquery as
    ``on_hosts`` reads: a job carries none."""

    return Q(pk__in=OperationRequest.objects.filter(input__correlation__in=list(correlations)).values("pk"))


def hydrated(rows: Iterable[Sequence[Any]]) -> list[WorkRun]:
    """A page of ``work`` as ``WorkRun`` rows, in its order, read with one query per source."""

    page = list(rows)
    ids: dict[str, list[Any]] = {JOB: [], RUN: []}
    for source, pk, *_rest in page:
        ids[source].append(pk)
    jobs = Job.objects.in_bulk(ids[JOB]) if ids[JOB] else {}
    runs = OperationRequest.objects.select_related("resource", "instance").in_bulk(ids[RUN]) if ids[RUN] else {}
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
        else replace(_run_row(runs[pk], now, who[source].get(str(pk), NOBODY)), url=_page(runs[pk]))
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
        duration=_worked(seen, job.started_at, job.finished_at, job.heartbeat_at, timezone.now()),
        percent=100 if seen == JobState.SUCCEEDED else job.percent,
    )


class Doing(Fresh):
    """The tasks the worker of the run ``run_id`` runs now, ``said`` or read
    from its lease: said again each time an answer that keeps them is read
    back, so a renewal derives none of those answers again
    (``derived_inputs.leased``)."""

    run_id: str

    def __new__(cls, run_id: str, said: str | None = None) -> Self:
        if said is None:
            with holding_nothing():
                said = _doing().get(run_id, "")
        words = super().__new__(cls, said)
        words.run_id = run_id
        return words

    def __reduce__(self):
        return (Doing, (self.run_id,))


@projected
def _doing() -> dict[str, str]:
    """What each claimed run's worker runs now, by the run's id."""

    return {str(run): doing(events) for run, events in OperationLease.objects.values_list("operation", "events")}


def standing_of(run: WorkRun) -> Standing:
    """How a job or a run stands, for a control that follows it and every
    card that names it: waiting its turn, its word alone, or why it is held;
    under way, the task its worker runs now and how far it has got; failed, the
    task it stopped on and what its readings and warnings say went wrong, with the
    playbook's own words apart (``Standing.stated``). A run no worker
    is there to take waits, under its own word (``NOT_STARTED``)."""

    state = JobState(run.state).stands
    now = doing(run.evidence.under_way)
    note, stated = run.note or (now and Doing(run.id, now)), UNSTATED
    if state == FAILED:
        evidence = run.evidence
        task, message = stopped_at(evidence.events) or ("", UNSTATED)
        # A failed task's message (a receipt, however its playbook printed it) only repeats what its readings say is amiss.
        told = evidence.amiss or ((message, Tone.SERIOUS),)
        lines = [line for line, _tone in (*told, *evidence.warned)]
        note = task or note
        if ours := [line for line in lines if not isinstance(line, Quoted)]:
            note = str(dotted(note, *ours))
        stated = Quoted(str(dotted(*(line for line in lines if isinstance(line, Quoted)))))
    return Standing(
        state,
        note,
        since=run.created_at,
        percent=run.percent,
        word=run.word,
        url=run_url(run.id) if run.source == RUN else "",
        run=run.id,
        stated=stated,
        ended=run.finished,
        own=True,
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
def _asked_operations() -> dict[tuple[str, str], tuple[WorkRun, OperationRequest, str]]:
    """The newest operation of each record and followed verb asked for while
    a read it asks for stands, with its record's kind, read once for every control a page draws.

    A control reads only how each stands (``standing_of``), so the run is
    built without what a list of work names: its title and who asked.
    """

    now = timezone.now()
    found = OperationRequest.objects.filter(created_at__gte=now - read_request_lifetime(), action__in=FOLLOWED)
    # None once the record it was asked of is gone, which no page draws a control for.
    newest = {
        (record.key, each.action): (each, record.kind)
        for each in found.select_related("resource").order_by("created_at")
        if (record := each.resource) is not None
    }
    return {key: (_run_row(operation, now, NOBODY), operation, kind) for key, (operation, kind) in newest.items()}


def asked_operation(key: str, action: str) -> Followed:
    """How the operation last asked of the record ``key`` for ``action`` stands."""

    found = _asked_operations().get((key, action))
    if found is None:
        return Followed(Standing())
    run, operation, kind = found
    standing = standing_of(run)
    if standing.state != DONE or not swept(kind):
        return Followed(standing)
    read = read_standing((kind,), operation.completed_at or operation.updated_at)
    return Followed(standing, settling=True) if read.live else Followed(Standing())


def _run_row(operation: OperationRequest, now: datetime, by: Attribution) -> WorkRun:
    """One operation as the row every list of work draws; one that waits
    while no worker takes it (``_untaken``), or that no claim is offered yet
    (``_held``), says why. HQ refuses to ask an absent playbook worker for a
    run, so one left waiting has not started; it goes on queueing work for an
    absent controller, which waits its turn."""

    seen = seen_state(operation, now)
    untaken = _untaken(operation, seen)
    asked = operation.input or {}
    result = operation.result or {}
    status = result.get("status") or {}
    # None once the record it was done to is gone, as a merge's pull request is.
    record = operation.resource
    claimed = operation.state == OperationState.CLAIMED
    until = operation.lease.expires_at if operation.lease else None
    problem = problem_in(result) if seen == JobState.SUCCEEDED else None
    word = NOT_STARTED if untaken and operation.action in AUTOMATION_WORK else PROBLEM_FOUND if problem else seen
    word = Problem.WAITS_FOR_APPROVAL if status.get("waits_for") and waits(operation) else word
    procedure = str(asked.get("operation") or "") if operation.action == OperationRequest.Action.RUN else ""
    effect = str((record.spec or {}).get("effect", "")) if record else ""
    evidence = RunEvidence(
        hosts=tuple(asked.get("hosts") or ()),
        profile=run_profile(operation) if operation.action in AUTOMATION_WORK else "",
        correlation=str(asked.get("correlation") or ""),
        worker=operation.claimed_by if claimed else "",
        lease_until=until,
        attempts=operation.attempt_count,
        events=run_events(operation),
        stated=stated(result),
        preview=asked.get(CHECK) is True,
        reads=effect == Effect.READ,
        expected=str(status.get("expected_fingerprint_sha256") or ""),
        consumers=tuple(status.get("consumers") or ()),
    )
    return WorkRun(
        source=RUN,
        id=str(operation.pk),
        # A playbook's title is its author's, kept as written.
        title=Quoted(operation.title) if procedure else operation.title,
        kind=_kind_of(operation.action, procedure),
        procedure=procedure,
        state=seen.value,
        word=word,
        note=_said(operation, seen, untaken, problem, evidence),
        by=by,
        created_at=operation.created_at,
        started=operation.claimed_at,
        finished=operation.completed_at,
        # A run whose worker stopped was last heard from when its lease ran out.
        duration=_worked(seen, operation.claimed_at, operation.completed_at, until, now),
        evidence=evidence,
        effect=effect,
        resource=record.key if record else "",
        preview=asked.get(CHECK) is True,
        commit=_live_at(status) if seen == JobState.SUCCEEDED else None,
    )


def _live_at(status: Mapping[str, Any]) -> Commit | None:
    """The commit a publish merged and its server then loaded; None for one that did not."""

    merged = status.get("merged")
    if not merged or not status.get("applied"):
        return None
    # A pull request's page is two steps under its repository's.
    return Commit(merged["commit"], commit_page(merged["url"].rsplit("/", 2)[0], merged["commit"]))


def _kind_of(action: str, procedure: str) -> str:
    """What the list filters an operation by: the command a run's procedure
    is run through, else its action."""

    return capability_name(procedure) if action == OperationRequest.Action.RUN else action


def sites_answered(answers: Sequence[bool]) -> str:
    """How many of a server's sites answered it, in a line."""

    every = f"{counted(len(answers), 'site')} answered"
    return every if all(answers) else f"{sum(answers)} of {every}"


def _said(
    operation: OperationRequest, seen: JobState, untaken: str, problem: dict[str, Any] | None, evidence: RunEvidence
) -> str:
    """How an operation went, in a sentence: one not yet ended says that its
    worker stopped, or what it waits for (``_untaken``, ``_held``), else only
    its state, in the State column; a run's from how it ended (``run_said``);
    any other's the condition that says what went wrong, else how many of a
    server's sites answered it, else what its controller said."""

    if operation.state in UNENDED:
        waits = _held().get(str(operation.pk), "") if seen == JobState.QUEUED else ""
        return STOPPED_REPORTING if seen == JobState.LOST else str(dotted(untaken, waits))
    result = operation.result or {}
    if operation.action == OperationRequest.Action.RUN:
        return run_said(result, evidence)
    said = result.get("message") or ""
    if operation.state == OperationState.FAILED:
        active = holding(result.get("conditions"))
        return Quoted((active[0].get("message") if active else "") or said)
    sites = ((result.get("status") or {}).get("answered") or {}).get("sites")
    if sites and not problem:
        return sites_answered([each["answers"] for each in sites])
    return Quoted((problem or {}).get("message") or said)


def shown_result(result: dict[str, Any]) -> dict[str, Any]:
    """An operation's result less the certificate, which is on its record's
    page: a row of history is not a second copy."""

    status = result.get("status") or {}
    return {**result, "status": {k: v for k, v in status.items() if k != "certificate_pem"}} if status else result


def _worked(
    seen: JobState, started: datetime | None, finished: datetime | None, heard: datetime | None, now: datetime
) -> float | None:
    """How long a piece of work worked, in seconds: so far while it runs, only
    until it was last ``heard`` from once its worker stopped, and None before
    it starts."""

    if started is None:
        return None
    ended = min(moment for moment in (finished, heard if seen == JobState.LOST else None, now) if moment)
    return max(timedelta(0), ended - started).total_seconds()


def worked_for(seconds: float | None) -> str:
    """How long a piece of work worked, as every page draws it; "" before it starts."""

    return "" if seconds is None else Span(timedelta(seconds=seconds))


def runs_on(host: str, limit: int = RECENT) -> list[WorkRun]:
    """The latest runs that acted on the machine ``host``, newest first."""

    return hydrated(work().kept(on_hosts((host,))).order_by(*NEWEST)[:limit])


def recent_runs(operation_id: str) -> list[WorkRun]:
    """The latest runs of the procedure ``operation_id``, newest first."""

    return hydrated(work().kept(Q(kind=capability_name(operation_id))).order_by(*NEWEST)[:RECENT])


# The command that cancels a run nothing has claimed (``run_cancel``).
CANCEL = "automation.run.cancel"


def _authority(run: Mapping[str, Any]) -> tuple[Capability | str, ...]:
    """What asking for ``run`` takes, and so what cancelling it does: a
    playbook's run its effect's, any other the command that asks for its
    action, and work no command asks for, as a scan, what a run that changes
    something takes."""

    spec = None if run["playbook"] else capability_spec(cast(Mapping[str, str], ACTION_CAPABILITY).get(run["kind"], ""))
    if spec is None:
        return (run_authority(run["effect"]),)
    required = spec.required_capability
    return required if isinstance(required, tuple) else (required,)


def cancel_authority(operation: OperationRequest) -> tuple[Capability | str, ...]:
    """What cancelling ``operation`` takes: what asking for it does."""

    return _authority(work_item(_built([operation], {})[0]))


def cancel_action(run: Mapping[str, Any], principal: Principal) -> PageAction | None:
    """The button that cancels ``run``, a ``run_reads.WorkItem``, posting its
    id: one nothing has claimed, for a person who may ask for it themselves;
    None otherwise."""

    if not (
        run["source"] == RUN
        and run["state"] == JobState.QUEUED
        and held_answer.is_no_credential(principal)
        and principal.permits(Capability.READ, *_authority(run))
    ):
        return None
    return pages.PageAction.of(Press(CANCEL, sends={"operation_id": run["id"]}))
