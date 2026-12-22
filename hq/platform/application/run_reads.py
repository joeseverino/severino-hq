"""The runs of HQ's playbooks and the scans of their source as a readable
resource, declared beside Runs.

Each run says what Runs and its own page show of it to anyone who may read
it, and nothing more.
"""

import uuid
from collections.abc import Mapping
from datetime import timedelta
from typing import Annotated, Any, TypedDict

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.jobs.models import Job, JobState
from hq.domains.jobs.runner import SCHEDULER

from .answer_fields import AsRead
from .answers.managed import (
    AskedAt,
    ConditionPart,
    OperationAction,
    OperationReason,
    RequestedActor,
    RequestedInterface,
)
from .automation_runs import CORRELATION_CHARACTER, CORRELATION_LONGEST
from .call_envelope import FiledIn
from .conditions import READY
from .describe import Describe, listed
from .integration_specs import DetailRead, ListFilter, ListRead, ListSort, ListToggle, ResourceSpec
from .moments import moment
from .projection import iso, page_of
from .record_errors import RecordNotFound
from .resources import BoundedQuery, SearchText, several_like
from .run_evidence import RunEvidence, TaskOutcome
from .security import CONTROLLER_INTERFACE, Capability
from .tone import Tone
from .ui import ended
from .work_runs import (
    NOT_ROUTINE,
    READ,
    Source,
    WorkRun,
    asked_with,
    hydrated,
    on_hosts,
    run_hosts,
    run_of,
    work,
    work_kinds,
)
lazy from .instances import filed_in
lazy from .resource_operations import enqueue, serialize_operation

RUNS = "runs"


# A kind of work, or a machine.
_NAMES = several_like("[A-Za-z0-9_.:-]", 253)


class RunTask(TypedDict):
    """One task's outcome on one machine, as the worker reported it."""

    host: Annotated[str, Describe("The machine the task ran on, as the playbook's inventory names it.")]
    task: Annotated[str, Describe("The task, by its name in the playbook.")]
    outcome: Annotated[
        str, Describe(ended(f"How it ended, or `{TaskOutcome.STARTED}` while it is under way: {listed(TaskOutcome)}"))
    ]
    message: Annotated[str, Describe("The task's message as text. Empty when it gave none or gave data.")]
    data: Annotated[str, Describe("The task's output as JSON data. Empty when it gave text or nothing.")]
    warnings: Annotated[
        list[str], Describe("Each warning Ansible gave of the task, each in one line; empty when it gave none.")
    ]
    tone: Annotated[str, Describe(ended(f"How its outcome is colored: {listed(Tone)}"))]


class ServedPart(TypedDict):
    """One name a certificate check found serving another certificate."""

    consumer: Annotated[str, Describe("What serves the name, as the check names it.")]
    domain: Annotated[str, Describe("The name it serves.")]
    fingerprint_sha256: Annotated[str, Describe("The SHA-256 fingerprint of the certificate it serves.")]


class StatedReading(TypedDict):
    """One kind of reading a run's playbook stated of one machine."""

    host: Annotated[str, Describe("The machine it read.")]
    kind: Annotated[str, Describe("The kind of reading.")]
    records: Annotated[list[AsRead], Describe("Its records, each shaped as its kind's.")]


class StatedPreview(TypedDict):
    """What a run's playbook wrote of what it changes on one machine, or would change in check mode."""

    host: Annotated[str, Describe("The machine.")]
    lines: Annotated[list[str], Describe("What it wrote, whole, line by line, as Ansible printed it.")]


