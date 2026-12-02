"""What HQ read of itself once a release of it went live, kept by the release's
commit: the readings it is taken from are replaced on every read, and GitHub
keeps the release itself (``releases``).

Taken from readings HQ already holds, never from the host: its own
container's ``portainer.runtime`` record, its machine's ``host.unit``
records, and the ``host.rehearsal`` record of the image it runs, beside the
memory peak its own cgroup holds. While production's newest release is
live with no snapshot, a pass comes due for them once its container has run
``SETTLE`` (``settles_at``), and the first sweep after which the container's
and the units' are newer than the release's end, the container has run
``SETTLE``, and the rehearsal is the release's or was read since that moment
without it, writes the snapshot.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from django.conf import settings
from pydantic import BaseModel, ConfigDict

from hq.domains.control_plane.observations.host import (
    CONTROLLER_UNIT,
    DRIFT_UNIT,
    GLANCE_UNIT,
    REHEARSAL_KIND,
    UNIT_KIND,
    ComposedExtension,
    HostRehearsalRecord,
)
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND, RUNTIME_KIND
from hq.platform.core.models import ReleaseSnapshot

from . import deploy_outcomes
from .moments import moment
from .page_measures import bytes_per_row, page_bytes, page_queries
from .release_measures import (
    ANONYMOUS,
    CPU,
    MEMORY,
    PAGE_HTML,
    PAGES,
    PEAK,
    QUERIES,
    READY,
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
)
from .titled import Titled
lazy from . import hq_self
lazy from .facts import kept_by, stored_snapshots
lazy from .findings.unit import UnitState
lazy from .hq_context.release_part import release

# The operation a snapshot's audit row names, written as HQ.
TAKE = Titled("hq.release.snapshot", "Kept what HQ read of a release")
# The units whose last run a release keeps, each by the word a page names it by.
TIMED = {CONTROLLER_UNIT: "Controller", GLANCE_UNIT: "Glance", DRIFT_UNIT: "Drift check"}
# What a snapshot is taken from, which a pass reads once its release settles
# (``settles_at``).
READS = (UNIT_KIND, RUNTIME_KIND, CONTAINER_KIND, REHEARSAL_KIND)
# The measure a container's memory is, by how the controller counted it
# (``portainer.MEMORY_BASES``); any other count is its usage whole.
BASES = {"anon": ANONYMOUS, "usage less inactive file": WORKING_SET}
# The moment the rehearsal's memory is read at.
BEFORE_WALK = "before the walk"


class KeptRelease(BaseModel):
    """What a release keeps of itself: a header of what it was, and every
    figure taken of it, on each testbed (``release_measures``)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # When it went live, or a commit the Mac's report measured was made, and
    # its subject, so a release past what GitHub's reading holds keeps its place.
    went_live_at: datetime | None = None
    subject: str = ""
    # False for a release the Mac's report measured that never went live.
    deployed: bool = True
    # Every unit of HQ's that systemd held as failed once it went live.
    failed: tuple[str, ...] = ()
    extensions: tuple[ComposedExtension, ...] = ()
    # Why its rehearsal measured no page; empty where one did.
    pages_unread: str = ""
    measurements: tuple[Measurement, ...] = ()

    @property
    def testbeds(self) -> tuple[Testbed, ...]:
        return tuple(dict.fromkeys(each.testbed for each in self.measurements))

    def pages(self, testbed: Testbed) -> dict[str, dict[str, float]]:
        """Each page's figures on ``testbed``, by its path, then by measure."""

        found: dict[str, dict[str, float]] = {}
        for each in self.measurements:
            if each.testbed == testbed and each.of.per_page and each.subject:
                found.setdefault(each.subject, {})[each.measure] = each.value
        return found


def loaded(snapshot: ReleaseSnapshot) -> KeptRelease:
    """A stored snapshot, through its declared shape."""

    return KeptRelease.model_validate(snapshot.readings)


def keep(commit: str, taken: KeptRelease) -> ReleaseSnapshot:
    """Store what HQ read of the release ``commit``, once: a release already
    kept stays as it was first read. The caller binds who took it."""

    snapshot, _ = ReleaseSnapshot.objects.get_or_create(
        commit=commit, defaults={"readings": taken.model_dump(mode="json", exclude_defaults=True)}
    )
    return snapshot


@dataclass(frozen=True, slots=True)
class _Settling:
    """Production's newest live release with no snapshot kept, and what HQ
    holds of the container and the units it is taken from."""

    running: Any
    since: datetime | None
    runtime: Mapping[str, Any]
    units: Any
    read: datetime | None
    # Whether the container's and the units' readings are newer than the release.
    fresh: bool
    # When HQ's container has run ``SETTLE``; None where it does not run the release.
    settled_at: datetime | None


