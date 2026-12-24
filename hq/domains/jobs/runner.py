"""Running a job off the request thread, and saying so while it happens.

A thread rather than a queue: this host is one process against one SQLite
file, so a broker would add another thing to deploy and to fail. The row
stands in for its durability: a job whose process vanished is `lost`, not
silently absent.
"""

import logging
import threading
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any, Final, override

from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Count, Max, Q, QuerySet
from django.utils import timezone

from hq.platform.application.labels import capfirst
from hq.platform.application.moments import Span
from hq.platform.application.projection import iso
from hq.platform.application.record_errors import RecordConflict
from hq.platform.application.security import CLI_ACTOR, JOB_INTERFACE, Principal, person_of
from hq.platform.core.attribution import OperationContext, own_operation
from hq.platform.core.audit import Outcome, tallied, work_ended
from hq.platform.core.facets import Counts, Failure
from hq.platform.core.models import AuditLog
from hq.platform.core.outbound import OutboundInRequest, serving_request
from hq.platform.core.outbound_allowed import off_request
from hq.platform.core.outside_requests import connections_of_its_own
lazy from hq.platform.application.history import read_request_type

from .models import LAPSE, LIVE, LOST_ERROR, Job, live

logger = logging.getLogger("severino.jobs")

# What a job whose thread could not start says went wrong.
NOT_STARTED = "HQ could not start the job. HQ's log says why."


def unexpected(kind: str, job_id: Any) -> str:
    """What a job a fault stopped says: the fault's kind, and where its trace is."""

    return f"It stopped on an unexpected {kind}; HQ's log, under job {job_id}, says why."


# How often progress reaches the database, at most. Work may report per
# record; at a few million records the reporting would cost more than the work.
REPORT_SECONDS = 2.0


class Progress:
    """What the work reports through. Cheap to call, and rate-limited.

    The work gets this rather than the Job, so it can report progress but not
    change state: the runner owns what state means.
    """

    def __init__(self, job: Job):
        self._job = job
        self._last = 0.0
        self._note = ""

    @property
    def job_id(self) -> str:
        """The job it reports for."""

        return str(self._job.pk)

    def __call__(self, note: str = "", percent: int | None = None, *, force: bool = False) -> None:
        now = timezone.now()
        # A changed note always writes. The limit is for a step repeating
        # itself, not for the work moving on: swallowing the transition
        # leaves the panel claiming to still be doing the previous step,
        # which is indistinguishable from a hang.
        changed = bool(note) and note != self._note
        if not force and not changed and self._last and (now.timestamp() - self._last) < REPORT_SECONDS:
            return
        if note:
            self._note = note
        self._last = now.timestamp()
        fields: dict[str, Any] = {}
        if note:
            fields["note"] = note[:200]
        if percent is not None:
            fields["percent"] = max(0, min(100, int(percent)))
        # `update`, not `save`: this runs while the work holds its own
        # transactions, and a full save would write columns it is changing.
        # It also cannot resurrect a job something else has finished.
        if fields:
            Job.objects.filter(pk=self._job.pk).update(**fields)


# How often a running job's heartbeat moves: several times within ``HEARTBEAT_GRACE``.
BEAT_SECONDS = 60.0


class _Heartbeat(threading.Thread):
    """Beats for a job while its work runs, however long the work says nothing."""

    def __init__(self, job_id: Any):
        super().__init__(name=f"heartbeat:{job_id}", daemon=True)
        self._job_id = job_id
        self._ended = threading.Event()

    @override
    def run(self) -> None:
        with off_request(), connections_of_its_own():
            while not self._ended.wait(BEAT_SECONDS):
                try:
                    _running(self._job_id).update(heartbeat_at=timezone.now())
                except DatabaseError:
                    # The database is another writer's for now: the next beat says it.
                    logger.warning("jobs.beat_missed job=%s", self._job_id, exc_info=True)

    def __enter__(self) -> None:
        self.start()

    def __exit__(self, *_exc: object) -> None:
        self._ended.set()
        self.join()


