"""The host's own background work, declared as any outbound work is.

Nobody is offered it as a capability: HQ starts each piece whose cadence has
come round as it comes round (``start_scheduled``), and the rest when it
learns something is due sooner or, for work a boot leaves, once it serves
(``due_at_start``).
"""

import re
from datetime import datetime, timedelta
from itertools import chain
from typing import Any

from django.conf import settings
from django.utils import timezone
from django.utils.text import get_text_list
lazy from django.contrib.sessions.models import Session
lazy from django.core.management import call_command
lazy from django.db.migrations.recorder import MigrationRecorder
lazy from django.db.models import Max, Q

from hq.platform.core.duties import Duty, earliest
lazy from hq.domains.control_plane.models import APPROVAL_LAPSE, ApprovalRequest, OperationRequest, WorkflowInstance
lazy from hq.domains.control_plane.observations import OBSERVATIONS
lazy from hq.domains.control_plane.observations.automation import LOGIN_KIND
lazy from hq.domains.control_plane.observations.host import SIGN_IN_KEY_KIND
lazy from hq.domains.jobs import runner
lazy from hq.domains.jobs.models import LAPSE, Job, JobState
lazy from hq.domains.jobs.runner import Failed
lazy from hq.platform.core import sign_in_key
lazy from hq.platform.core.audit import OPERATION_AUDIT_TYPE, prune_routine, record_operation
lazy from hq.platform.core.database import delete_by_rows, newest, optimize
lazy from hq.platform.core.models import AuditLog
lazy from hq.platform.search_index.models import SearchDocument
lazy from hq.platform.search_index.services import left, reproject

from .labels import lower_first
from .moments import Span
from .outbound_work import OutboundWork, start_due_at_start
from .ui import counted, ended
lazy from . import approvals, automation_logins, automation_runs, cadence, outbound_work, public_registry, sweep_verdict
lazy from .automation_adoption import prune_proposals
lazy from .inbound import prune_events
lazy from .playbook_reach import reachable
lazy from .public_registry import refresh
lazy from .reading_due import Clock, declare, next_due

# A run's id as what HQ keeps of one names it, alone or in its page's address.
_RUN_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _prune_work(cutoff: datetime) -> int:
    """Delete the routine jobs and runs that ended before ``cutoff``; how many.
    Kept are the newest of each kind and any that a workflow, an approval, a
    scan result or a kept audit row names, so no page links to one that is gone."""

    said = chain(
        WorkflowInstance.objects.values_list("steps", "carries"),
        ApprovalRequest.objects.values_list("result", "decision_note"),
    )
    named = {run for each in said for run in _RUN_ID.findall(str(each))}
    alone = OperationRequest.objects.filter(instance=None, approval=None, proposal=None)
    deleted = 0
    for rows, end, *kind in ((Job.objects.all(), "finished_at", "kind"), (alone, "completed_at", "resource", "action")):
        # By the rows it finds, since a kind with no routine row is a NULL, which no exclusion passes.
        kept = list(rows.filter(pk__in=newest(rows.model, *kind, where="routine")).values_list("pk", flat=True))
        spent = rows.filter(routine=True, **{f"{end}__lt": cutoff}).exclude(pk__in=kept)
        old = set(map(str, spent.values_list("pk", flat=True)))
        about = Q(object_type__in=(runner.AUDIT_TYPE, OPERATION_AUDIT_TYPE), object_id__in=old)
        for names in AuditLog.objects.filter(about | Q(operation_id__in=old)).values_list("object_id", "operation_id"):
            named.update(names)
        deleted += delete_by_rows(rows.filter(pk__in=old - named))[rows.model._meta.label]
    return deleted


