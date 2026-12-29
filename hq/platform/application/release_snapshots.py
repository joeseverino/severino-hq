"""What HQ keeps of a release, by its commit: each of its deployments once it
ended, as the GitHub reading held it, and what HQ read of itself once it went
live. The readings both are taken from are replaced on every read.

What HQ read of itself is taken from readings it already holds, never from the
host: the ``host.rehearsal`` record of the image it runs, once that rehearsal
ended, which the host holds until another release runs, so it is kept at the
release's end (``settles_at``); then, once the container has run ``SETTLE``
and its and the units' readings are newer than the release, its own
container's ``portainer.runtime`` record, its machine's ``host.unit`` records
and its own cgroup's memory peak.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.utils.text import get_text_list
from pydantic import BaseModel, ConfigDict, TypeAdapter

from hq.domains.control_plane.observations.github import Deployment
from hq.domains.control_plane.observations.host import (
    CONTROLLER_UNIT,
    DRIFT_UNIT,
    GLANCE_UNIT,
    REHEARSAL_KIND,
    REHEARSAL_RUNNING,
    UNIT_KIND,
    ComposedExtension,
    HostRehearsalRecord,
)
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND, RUNTIME_KIND
from hq.platform.core.audit import SNAPSHOT_AUDIT_TYPE, record_event
from hq.platform.core.duties import earliest
from hq.platform.core.models import AuditLog, ReleaseSnapshot

from .deploy_outcomes import PRODUCTION
from .derivations import derivation
from .labels import short_commit
from .moments import moment
from .page_measures import bytes_per_row, page_bytes, page_queries
from .release_measures import (
    ANONYMOUS,
    CPU,
    FILE_CACHE,
    MEMORY,
    PAGE_HTML,
    PAGES,
    PASS_CPU,
    PASSES,
    PEAK,
    QUERIES,
    READY,
    READY_CPU,
    REPEATED,
    ROW_HTML,
    ROWS,
    SETTLE,
    STATUS,
    UNIT_RUN,
    WORKING_SET,
    Measure,
    Measurement,
    Testbed,
    totals,
)
from .titled import Titled
lazy from . import hq_self, passes
lazy from .facts import kept_by, stored_snapshot
lazy from .findings.unit import UnitState
lazy from .hq_context.release_part import release, repository

if TYPE_CHECKING:
    from hq.domains.control_plane.observations.portainer import RuntimeRecord

# The operation a snapshot's audit row names, written as HQ.
TAKE = Titled("hq.release.snapshot", "Saved a release snapshot")
# The units whose last run a release keeps, each by the word a page names it by.
TIMED = {CONTROLLER_UNIT: "Controller", GLANCE_UNIT: "Glance", DRIFT_UNIT: "Drift check"}
# What a snapshot is taken from, which a pass reads once its release settles
# (``settles_at``).
READS = (UNIT_KIND, RUNTIME_KIND, CONTAINER_KIND, REHEARSAL_KIND)
# The measure a container's memory is, by how the controller counted it
# (``portainer.MEMORY_BASES``); any other count is its usage whole.
BASES = {"anon": ANONYMOUS, "usage less inactive file": WORKING_SET}


class KeptRelease(BaseModel):
    """What a release keeps of itself: a header of what it was, and every
    figure taken of it, on each testbed (``release_measures``)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # When the deployment it was read of went live, which tells a commit's
    # newest deployment from the one before it (``_settling``).
    went_live_at: datetime | None = None
    # Every unit of HQ's that systemd held as failed once it went live.
    failed: tuple[str, ...] = ()
    extensions: tuple[ComposedExtension, ...] = ()
    # Why its rehearsal measured no page; empty where one did.
    pages_unread: str = ""
    # Each page that never settled in its rehearsal, by its path: the derivation that kept running and
    # what moved it. A column of its own, which a release that knows no such field passes over.
    unsettled: dict[str, tuple[str, str]] = {}
    measurements: tuple[Measurement, ...] = ()

    @property
    def read_live(self) -> bool:
        """Whether production's own figures were kept, its failed units among them."""

        return any(each.testbed == Testbed.PRODUCTION for each in self.measurements)


def loaded(snapshot: ReleaseSnapshot) -> KeptRelease:
    """A stored snapshot, through its declared shape."""

    return KeptRelease.model_validate({**snapshot.readings, "unsettled": unsettled(snapshot)})


_UNSETTLED = TypeAdapter(dict[str, tuple[str, str]])