def _settling() -> _Settling | None:
    container = hq_self.own_container()
    running = release(container)
    production = running.production
    commit = str(production.get("sha") or "")
    if not commit or production.get("state") != "success" or not deploy_outcomes.went_live(production):
        return None
    if ReleaseSnapshot.objects.filter(commit=commit).exists():
        return None
    since = moment(production.get("ended_at")) or moment(production.get("created_at"))
    units = next(iter(stored_snapshots().get(UNIT_KIND, ())), None)
    runtime = (container.runtime or {}) if container is not None else {}
    started, read = moment(runtime.get("started_at")), moment(runtime.get("usage_read_at"))
    read_after = (read, units.observed_at if units is not None else None)
    return _Settling(
        running=running,
        since=since,
        runtime=runtime,
        units=units,
        read=read,
        fresh=since is not None and all(at is not None and at > since for at in read_after),
        settled_at=started + SETTLE if started is not None and running.runs_deployed else None,
    )


def settles_at() -> datetime | None:
    """When a pass reads ``READS`` for production's newest live release with
    no snapshot kept: once its container has run ``SETTLE``, or the release's
    end while a container read older than the release still names the image
    before it; None while none waits."""

    settling = _settling()
    if settling is None:
        return None
    return settling.settled_at if settling.fresh else settling.since


def settle() -> ReleaseSnapshot | None:
    """Keep production's newest release's readings once HQ holds ones newer
    than the release, taken once its container ran ``SETTLE``, when it is
    live, runs here and has none kept; the snapshot kept, or None."""

    settling = _settling()
    if settling is None or not settling.fresh or settling.settled_at is None or settling.read is None:
        return None
    # Every release's figures at one uptime, so two compare like with like.
    if settling.read < settling.settled_at:
        return None
    rehearsal = _rehearsal(settling.running.revision, settling.settled_at)
    if rehearsal is None:
        return None
    states = [row for row in UnitState.rows(settling.units) if row.unit]
    record = rehearsal if isinstance(rehearsal, HostRehearsalRecord) else None
    up = settling.read - settling.settled_at + SETTLE
    return keep(
        settling.running.deployed,
        KeptRelease(
            went_live_at=settling.since,
            subject=str(settling.running.production.get("subject") or ""),
            failed=tuple(sorted(str(state.unit) for state in states if state.failed and not state.foreign)),
            extensions=record.extensions if record else (),
            pages_unread=record.reason if record else str(rehearsal),
            measurements=(*(rehearsed(record) if record else ()), *_production(settling.runtime, up, states)),
        ),
    )


def own_peak() -> int | None:
    """The bytes HQ's own cgroup held at most since its container started
    (memory.peak), or None where this process has no cgroup v2 of its own."""

    try:
        return int((Path(settings.SEVERINO_CGROUP_DIR) / "memory.peak").read_text().strip())
    except OSError, ValueError:
        return None


def _rehearsal(revision: str, asked_at: datetime) -> HostRehearsalRecord | str | None:
    """The rehearsal's record of the image stamped ``revision``, which a
    release promoted from its pull request stamps with that head rather than
    the commit deployed; else, once a read due at ``asked_at`` came back
    without it, why its pages were not read; else None, to wait for it."""

    if (found := kept_by(REHEARSAL_KIND, "revision", HostRehearsalRecord).get(revision)) is not None:
        return found
    stored = next(iter(stored_snapshots().get(REHEARSAL_KIND, ())), None)
    if stored is None or stored.read_at <= asked_at:
        return None
    return f"rehearsal not read: {stored.error}" if stored.error else "no rehearsal of this release read"


def rehearsed(rehearsal: HostRehearsalRecord) -> tuple[Measurement, ...]:
    """What a release's rehearsal on production's copy measured: each page
    the walk drew, and its web container's memory and time to ready."""

    def taken(measure: Measure, value: float | None, subject: str = "") -> tuple[Measurement, ...]:
        if value is None:
            return ()
        return (Measurement(measure=measure.name, subject=subject, value=value, testbed=Testbed.REHEARSAL),)

    pages = [page.model_dump() for page in rehearsal.pages]
    ready = rehearsal.ready_ms
    return (
        *(
            figure
            for page in pages
            for measure, value in (
                (QUERIES, page_queries(page)),
                (REPEATED, page["repeated_queries"]),
                (ROWS, page["rows"]),
                (PAGE_HTML, page_bytes(page)),
                (ROW_HTML, bytes_per_row(page)),
                (STATUS, page["status"]),
            )
            for figure in taken(measure, value, page["page"])
        ),
        *taken(PAGES, len(pages) or None),
        *taken(MEMORY, rehearsal.memory_before, BEFORE_WALK),
        *taken(PEAK, rehearsal.memory_peak),
        *taken(READY, ready / 1000 if ready else None),
    )


def _production(runtime: Mapping[str, Any], up: timedelta, states: list[Any]) -> tuple[Measurement, ...]:
    """What HQ read of its own container, up for ``up``, and of its timed
    units once the release went live: its memory, counted as its basis says,
    its peak, its CPU since it started, and how long each timed unit's last
    run took."""

    def taken(measure: Measure, value: float | None, subject: str = "") -> tuple[Measurement, ...]:
        if value is None:
            return ()
        return (Measurement(measure=measure.name, subject=subject, value=value, testbed=Testbed.PRODUCTION),)

    cpu = runtime.get("cpu_time")
    return (
        *taken(BASES.get(str(runtime.get("memory_usage_basis") or ""), MEMORY), runtime.get("memory_usage") or None),
        *taken(PEAK, own_peak()),
        *taken(CPU, round(cpu / (up.total_seconds() * 1e9), 4) if cpu else None),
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