def prune_audit(_progress: Any = None) -> dict[str, Any]:
    """Delete routine audit events, the procedure proposals nothing still
    needs and HQ's own routine work, past the one routine window, on the record."""

    days = int(settings.SEVERINO_AUDIT_ROUTINE_DAYS)
    events = prune_routine(days=days)
    # Each proposal's deletion is audited as itself.
    proposals = prune_proposals()
    # Last, since an event or a proposal kept keeps the work it names.
    work = _prune_work(timezone.now() - timedelta(days=days))
    if events or work:
        gone = (
            f"{counted(events, 'routine event', 'routine events')} and {counted(work, 'routine run', 'routine runs')}"
        )
        record_operation(
            "audit.prune",
            f"Deleted {gone} older than {Span(timedelta(days=days))}.",
            action=AuditLog.Action.DELETED,
            metadata={"deleted": events, "work": work, "days": days},
        )
    # The one job that holds the database every day is when SQLite refreshes
    # its planner statistics.
    optimize()
    return {"deleted": events + work, "days": days, "proposals": proposals}


def _clear_sessions(_progress: Any) -> dict[str, Any]:
    """A session row outlives its expiry until something deletes it."""

    before = Session.objects.count()
    call_command("clearsessions")
    return {"deleted": before - Session.objects.count()}


def _public_registry(_progress: Any, *, principal: Any) -> dict[str, Any]:
    return refresh(principal=principal)


def _logins(progress: Any, *, principal: Any) -> dict[str, Any]:
    return automation_logins.ask_logins(principal, asked_in=progress.job_id)


def _run_reads(progress: Any, *, principal: Any) -> dict[str, Any]:
    """Queue a run of each playbook that states a reading only a run takes,
    on every machine it reaches, once for this job; a read waits for no
    approval. Failed where one could not be run, in its refusal's words, so
    the next try comes within ``runner.RETRY``. A reading no adopted playbook
    states is its row's to say (``sight_part``), and noted here."""

    kinds = _read_by_run()
    asked: dict[str, list[str]] = {}
    refused = []
    for manifest in {found.id: found for kind in kinds for found in automation_runs.readers(kind)}.values():
        once = f"{automation_runs.READS}:{manifest.id}:{progress.job_id}"
        if why := automation_runs.queue_read(manifest, principal=principal, once=once):
            refused.append(why)
        else:
            asked[manifest.id] = list(reachable(manifest))
    if refused:
        raise Failed(" ".join(refused))
    if unread := [lower_first(OBSERVATIONS[kind].label) for kind in kinds if not automation_runs.readers(kind)]:
        progress(ended(f"No adopted playbook reads {get_text_list(unread, 'or')}"))
    return {"asked": asked}


def _sign_in_key(_progress: Any) -> dict[str, Any]:
    read = sign_in_key.read()
    return {"key_id": read.key_id, "unusable": read.unusable}


def _signer_holds_it(_subject: str) -> bool:
    """Only the host's signer is read: a key file is read where it lies, each time."""

    return isinstance(sign_in_key.holder(), sign_in_key.HostTPM)


# The search index drawn again from its records (``search_index.services.reproject``).
REPROJECT = "search.reproject"


def _reproject(progress: Any) -> dict[str, Any]:
    return reproject(progress)


def _reproject_due() -> bool:
    """A migration of the search index changes what its rows hold, and drawing
    them again grows with every record HQ holds, so no boot waits on it: it is
    due from when the latest one was applied until a reprojection asked for
    after it succeeds, and while a row stands that nothing keeps (``left``),
    as an older release leaves on the way back to this one."""

    if left().exists():
        return True
    applied = MigrationRecorder.Migration.objects.filter(app=SearchDocument._meta.app_label).aggregate(
        latest=Max("applied")
    )["latest"]
    job = outbound_work.last_job(REPROJECT)
    return applied is not None and not (
        job is not None and job.created_at >= applied and job.state == JobState.SUCCEEDED
    )


def declare_readings() -> None:
    """One row for each kind this release reads, by HQ itself or on a
    controller's pass, saying when it is next read (``reading_due``)."""

    here = {kind: Clock(every) for kind, every in read_here().items()}
    declare(here | sweep_verdict.clocks(), sweep_verdict.subject_clocks())


def _boot_reads(_progress: Any) -> dict[str, Any]:
    declare_readings()
    return {"asked": cadence.request_boot_reads()}