def unsettled(snapshot: ReleaseSnapshot) -> dict[str, tuple[str, str]]:
    """What kept each page of a stored snapshot's rehearsal from settling, through its declared shape."""

    return _UNSETTLED.validate_python(snapshot.unsettled)


@dataclass(frozen=True, slots=True)
class ReleaseReading:
    """What a kept release is read for, in plain values, which a cache hands
    back for a fraction of what loading its every figure costs."""

    # Whether HQ's own rehearsal measured it.
    rehearsed: bool
    read_live: bool
    failed: tuple[str, ...]
    # Each extension's id and version.
    extensions: tuple[tuple[str, str], ...]
    pages_unread: str
    # Its figures whole (``release_measures.totals``).
    totals: dict[tuple[Testbed, str, str], float]
    # Each page's figures in its rehearsal, by its path, then by measure.
    pages: dict[str, dict[str, float]]
    unsettled: dict[str, tuple[str, str]]


def _reading(kept: KeptRelease) -> ReleaseReading:
    pages: dict[str, dict[str, float]] = {}
    rehearsed = [each for each in kept.measurements if each.testbed == Testbed.REHEARSAL]
    for each in rehearsed:
        if each.of.per_page and each.subject:
            pages.setdefault(each.subject, {})[each.measure] = each.value
    whole = totals(kept.measurements)
    for measure in (QUERIES, REPEATED) if kept.unsettled else ():
        # A sum short of a page is no figure of the release.
        whole.pop((Testbed.REHEARSAL, measure.name, ""), None)
    return ReleaseReading(
        rehearsed=bool(rehearsed),
        read_live=kept.read_live,
        failed=kept.failed,
        extensions=tuple((each.id, each.version) for each in kept.extensions),
        pages_unread=kept.pages_unread,
        totals=whole,
        pages=pages,
        unsettled=kept.unsettled,
    )


def readings_of(*commits: str) -> dict[str, ReleaseReading]:
    """What HQ read of itself on each of ``commits`` it kept readings of."""

    rows = ReleaseSnapshot.objects.filter(commit__in=commits).exclude(readings={}).defer("deployments")
    return {row.commit: _reading(loaded(row)) for row in rows}


@derivation("releases.readings", reads=("core.ReleaseSnapshot",))
def charted(*commits: str) -> dict[str, ReleaseReading]:
    """``readings_of`` the releases a chart draws, the same ones on every page until the next."""

    return readings_of(*commits)


_DEPLOYMENTS = TypeAdapter(tuple[Deployment, ...])


def deployments(snapshot: ReleaseSnapshot) -> tuple[Deployment, ...]:
    """The ended deployments a stored snapshot keeps, newest first, through their declared shape."""

    return _DEPLOYMENTS.validate_python(snapshot.deployments)


def past(kept: Iterable[Deployment], read: Iterable[Deployment]) -> tuple[Deployment, ...]:
    """Each of ``kept`` from before every one ``read``, newest first: what
    GitHub's page, the newest deployments there are, no longer holds."""

    oldest = earliest(*(item.created_at for item in read))
    dated = [(at, item) for item in kept if (at := item.created_at) is not None and (oldest is None or at < oldest)]
    return tuple(item for _, item in sorted(dated, key=itemgetter(0), reverse=True))


def keep(commit: str, taken: KeptRelease | None = None, ended: Sequence[Deployment] = ()) -> ReleaseSnapshot:
    """Store what HQ read of the release ``commit``, its ``ended``
    deployments, or both, each leaving the other as it stands. The caller
    binds who took it."""

    given: dict[str, Any] = {}
    if taken is not None:
        given["readings"] = taken.model_dump(mode="json", exclude_defaults=True)
        given["unsettled"] = given["readings"].pop("unsettled", {})
    if ended:
        given["deployments"] = [item.model_dump(mode="json", exclude_defaults=True) for item in ended]
    figures = "" if taken is None else "production figures" if taken.read_live else "rehearsal figures"
    kept = get_text_list([each for each in (figures, "deployments" if ended else "") if each], "and")
    snapshot, _ = ReleaseSnapshot.objects.update_or_create(commit=commit, defaults=given)
    record_event(
        action=AuditLog.Action.OBSERVED,
        type_label=SNAPSHOT_AUDIT_TYPE,
        message=f"Kept release {short_commit(commit)}'s {kept}",
        obj=snapshot,
    )
    return snapshot