def _running(job_id: Any) -> QuerySet[Job]:
    """The job while it runs: its beat and its end write no other, so neither writes over a verdict."""

    return Job.objects.filter(pk=job_id, state=Job.State.RUNNING)


# What a person is told when a job of the same kind is live, whatever the kind.
ALREADY_RUNNING: Final = "Already running."


class Failed(RuntimeError):
    """The work ended without doing what was asked, and this is why.

    Work raises it with a sentence for whoever asked: the job ends failed and
    that sentence is what its control says. Any other exception is a fault,
    recorded by its kind, with its traceback in the log.
    """


def _record(kind, label, *, principal, request) -> Job:
    # A job of this kind whose process stopped would hold the one live slot.
    reap(kind)
    try:
        with transaction.atomic():
            return Job.objects.create(
                kind=kind,
                label=label,
                actor=principal.actor,
                requested_by=person_of(principal),
                request=request or {},
                state=Job.State.QUEUED,
            )
    except IntegrityError as exc:
        # The one-live-job rule, and only that: any other refusal is itself.
        if live(kind) is not None:
            raise RecordConflict(ALREADY_RUNNING) from exc
        raise


def start(
    kind: str,
    label: str,
    work: Callable[[Progress], dict[str, Any]],
    *,
    principal: Principal,
    request: dict | None = None,
) -> Job:
    """Record ``principal``'s job, then run it on a thread. Returns once
    recorded. A process that ends once it has answered waits for it first
    (``wait``).

    `work` is called with a `Progress`; whatever it returns is stored as the
    job's result.
    """
    job = _record(kind, label, principal=principal, request=request)
    # Once the row is committed: a thread has a connection of its own, which
    # cannot see a job an enclosing transaction has not committed yet.
    _after_commit(lambda: _launch(job, work))
    return job


# Where a job's start waits for its row to be committed; held_jobs answers it
# at once, since a test's transaction never commits.
_after_commit = transaction.on_commit


# What the thread of every job this process started is named with.
_THREAD = "job:"


def wait() -> None:
    """Wait for every job this process started to end."""

    for thread in threading.enumerate():
        if thread.name.startswith(_THREAD):
            thread.join()


def _launch(job: Job, work: Callable[[Progress], dict[str, Any]]) -> None:
    """Start the job's thread; a thread that cannot start ends the job failed."""

    try:
        threading.Thread(target=run_job, args=(job.pk, work), name=f"{_THREAD}{job.kind}", daemon=True).start()
    except RuntimeError:
        logger.exception("jobs.not_started job=%s kind=%s", job.pk, job.kind)
        ended = _end(job, "could not start", timezone.now(), ok=False)
        Job.objects.filter(pk=job.pk).update(state=Job.State.FAILED, error=NOT_STARTED, finished_at=ended)
        raise


def run(
    kind: str,
    label: str,
    work: Callable[[Progress], dict[str, Any]],
    *,
    principal: Principal,
    request: dict | None = None,
) -> Job:
    """Record ``principal``'s job and run it to its end on the calling thread.

    For a process with nobody waiting on it and nothing to outlive: a command
    a timer runs exits when it returns, which would end a job's thread with
    it. The row, the one-live-job rule and the audit entry are the same as
    `start` gives. A request is refused: it would be waiting on the work.
    """
    serving = serving_request()
    if serving:
        raise OutboundInRequest(
            f"{serving} tried to run the {kind} job itself. A request starts a job and answers at once."
        )
    job = _record(kind, label, principal=principal, request=request)
    _work(job.pk, work)
    job.refresh_from_db()
    return job


def run_job(job_id, work: Callable[[Progress], dict[str, Any]]) -> None:
    # A job is nobody's request: it may wait on whatever its work needs, on
    # connections of its thread's own. Work `run` runs on the caller's thread
    # leaves the caller's alone.
    with off_request(), connections_of_its_own():
        _work(job_id, work)