def start_scheduled() -> datetime | None:
    """Settle what ran out unanswered, start the host's and the extensions'
    work whose cadence has come round, each as its own job so each says how
    it ended, and say when the next of them comes due with time alone. A duty
    of the web application's keeper (``core.ahead``).

    Settling is here rather than on a page, since a GET has no effect: a job
    whose process stopped is marked lost, and an approval nobody answered in
    time is marked lapsed. A page already shows each as it stands.
    """

    runner.reap()
    approvals.lapse_expired()
    now = timezone.now()
    return earliest(
        outbound_work.start_due(),
        LAPSE.next(Job.objects.all(), now),
        APPROVAL_LAPSE.next(ApprovalRequest.objects.all(), now),
    )


# Starts the work whose cadence has come round, and settles what ran out
# unanswered, on the keeper's turn: a job queued, beating or ended, an
# approval asked for or answered, a run ended, or a reading's due moment moved,
# as storing one the sweep reads moves it, moves when it next has work.
SCHEDULED = Duty(
    ("jobs.Job", "control_plane.ApprovalRequest", "control_plane.OperationRequest", "control_plane.ReadingDue"),
    start_scheduled,
)
# Starts what a boot leaves to derive and to read, on the keeper's first turn.
LEFT_BY_START = Duty((), start_due_at_start)


DAILY = timedelta(days=1)


def _own(name: str, label: str, run: Any, every: timedelta | None = None, **rest: Any) -> OutboundWork:
    return OutboundWork(name, label, "", "", run, every=every, offered=False, **rest)


def _reading(name: str, label: str, run: Any, reads: tuple[str, ...], **rest: Any) -> OutboundWork:
    """Work that takes readings, done as often as the most often read of them
    is (each kind's ``every``), so its clock is the readings' own."""

    every = min((spec.every for kind in reads if (spec := OBSERVATIONS[kind]).every is not None), default=None)
    return _own(name, label, run, every=every, reads=reads, **rest)


def read_here() -> dict[str, timedelta]:
    """The readings HQ takes itself on a clock (``read_by``), and how often:
    when each of their subjects is next read is a row (``reading_due``)."""

    return {
        kind: spec.every
        for kind, spec in OBSERVATIONS.items()
        if spec.read_by == "hq" and spec.every is not None and not spec.on_open
    }


def _read_by_run() -> tuple[str, ...]:
    """The readings only a playbook's run states on a clock, each from the playbooks HQ runs for it (``read_by``)."""

    return tuple(kind for kind, spec in OBSERVATIONS.items() if spec.read_by == "run" and not spec.on_open)


def outbound() -> tuple[OutboundWork, ...]:
    """Work with ``every`` is done on that cadence (``start_scheduled``).
    Work without one is started by HQ when it learns something is due
    sooner, or by HQ's start (``due_at_start``)."""

    here = tuple(read_here())
    return (
        _own("audit.prune", "Log cleanup", prune_audit, every=DAILY),
        _own("events.prune", "Event cleanup", prune_events, every=DAILY),
        # The act it asks of each profile's worker, by that act's name.
        _reading(
            automation_logins.TRY,
            OperationRequest.Action.TRY_LOGINS.label,
            _logins,
            (LOGIN_KIND,),
            owed=automation_logins.next_try,
        ),
        _reading(public_registry.REFRESH, "Registry refresh", _public_registry, here, owed=lambda: next_due(here)),
        _reading(automation_runs.READS, "Playbook reads", _run_reads, _read_by_run()),
        _own(REPROJECT, "Search reindex", _reproject, due_at_start=_reproject_due),
        _own("hq.start", "Reads at start", _boot_reads, due_at_start=cadence.boot_reads_due),
        _own(
            "sign_in.read",
            "Sign-in key read",
            _sign_in_key,
            reads=(SIGN_IN_KEY_KIND,),
            reads_due=_signer_holds_it,
        ),
        _own("sessions.clear", "Session cleanup", _clear_sessions, every=DAILY),
    )