def _keep_ended() -> None:
    """Keep each of production's deployments the GitHub reading holds as
    ended, one that never went live included, beside those of its commit
    from before it. The same reading kept again writes nothing."""

    found = repository(hq_self.own_container())
    ended: dict[str, list[Deployment]] = {}
    # As read: what an event told since is laid over them until the next read says it whole.
    for item in found.record.deployments if found is not None else ():
        if item.environment == PRODUCTION and item.ended and item.created_at is not None:
            ended.setdefault(item.sha, []).append(item)
    held = ReleaseSnapshot.objects.in_bulk(ended)
    for commit, read in ended.items():
        kept = deployments(held[commit]) if commit in held else ()
        now = (*read, *past(kept, read))
        if now != kept:
            keep(commit, ended=now)


@dataclass(frozen=True, slots=True)
class _Settling:
    """Production's newest live release with no production figures kept, what
    HQ kept of it so far, and what HQ holds of the container and the units
    production's figures are taken from."""

    running: Any
    # Production's deployment of it.
    deployment: Deployment
    since: datetime
    kept: KeptRelease | None
    runtime: RuntimeRecord | None
    units: Any
    read: datetime | None
    # Whether the container's and the units' readings are newer than the release.
    fresh: bool
    # When HQ's container has run ``SETTLE``; None while it is not read, or does not run the release.
    settled_at: datetime | None


def _settling() -> _Settling | None:
    container = hq_self.own_container()
    running = release(container)
    production = running.repository.running if running.repository is not None else None
    if production is None:
        return None
    commit = production.sha
    since = production.ended_at or production.created_at
    # When it went live is the read's to say, which an event may put moments
    # apart, and the event that ended it asked for that read.
    if not commit or since is None or production.told:
        return None
    snapshot = ReleaseSnapshot.objects.filter(commit=commit).first()
    kept = loaded(snapshot) if snapshot is not None else None
    # A commit deployed again is one release, its newest deployment: what was
    # kept of an earlier one is taken again.
    if kept is not None and kept.went_live_at != since:
        kept = None
    if kept is not None and kept.read_live:
        return None
    units = stored_snapshot(UNIT_KIND)
    runtime = container.runtime if container is not None else None
    read = runtime.usage_read_at if runtime else None
    read_after = (read, units.observed_at if units is not None else None)
    return _Settling(
        running=running,
        deployment=production,
        since=since,
        kept=kept,
        runtime=runtime,
        units=units,
        read=read,
        fresh=all(at is not None and at > since for at in read_after),
        settled_at=running.started + SETTLE if running.started is not None and running.runs_deployed else None,
    )


def settles_at() -> datetime | None:
    """When a pass reads ``READS`` for production's newest live release with
    no production figures kept: its end, for its rehearsal's record and the
    container read that names its image, then once its container has run
    ``SETTLE``; None while none waits, or its container is not read."""

    settling = _settling()
    if settling is None:
        return None
    return settling.since if settling.kept is None else settling.settled_at


def settle() -> ReleaseSnapshot | None:
    """Keep each deployment that ended, before GitHub's page drops it, then
    what HQ holds of production's newest release, live and run here:
    its rehearsal's figures once HQ holds its rehearsal's record, which the
    host holds until another release runs, whatever else can be read, and
    production's beside them once its container has run ``SETTLE``; the
    snapshot kept, or None."""

    _keep_ended()
    settling = _settling()
    if settling is None or not settling.running.runs_deployed:
        return None
    kept, settled_at = settling.kept, settling.settled_at
    if kept is None:
        if (rehearsal := _rehearsal(settling.deployment.image, settling.since)) is None:
            return None
        kept = rehearsal.model_copy(update={"went_live_at": settling.since})
    # Production's figures at one uptime, so two releases' compare like with like.
    if settling.fresh and settling.runtime and settling.read and settled_at and settling.read >= settled_at:
        states = [row for row in UnitState.rows(settling.units) if row.unit]
        up = settling.read - settled_at + SETTLE
        failed = tuple(sorted(str(state.unit) for state in states if state.failed and not state.foreign))
        measurements = (*kept.measurements, *_production(settling.runtime, up, states))
        kept = kept.model_copy(update={"failed": failed, "measurements": measurements})
    elif settling.kept is not None:
        return None
    return keep(settling.running.deployed, kept)


def own_peak() -> int | None:
    """The bytes HQ's own cgroup held at most since its container started
    (memory.peak), or None where this process has no cgroup v2 of its own."""

    try:
        return int((Path(settings.SEVERINO_CGROUP_DIR) / "memory.peak").read_text().strip())
    except OSError, ValueError:
        return None