def _work(job_id, work: Callable[[Progress], dict[str, Any]]) -> None:
    started = timezone.now()
    queued = Job.objects.filter(pk=job_id, state=Job.State.QUEUED)
    if not queued.update(state=Job.State.RUNNING, started_at=started, heartbeat_at=started):
        # Found lost before its thread ran, so another of its kind may be under way.
        return
    job = Job.objects.get(pk=job_id)
    progress = Progress(job)

    # One context around everything, entered once, with the job id as the
    # operation id, so "what did this import change?" is a query.
    #
    # Around the whole try/except, not inside each branch: a
    # `@contextmanager` is a single-use generator, and a second `with` would
    # raise on the failure path.
    with own_operation(job, requester=_requester(job)), tallied() as written:
        # The audit row is written before the state changes, both ways round:
        # anything that sees a job finished can rely on the record of how it
        # finished already existing. The other order is a race that hides,
        # since the audit lands microseconds later.
        try:
            with _Heartbeat(job_id):
                result = work(progress) or {}
            ended = timezone.now()
            # Counts come from the work, which is the only thing that knows
            # what it changed. Reported as a facet so `counts.created` means
            # the same here as it does for an infrastructure reconcile.
            counts = _counts(result)
            changed = _changed(counts, written)
            routine = not changed and _routine(job)
            # The rest of the result is recorded beside the counts, which say their own numbers.
            counted = counts[0].as_metadata() if counts else {}
            ended = _end(
                job,
                "finished" if changed else "finished with nothing to change",
                ended,
                routine=routine,
                facets=tuple(counts),
                detail={key: value for key, value in result.items() if key not in counted},
            )
            _running(job_id).update(
                state=Job.State.SUCCEEDED,
                result=result,
                routine=routine,
                percent=100,
                finished_at=ended,
                heartbeat_at=ended,
            )
        except Failed as said:
            # A stated outcome, not a fault: the sentence is the whole record.
            _fail(job, str(said) or "Failed.", Failure(message=str(said)[:400], kind="Failed"))
        except Exception as exc:
            # Recorded here, since an exception left on a thread goes to stderr
            # and the row sits at `running` forever. The row and its audit say
            # that it failed and by what kind of fault; the traceback goes to
            # the log alone, since its text can carry anything the work held.
            logger.exception("jobs.failed job=%s kind=%s", job.pk, job.kind)
            kind = type(exc).__name__[:80]
            fault = unexpected(kind, job.pk)
            _fail(job, fault, Failure(message=fault[:400], kind=kind))


def _fail(job: Job, error: str, failure: Failure) -> None:
    ended = _end(job, "failed", timezone.now(), ok=False, facets=(failure,))
    _running(job.pk).update(
        state=Job.State.FAILED,
        error=error,
        finished_at=ended,
        heartbeat_at=ended,
    )


def _counts(result: dict) -> list[Counts]:
    """The work's own numbers, where it reported any in the shared shape.

    Read rather than required: a job that reports nothing countable is normal,
    and a count that was never measured is never invented, so anything absent
    stays absent.
    """
    counts = Counts(
        seen=result.get("seen"),
        created=result.get("created"),
        updated=result.get("updated"),
        deleted=result.get("deleted"),
        skipped=result.get("skipped"),
    )
    # A list because the answer is none or one, and a tuple whose length
    # carries meaning is a record, which this is not.
    return [counts] if counts.as_metadata() else []


# What a job's row is filed under in the audit log.
AUDIT_TYPE = "Background job"
# The one name the scheduler acts under, starting a job or running it.
SCHEDULER = "timer"


def _routine(job: Job) -> bool:
    """Whether nobody but the scheduler asked for ``job``."""

    return job.requested_by_id is None and job.actor == SCHEDULER


def _changed(counts: list[Counts], written: list[AuditLog]) -> bool:
    """Whether a job's work changed anything: a row ``written`` in its
    operation, or a count of records it made or changed. An ask for a reading
    changes nothing."""

    return any(row.object_type != read_request_type() for row in written) or any(
        (count.created or 0) + (count.updated or 0) + (count.deleted or 0) for count in counts
    )


