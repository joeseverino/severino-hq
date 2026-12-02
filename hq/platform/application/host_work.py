"""The host's own background work, declared as any outbound work is.

Nobody is offered it as a capability: HQ starts each piece whose cadence has
come round as it comes round (``start_scheduled``), a unit asks for the rest
by name over the bridge socket (``outbound_work.run_for_host``), and HQ starts
one itself when it learns something is due sooner or, for work a boot leaves,
once it serves (``due_at_start``). A test holds the shipped units to this list.
"""

from datetime import datetime, timedelta
from functools import cache
from typing import Any

from django.conf import settings
from django.utils import timezone
lazy from django.contrib.sessions.models import Session
lazy from django.core.management import call_command
lazy from django.db.migrations.recorder import MigrationRecorder
lazy from django.db.models import Max

from hq.platform.core.duties import Duty
lazy from hq.domains.content.content_sync import ContentSyncError, sync_content_index
lazy from hq.domains.control_plane.models import APPROVAL_LAPSE, ApprovalRequest, InboundSource, OperationRequest
lazy from hq.domains.control_plane.observations import OBSERVATIONS
lazy from hq.domains.control_plane.observations.automation import LOGIN_KIND
lazy from hq.domains.control_plane.observations.host import UNIT_FAILED
lazy from hq.domains.jobs import runner
lazy from hq.domains.jobs.models import LAPSE, Job, JobState
lazy from hq.domains.jobs.runner import Failed
lazy from hq.platform.core.audit import prune_routine, record_operation
lazy from hq.platform.core.database import optimize
lazy from hq.platform.core.models import AuditLog
lazy from hq.platform.search_index.models import SearchDocument
lazy from hq.platform.search_index.services import reproject

from .moments import Span
from .outbound_work import OutboundWork
from .ui import counted
lazy from . import approvals, automation_logins, outbound_work, public_registry
lazy from .automation_adoption import prune_proposals
lazy from .inbound import apply_events, prune_events
lazy from .public_registry import refresh


def prune_audit(_progress: Any = None, *, subject: str = "", principal: Any = None) -> dict[str, Any]:
    """Delete routine audit events, and the procedure proposals nothing
    still needs, past the one routine window, on the record."""

    del subject, principal
    days = int(settings.SEVERINO_AUDIT_ROUTINE_DAYS)
    deleted = prune_routine(days=days)
    if deleted:
        record_operation(
            "audit.prune",
            f"Deleted {counted(deleted, 'routine event', 'routine events')} older than {Span(timedelta(days=days))}.",
            action=AuditLog.Action.DELETED,
            metadata={"deleted": deleted, "days": days},
        )
    # Each proposal's deletion is audited as itself.
    proposals = prune_proposals()
    # The one job that holds the database every day is when SQLite refreshes
    # its planner statistics.
    optimize()
    return {"deleted": deleted, "days": days, "proposals": proposals}


def _clear_sessions(_progress: Any, *, subject: str, principal: Any) -> dict[str, Any]:
    """A session row outlives its expiry until something deletes it."""

    del subject, principal
    before = Session.objects.count()
    call_command("clearsessions")
    return {"deleted": before - Session.objects.count()}


# What a content sync says on a host that names no index.
NO_CONTENT_INDEX = "No content index set."


def _content_index(progress: Any, *, subject: str, principal: Any) -> dict[str, Any]:
    """The site's content index, synced: a host that names none has no
    content source, which is no failure (settings.CONTENT_INDEX_URL)."""

    del subject, principal
    if not settings.CONTENT_INDEX_URL:
        progress(NO_CONTENT_INDEX)
        return {}
    try:
        return sync_content_index()
    except ContentSyncError as exc:
        raise Failed(str(exc)) from exc


def _public_registry(_progress: Any, *, subject: str, principal: Any) -> dict[str, Any]:
    del subject
    return refresh(principal=principal)


def _logins(progress: Any, *, subject: str, principal: Any) -> dict[str, Any]:
    del subject
    return automation_logins.ask_logins(principal, asked_in=progress.job_id)