class _Work(TypedDict):
    """What a piece of work says of itself, a job or a run."""

    url: Annotated[str, Describe("Its page in HQ, for any operation; empty for a job.")]
    resource: Annotated[str, Describe("The key of the record an operation acts on; empty for a job.")]
    title: Annotated[str, Describe("What it is, in words.")]
    state: Annotated[
        str,
        Describe(
            ended(f"Where it stands, as Runs shows it: {listed(JobState.values)}") + " "
            f"`{JobState.LOST}` is work whose worker stopped reporting."
        ),
    ]
    state_label: Annotated[str, Describe("That state in the words HQ's pages say it in.")]
    tone: Annotated[str, Describe(ended(f"How that state is colored: {listed(Tone)}"))]
    headline: Annotated[str, Describe("What it is doing or how it ended, in a sentence.")]
    hosts: Annotated[list[str], Describe("The machines it acts on, each by its name in HQ.")]
    by: Annotated[str, Describe("Who asked for it, through which interface, and who approved it, as Runs names them.")]
    approved_by: Annotated[str, Describe("Who approved it; empty for work that needed no approval.")]
    approval_url: Annotated[
        str, Describe("The page of the approval `approved_by` decided; empty where no held request was decided.")
    ]
    correlation: Annotated[str, Describe("The correlation id its asker sent; empty when it sent none.")]
    created_at: AskedAt
    started_at: Annotated[str | None, Describe("When a worker took it up; null while it waits.")]
    finished_at: Annotated[str | None, Describe("When it ended; null while it waits or works.")]
    duration_seconds: Annotated[float | None, Describe("How long it worked for; null until it ends.")]
    stated: Annotated[
        list[StatedReading],
        Describe("Each reading its playbook stated, by machine then kind; empty when it stated none."),
    ]
    check: Annotated[bool, Describe("Whether it is a preview: its playbook run in Ansible's check mode.")]


class _Evidence(TypedDict):
    """What a run shows for itself past its row: the worker's lease while it holds it, and each task's outcome."""

    effect: Annotated[
        str, Describe("What its playbook changes, as its record pins it, which cancelling it takes the authority of.")
    ]
    attempts: Annotated[int, Describe("How many times a worker has taken it up.")]
    profile: Annotated[
        str, Describe("The profile whose logins a run, scan or try of the logins plays as; empty for any other work.")
    ]
    worker: Annotated[str, Describe("The worker running it now; empty unless one is.")]
    lease_until: Annotated[
        str | None,
        Describe("When that worker must next report, or HQ reads the run as stopped; null unless one runs it."),
    ]
    events: Annotated[
        list[RunTask],
        Describe("Each task on each machine so far, in the order the worker started them, live while it runs."),
    ]
    expected: Annotated[
        str,
        Describe("The SHA-256 fingerprint of the certificate it checked each name for; empty when it checked none."),
    ]
    affected: Annotated[list[ServedPart], Describe("Each name it found serving another certificate.")]
    matched: Annotated[int, Describe("How many hostnames it found serving the expected certificate.")]


class WorkItem(_Work, _Evidence):
    """One job or run as Runs lists it, its evidence beneath."""

    id: Annotated[str, Describe("Its id: a run's `operation.id`, or a job's.")]
    source: Annotated[Source, Describe("Whether it is one of HQ's own jobs or a run of automation.")]
    kind: Annotated[
        str, Describe("What the `kind` filter names it by: a job's kind, or the command a run was asked through.")
    ]
    playbook: Annotated[str, Describe("The id of the playbook a run runs; empty for a job or any other operation.")]


def _work(run: WorkRun) -> _Work:
    return {
        "url": run.url,
        "resource": run.record.identity if run.record is not None else "",
        "title": run.title,
        "state": run.state,
        "state_label": str(run.word.label),
        "tone": run.tone,
        "headline": run.note,
        "hosts": list(run.evidence.hosts),
        "by": run.by.words,
        "approved_by": run.by.approved_by,
        "approval_url": run.by.approval_url,
        "correlation": run.evidence.correlation,
        "created_at": iso(run.created_at),
        "started_at": iso(run.started),
        "finished_at": iso(run.finished),
        # Only an ended run's, so two reads of the same run answer alike.
        "duration_seconds": run.duration if run.finished else None,
        "stated": list(run.evidence.stated),
        "check": run.preview,
    }


def _evidence(run: WorkRun) -> _Evidence:
    evidence = run.evidence
    return {
        "effect": run.effect,
        "attempts": evidence.attempts,
        "profile": evidence.profile,
        "worker": evidence.worker,
        "lease_until": iso(evidence.lease_until),
        # The fields a task's line on Runs draws, whatever else the report held.
        "events": [
            {
                "host": event.get("host", ""),
                "task": event.get("task", ""),
                "outcome": event.get("outcome", ""),
                "message": event.get("message", ""),
                "data": event.get("data", ""),
                "warnings": event.get("warnings", []),
                "tone": event.get("tone", ""),
            }
            for event in evidence.events
        ],
        "expected": evidence.expected,
        "affected": [
            {
                "consumer": str(item.get("consumer") or ""),
                "domain": str(item.get("domain") or ""),
                "fingerprint_sha256": str(item.get("fingerprint_sha256") or ""),
            }
            for item in evidence.affected
        ],
        "matched": evidence.matched,
    }