def _rehearsal(image: str, asked_at: datetime) -> KeptRelease | None:
    """What a release keeps of the rehearsal of ``image``, the one place a
    stored record becomes a kept half: its figures once it ended, and why it
    measured no page where it did not; else, once a read since ``asked_at``
    came back without it, why; else None, to wait for it."""

    found = kept_by(HostRehearsalRecord, "image").get(image) if image else None
    if found is not None:
        if found.result == REHEARSAL_RUNNING:
            return None
        return rehearsed(found)
    stored = stored_snapshot(REHEARSAL_KIND)
    if stored is None or stored.read_at <= asked_at:
        return None
    unread = f"rehearsal not read: {stored.error}" if stored.error else "no rehearsal of this release read"
    return KeptRelease(pages_unread=unread)


def _unwalked(rehearsal: HostRehearsalRecord) -> str:
    """Why an ended rehearsal measured no page: its walk's reason, else the
    check it failed before the walk; empty where it measured them."""

    if rehearsal.pages:
        return ""
    if rehearsal.reason:
        return rehearsal.reason
    failed = next((check.name for check in rehearsal.checks if not check.held), None)
    return f"rehearsal failed its {failed} check" if failed else "rehearsal walked no page"


def rehearsed(rehearsal: HostRehearsalRecord) -> KeptRelease:
    """What a release keeps of its ended rehearsal: every figure but the
    queries of a page that never settled, and what kept that page from it."""

    return KeptRelease(
        extensions=rehearsal.extensions,
        pages_unread=_unwalked(rehearsal),
        unsettled={page.page: (page.unsettled, page.moved) for page in rehearsal.pages if page.unsettled},
        measurements=_measured(rehearsal),
    )


def _measured(rehearsal: HostRehearsalRecord) -> tuple[Measurement, ...]:
    """What a release's rehearsal on production's copy measured: each page
    the walk drew, and its web container's memory, and its time and CPU to ready."""

    def taken(measure: Measure, value: float | None, subject: str = "") -> tuple[Measurement, ...]:
        if value is None:
            return ()
        return (Measurement(measure=measure.name, subject=subject, value=value, testbed=Testbed.REHEARSAL),)

    pages = [page.model_dump() for page in rehearsal.pages]
    ready, cpu = rehearsal.ready_ms, rehearsal.ready_cpu_us
    return (
        *(
            figure
            for page in pages
            for measure, value in (
                (QUERIES, None if page["unsettled"] else page_queries(page)),
                (REPEATED, None if page["unsettled"] else page["repeated_queries"]),
                (ROWS, page["rows"]),
                (PAGE_HTML, page_bytes(page)),
                (ROW_HTML, bytes_per_row(page)),
                (STATUS, page["status"]),
            )
            for figure in taken(measure, value, page["page"])
        ),
        *taken(PAGES, len(pages) or None),
        *taken(ANONYMOUS, rehearsal.memory_anon),
        *taken(FILE_CACHE, rehearsal.memory_file),
        *taken(PEAK, rehearsal.memory_peak),
        *taken(READY, ready / 1000 if ready else None),
        *taken(READY_CPU, cpu / 1_000_000 if cpu else None),
    )


def _production(runtime: RuntimeRecord, up: timedelta, states: list[Any]) -> tuple[Measurement, ...]:
    """What HQ read of its own container, up for ``up``, and of its timed
    units once the release went live: its memory, counted as its basis says,
    its peak, its CPU since it started, what the keeper's passes of its last
    hour cost (``passes``), and how long each timed unit's last run took."""

    def taken(measure: Measure, value: float | None, subject: str = "") -> tuple[Measurement, ...]:
        if value is None:
            return ()
        return (Measurement(measure=measure.name, subject=subject, value=value, testbed=Testbed.PRODUCTION),)

    cpu = runtime.cpu_time
    ran, _over = passes.PASSES.last_hour()
    return (
        *taken(BASES.get(runtime.memory_usage_basis, MEMORY), runtime.memory_usage or None),
        *taken(PEAK, own_peak()),
        *taken(CPU, round(cpu / (up.total_seconds() * 1e9), 4) if cpu else None),
        *taken(PASS_CPU, round(ran.cpu / ran.passes, 4) if ran.passes else None),
        *taken(PASSES, ran.passes or None),
        *(
            figure
            for state in states
            if state.unit in TIMED and state.rests
            for figure in taken(UNIT_RUN, _took(state.started_at, state.ended_at), str(state.unit))
        ),
    )


def _took(started_at: str, ended_at: str) -> float | None:
    started, ended = moment(started_at), moment(ended_at)
    return (ended - started).total_seconds() if started is not None and ended is not None else None
