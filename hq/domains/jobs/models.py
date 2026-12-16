"""Work too slow for a request, and honest about where it has got to.

A job is a row: created before the work starts, updated while it runs, and
outliving it either way, so a page can ask "and now?" cheaply, a process killed
mid-run leaves evidence, and a lock stops the same job starting twice. `kind`
is a string the caller chooses and this app never interprets, so an extension
owns the work while the host owns the running of it.
"""

import uuid
from datetime import timedelta
from typing import override

from django.conf import settings
from django.db import models
from django.utils import timezone

from hq.platform.application.tone import UNDER_WAY, Tone, TonedChoices
from hq.platform.core.attribution import queued_chain
from hq.platform.core.lapses import Lapse
from hq.platform.core.rules import Rule, one_of
lazy from hq.platform.application import asks

# How long a running job may go without a heartbeat before it is presumed
# dead. Generous: a slow step that reports nothing for two minutes is working,
# and declaring it dead is worse than waiting.
HEARTBEAT_GRACE = timedelta(minutes=5)

# What a job whose process stopped says went wrong.
LOST_ERROR = "HQ stopped before it finished."


class JobState(TonedChoices):
    """A job's state, in the words and the tone every page says it in, the
    same for a job and an automation run."""

    QUEUED = "queued", Tone.NEUTRAL, "Waiting"
    RUNNING = "running", UNDER_WAY, "Running"
    SUCCEEDED = "succeeded", Tone.GOOD, "Done"
    FAILED = "failed", Tone.SERIOUS, "Failed"
    # Distinct from FAILED: a vanished process is a restart to retry,
    # a raised exception is a fault to read in the log.
    LOST = "lost", Tone.ATTENTION, "Stopped early"
    # Distinct from LOST: called off on purpose, by a person or by HQ for a
    # reason its run says, so nothing is left to retry.
    CANCELLED = "cancelled", Tone.NEUTRAL, "Cancelled"

    @property
    def stands(self) -> str:
        """How work in this state stands for a control that follows it (``asks.Standing``)."""

        live_or_done = {JobState.QUEUED: asks.QUEUED, JobState.RUNNING: asks.RUNNING, JobState.SUCCEEDED: asks.DONE}
        return live_or_done.get(self, asks.FAILED)


# What HQ answers a unit that asked for the host's own work
# (``outbound_work.run_for_host``): how the job ended, or that one of its kind
# was already running. The bridge contract carries them as ``JobState``.
ANSWERED_STATES = (JobState.SUCCEEDED, JobState.FAILED, JobState.LOST, JobState.RUNNING)

# The states of a job still under way, which one job of a kind holds at a time.
LIVE = (JobState.QUEUED, JobState.RUNNING)


# A live job nothing has heard from for too long has stopped early: running
# with no heartbeat since, or queued and never started (the process that
# recorded it stopped before its thread ran).
LAPSE = Lapse(
    (
        (JobState.RUNNING, "heartbeat_at", HEARTBEAT_GRACE),
        (JobState.QUEUED, "created_at", HEARTBEAT_GRACE),
    )
)


class Job(models.Model):
    """One piece of work that outlives the request that asked for it."""

    # Declared above the model so a rule in ``Meta`` can name its values.
    State = JobState

    id = models.UUIDField("ID", primary_key=True, default=uuid.uuid7, editable=False)
    # Namespaced by convention ("<extension>.<work>") so the list stays
    # readable with several extensions running work.
    kind = models.CharField(max_length=64)
    label = models.CharField(max_length=200)
    state = models.CharField(max_length=16, choices=State, default=State.QUEUED, db_index=True)
    # 0 to 100 (``job_percent_at_most_100``), or null where the work cannot
    # say: better than a number that stops moving.
    percent = models.PositiveSmallIntegerField(null=True, blank=True)
    note = models.CharField(max_length=200, blank=True)
    actor = models.CharField(max_length=160, blank=True)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="jobs",
    )
    # What the caller passed in and what the work produced. Both opaque here.
    request = models.JSONField(default=dict, blank=True)
    result = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    # Touched by every progress report. Not `auto_now`, which any unrelated
    # write would also move: this has to stop when the process stops.
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    # The chain it was asked for in, which its rows continue (``attribution.own_operation``).
    traceparent = queued_chain()

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            # The latest of a kind, and a list newest first, read by index.
            models.Index(fields=("kind", "created_at")),
            models.Index(fields=("created_at", "id")),
        ]
        constraints = [
            # One live job per kind, enforced by the database rather than by
            # checking first, which lets two through on a double-click.
            models.UniqueConstraint(
                fields=("kind",),
                condition=models.Q(state__in=("queued", "running")),
                name="one_live_job_per_kind",
            ),
            Rule(
                condition=models.Q(percent__isnull=True) | models.Q(percent__lte=100),
                name="job_percent_at_most_100",
                violation_error_message="Progress is 0 to 100.",
                field="percent",
            ),
            one_of("state", JobState, "job_state_is_declared"),
        ]

    @override
    def __str__(self):
        # What the job is, never its state: a row that names it outlives the state.
        return self.label or self.kind

    @property
    def is_live(self) -> bool:
        return self.state in LIVE

    @property
    def is_stale(self) -> bool:
        """Live, but nothing has been heard from it for too long (``LAPSE``)."""
        return LAPSE.holds(self, timezone.now())

    @property
    def seen_state(self) -> str:
        """The state a page shows: a live job nothing has heard from for too
        long has stopped early, whether or not the sweep has marked it yet."""
        return self.State.LOST if self.is_stale else self.state

    @property
    def seen_state_display(self) -> str:
        return self.State(self.seen_state).label

    @property
    def seen_error(self) -> str:
        return LOST_ERROR if self.is_stale else self.error

    @property
    def duration_seconds(self) -> float | None:
        if self.started_at is None:
            return None
        end = self.finished_at or self.heartbeat_at or timezone.now()
        return (end - self.started_at).total_seconds()


def latest(kind: str, *, state: JobState | None = None) -> Job | None:
    """The newest job of ``kind``, in ``state`` where one is named, or None."""

    jobs = Job.objects.filter(kind=kind)
    return (jobs if state is None else jobs.filter(state=state)).first()


def live(kind: str) -> Job | None:
    """The job of ``kind`` queued or running, or None: the database holds one at most."""

    return Job.objects.filter(kind=kind, state__in=LIVE).first()