def evidence_of(item: Mapping[str, Any]) -> RunEvidence:
    """What a listed piece of work shows for itself, read back from its item."""

    return RunEvidence(
        hosts=tuple(item["hosts"]),
        profile=item["profile"],
        correlation=item["correlation"],
        worker=item["worker"],
        lease_until=moment(item["lease_until"]),
        attempts=item["attempts"],
        events=tuple(item["events"]),
        stated=tuple(item["stated"]),
        expected=item["expected"],
        consumers=(
            *({**served, "matches_expected": False} for served in item["affected"]),
            *({"matches_expected": True} for _ in range(item["matched"])),
        ),
    )


class OperationItem(WorkItem):
    """One operation asked of a worker, as Runs says it, with what only an operation has."""

    action: OperationAction
    reason: OperationReason
    requested_actor: RequestedActor
    requested_interface: RequestedInterface
    condition: Annotated[ConditionPart | None, Describe("The first condition its run reported holding; null for none.")]
    result: Annotated[
        dict[str, Any],
        Describe("What its worker reported of its run, leaving out a certificate's file; empty until then."),
    ]


class RunItem(OperationItem):
    """One run, a playbook's, a scan or work the controller takes, with what only its own read carries."""

    preview: Annotated[
        list[StatedPreview],
        Describe("Ansible's output of what its playbook changes, by machine. Empty when it wrote nothing."),
    ]
    instance: FiledIn


def work_item(run: WorkRun) -> WorkItem:
    """A piece of work as every answer says it (``WorkItem``)."""

    if run.source == READ:
        raise ValueError("A read asked of the controller is no work the list holds.")
    return {
        **_work(run),
        **_evidence(run),
        "id": run.id,
        "source": run.source,
        "kind": run.kind,
        "playbook": run.procedure,
    }


def get_run(run_id: str) -> RunItem:
    """One run by its operation id, with what a playbook wrote of each machine's changes."""

    try:
        found = run_of(str(uuid.UUID(run_id)))
    except ValueError, DjangoValidationError:
        found = None
    if found is None:
        raise RecordNotFound("No run has that id.")
    run, operation = found
    written = operation.hosts.exclude(preview="").order_by("host").values_list("host", "preview")
    return {
        **serialize_operation(operation, run),
        "preview": [{"host": host, "lines": text.splitlines()} for host, text in written],
        "instance": filed_in(operation),
    }


def list_work(*, query: str | None = None, limit: int = 50) -> dict[str, Any]:
    """HQ's jobs and the automation runs it queued, as one list, a page at a time."""

    page = page_of(work(query or ""), limit)
    return {**page, "items": [work_item(run) for run in hydrated(page["items"])]}


def get_work(work_id: str) -> WorkItem:
    """One job or run by its id, as the list says it."""

    try:
        found = hydrated(work().kept(Q(pk=uuid.UUID(work_id))))
    except ValueError:
        found = []
    if not found:
        raise RecordNotFound("No job or run has that id.")
    return work_item(found[0])


class WorkQuery(BoundedQuery):
    query: SearchText = None


def _jobs(*made: tuple[str, str, JobState, int]) -> list[str]:
    """Jobs of each kind, label, state and age in hours, as their ids."""

    now, ids = timezone.now(), []
    for kind, label, state, hours in made:
        job = Job.objects.create(kind=kind, label=label, state=state)
        # Dated after the insert: the column stamps itself on create.
        Job.objects.filter(pk=job.pk).update(created_at=now - timedelta(hours=hours))
        ids.append(str(job.pk))
    return ids


def _applied(key: str, interface: str, conditions: list[dict[str, Any]]) -> OperationRequest:
    """An apply of a new record holding ``conditions``, asked through ``interface``."""

    record = ManagedResource.objects.create(
        key=key,
        kind="adguard.rewrite",
        spec={"domain": f"{key}.example.com", "answer": "192.0.2.10"},
        conditions=conditions,
    )
    asked = {"requested_actor": "example", "requested_interface": interface, "input": {"generation": 1}}
    return enqueue(OperationRequest.Action.RECONCILE, lambda: (record, asked))[0]


def _failed_on(key: str, *, hours: float, ready_since_hours: float) -> str:
    """A failed apply of a record that has read Ready since that long ago, as its id."""

    now = timezone.now()
    since = (now - timedelta(hours=ready_since_hours)).isoformat()
    ready = [{"type": READY, "status": True, "reason": "Observed", "message": "", "since": since}]
    operation = _applied(key, "web", ready)
    # Ended and dated after the insert: the column stamps itself on create.
    ended = now - timedelta(hours=hours)
    OperationRequest.objects.filter(pk=operation.pk).update(
        state=OperationRequest.State.FAILED, completed_at=ended, created_at=ended
    )
    return str(operation.pk)