def _requester(job: Job) -> OperationContext:
    """Whom ``job``'s rows are, wherever it runs or ends: whoever asked for it."""

    return OperationContext(
        interface=JOB_INTERFACE,
        actor=job.actor or CLI_ACTOR,
        operation=job.kind,
        person=lambda: job.requested_by,
    )


def _end(job: Job, said: str, ended, *, ok: bool = True, **outcome: Any) -> datetime:
    """Record how ``job`` ended, under its own operation: bound here too, since
    a job found lost, or one whose thread never started, ends outside its
    work's binding. Returns when its row says it ended, which the job's
    ``finished_at`` takes, so the two never disagree."""

    # Measured from the in-memory job's start: the row is not marked finished
    # until after this returns.
    seconds = (ended - job.started_at).total_seconds() if job.started_at else 0
    took = f" in {Span(ended - job.started_at)}" if seconds >= 1 else ""
    with own_operation(job, requester=_requester(job)):
        # The row names the job already, so the message is how it ended.
        row = work_ended(
            job, Outcome(message=f"{capfirst(said)}{took}", seconds=seconds, ok=ok, filed_under=AUDIT_TYPE, **outcome)
        )
    return row.created_at if row is not None else ended


# Work on a cadence whose last attempt failed is tried again this long after
# that attempt, rather than as soon as it ends.
RETRY = timedelta(hours=1)


# A kind of work done on a cadence: its interval, and when what it reads is owed, where that is stored.
type Cadence = tuple[str, timedelta, Callable[[], datetime | None] | None]


def due_times(work: Iterable[Cadence]) -> dict[str, datetime | None]:
    """When each kind of ``work``, about no one subject, next comes due: its
    interval after it last succeeded, at once when it never has, or when what
    it reads is owed, where that is stored; ``RETRY`` after an attempt that
    failed since, and None while it runs or nothing is owed."""

    cadences = tuple(work)
    jobs = Job.objects.filter(kind__in=[kind for kind, *_rest in cadences], request__subject="").values("kind")
    stood: dict[str, Any] = {
        row["kind"]: row
        for row in jobs.annotate(
            live=Count("pk", filter=Q(state__in=LIVE)),
            succeeded=Max("finished_at", filter=Q(state=Job.State.SUCCEEDED)),
            tried=Max("finished_at"),
        )
    }
    found: dict[str, datetime | None] = {}
    for kind, every, owed in cadences:
        last = stood.get(kind, {})
        if last.get("live"):
            found[kind] = None
            continue
        succeeded, tried = last.get("succeeded"), last.get("tried")
        at = owed() if owed else timezone.now() if succeeded is None else succeeded + every
        found[kind] = at if at is None or tried is None or tried == succeeded else max(at, tried + RETRY)
    return found


def reap(kind: str | None = None) -> int:
    """Mark jobs whose process stopped without finishing.

    Done before a job of the kind is recorded, which is when a stale one
    blocks, and as the rest lapse (``host_work.start_scheduled``); a page
    shows a stale job as stopped early without writing it (``Job.seen_state``).
    """
    live = Job.objects.filter(LAPSE.q(timezone.now())).select_related("requested_by")
    if kind:
        live = live.filter(kind=kind)
    lost = list(live)
    if not lost:
        return 0
    ended = timezone.now()
    # Audited like any other ending: nothing was watching when this died, so
    # this is the only record of it there will be.
    for job in lost:
        _end(
            job,
            "stopped early",
            ended,
            ok=False,
            detail={"last_said": job.note, "last_beat": iso(job.heartbeat_at)},
        )
    return Job.objects.filter(LAPSE.q(ended), pk__in=[job.pk for job in lost]).update(
        state=Job.State.LOST,
        error=LOST_ERROR,
        finished_at=ended,
    )