def _unit_state(progress: Any, *, subject: str, principal: Any) -> dict[str, Any]:
    """Tell HQ a unit on its machine failed, which has the controller read
    the machine's units now.

    The failed unit is not named and need not be. The reading says which.
    """

    del subject, principal
    event = {
        "provider": "host",
        "event": UNIT_FAILED,
        "delivery_id": progress.job_id,
        "received_at": timezone.now().isoformat(),
    }
    return apply_events({"source": InboundSource.HOST, "events": [event]})


# The search index drawn again from its records (``search_index.services.reproject``).
REPROJECT = "search.reproject"


def _reproject(progress: Any, *, subject: str, principal: Any) -> dict[str, Any]:
    del subject, principal
    return reproject(progress)


def _reproject_due() -> bool:
    """A migration of the search index changes what its rows hold, and drawing
    them again grows with every record HQ holds, so no boot waits on it: it is
    due from when the latest one was applied until a reprojection asked for
    after it succeeds."""

    applied = MigrationRecorder.Migration.objects.filter(app=SearchDocument._meta.app_label).aggregate(
        latest=Max("applied")
    )["latest"]
    job = outbound_work.last_job(REPROJECT)
    return applied is not None and not (
        job is not None and job.created_at >= applied and job.state == JobState.SUCCEEDED
    )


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
    moments = (
        outbound_work.start_due(),
        LAPSE.next(Job.objects.all(), now),
        APPROVAL_LAPSE.next(ApprovalRequest.objects.all(), now),
    )
    return min((moment for moment in moments if moment is not None), default=None)


@cache
def scheduled_reads() -> frozenset[str]:
    """The tables a write to which can move when ``start_scheduled`` next has
    work: a job queued, beating or ended, an approval asked for or answered."""

    return frozenset(model._meta.db_table for model in (Job, ApprovalRequest))


# Starts the work whose cadence has come round, and settles what ran out
# unanswered, on the keeper's turn.
SCHEDULED = Duty(scheduled_reads, start_scheduled)


DAILY = timedelta(days=1)


def _own(name: str, label: str, run: Any, every: timedelta | None = None, **rest: Any) -> OutboundWork:
    return OutboundWork(name, label, "", "", run, every=every, offered=False, **rest)


def _reading(name: str, label: str, run: Any, reads: tuple[str, ...]) -> OutboundWork:
    """Work that takes readings, done as often as the most often read of them
    is (each kind's ``every``), so its clock is the readings' own."""

    every = min((spec.every for kind in reads if (spec := OBSERVATIONS[kind]).every is not None), default=None)
    return _own(name, label, run, every=every, reads=reads)


def _read_here() -> tuple[str, ...]:
    """The readings HQ takes itself on its clock, each from a public registry (``read_by``)."""

    return tuple(kind for kind, spec in OBSERVATIONS.items() if spec.read_by == "hq" and not spec.on_open)


def outbound() -> tuple[OutboundWork, ...]:
    """Work with ``every`` is done on that cadence (``start_scheduled``).
    Work without one is asked for by a unit of its own (``units.read``,
    through ``OnFailure=``), by HQ when it learns something is due sooner, or
    by HQ's start (``due_at_start``)."""

    return (
        _own("audit.prune", "Log cleanup", prune_audit, every=DAILY),
        _own("content.sync", "Content sync", _content_index, every=DAILY),
        _own("events.prune", "Event cleanup", prune_events, every=DAILY),
        # The act it asks of each profile's worker, by that act's name.
        _reading(automation_logins.TRY, OperationRequest.Action.TRY_LOGINS.label, _logins, (LOGIN_KIND,)),
        _reading(public_registry.REFRESH, "Registry refresh", _public_registry, _read_here()),
        _own(REPROJECT, "Search reindex", _reproject, due_at_start=_reproject_due),
        _own("sessions.clear", "Session cleanup", _clear_sessions, every=DAILY),
        _own("units.read", "Service check", _unit_state),
    )