def _failed_first() -> tuple[str, ...]:
    """Work whose kind's latest run failed leads, then the newest first: a
    kind that failed and ran again since leads no more, nor a failed apply
    whose record has read Ready since it ended."""

    recovered, again, failed, newest = _jobs(
        ("example.recovers", "Recovers", JobState.FAILED, 5),
        ("example.recovers", "Recovers", JobState.SUCCEEDED, 1),
        ("example.fails", "Fails", JobState.FAILED, 3),
        ("example.newest", "Newest", JobState.SUCCEEDED, 0),
    )
    failing = _failed_on("example-failing", hours=2, ready_since_hours=4)
    superseded = _failed_on("example-superseded", hours=0.5, ready_since_hours=0.25)
    return failing, failed, newest, superseded, again, recovered


def _routine() -> tuple[tuple[str, ...], tuple[()]]:
    """A job HQ's schedule started that ended well and said nothing, and an
    apply its controller asked for that ended well changing nothing, which
    the toggle brings back."""

    job = Job.objects.create(kind="example.tidy", label="Tidy", state=JobState.SUCCEEDED, actor=SCHEDULER)
    operation = _applied("example-unchanged", CONTROLLER_INTERFACE, [])
    OperationRequest.objects.filter(pk=operation.pk).update(
        state=OperationRequest.State.SUCCEEDED, completed_at=timezone.now(), result={"changed": False}
    )
    return (str(job.pk), str(operation.pk)), ()


def _a_to_z() -> tuple[str, ...]:
    """What work is called, read case-blind."""

    zebra, alpha = _jobs(
        ("example.zebra", "Zebra work", JobState.SUCCEEDED, 0), ("example.alpha", "alpha work", JobState.SUCCEEDED, 0)
    )
    return alpha, zebra


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "work",
            "Runs",
            "HQ's own jobs and every operation it queued, as Runs lists them: who asked, its state, its "
            "machines and each task's outcome.",
            Capability.READ,
            listing=ListRead(
                list_work,
                WorkQuery,
                WorkItem,
                sorts=(
                    ListSort("failed", "Still failing first", ("lead", "-created_at"), _failed_first),
                    ListSort("-failed", "Still failing last", ("-lead", "-created_at")),
                    *ListSort.both("-created_at", "Newest first", "Oldest first"),
                    ListSort("title", "Run A–Z", ("title", "-created_at"), _a_to_z),
                    ListSort("-title", "Run Z–A", ("-title", "-created_at")),
                ),
                filters=(
                    ListFilter("state", "State", JobState.choices, lookup="seen"),
                    # A kind and a machine are offered where work has named them.
                    ListFilter("kind", "Run", lambda: [(k.kind, k.title) for k in work_kinds()], pattern=_NAMES),
                    ListFilter(
                        "host", "Host", lambda: [(host, host) for host in run_hosts()], pattern=_NAMES, narrows=on_hosts
                    ),
                    ListFilter(
                        "correlation",
                        "Correlation",
                        typed=True,
                        pattern=several_like(CORRELATION_CHARACTER, CORRELATION_LONGEST),
                        narrows=asked_with,
                    ),
                ),
                toggles=(
                    ListToggle(
                        "routine",
                        "Routine work",
                        "True for HQ's own upkeep too: the jobs its schedule ran that ended well and said nothing, "
                        "and the work its controller asked for that ended well and changed nothing; absent, they "
                        "are left out.",
                        Q(),
                        _routine,
                        unasked=NOT_ROUTINE,
                    ),
                ),
                counted=False,
            ),
            detail=DetailRead(get_work, WorkItem, example="ce95e75a-c9b7-502f-9d9c-244f9f733b66"),
            identifier="id",
            web_route="jobs:list",
        ),
        ResourceSpec(
            RUNS,
            "Runs",
            "Every operation HQ queued, a playbook's run, a scan or work the controller takes: its machines, who "
            "asked and approved it, its state and each task's outcome.",
            Capability.READ,
            detail=DetailRead(get_run, RunItem, example="ce95e75a-c9b7-502f-9d9c-244f9f733b66"),
            identifier="id",
            web_route="jobs:list",
        ),
    )
