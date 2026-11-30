"""HQ's releases to production, as many as the GitHub reading keeps, and what
each page cost in each one's rehearsal: the release production runs, as the
controller last read it, and every one before it, as its snapshot kept them.

Each release moves what its own row says and keeps what the releases before
it moved, so each draws one verdict beside the one before: worse, better,
nothing moved, never deployed, live with a check failed, and a commit
deployed again.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.utils import timezone

from hq.domains.control_plane.observations.host import DRIFT_UNIT, REHEARSAL_KIND, RehearsedPage
from hq.platform.core.page_costs import listed_pages
lazy from hq.platform.application.release_reports import ImportedReport, MacRun
lazy from hq.platform.application.release_snapshots import ReleaseReadings, UnitRun

from .names import HQ_REVISION, hexed
from .sweep import store

# What a release can change about a page: a query per row more, heavier rows,
# a lighter page, and fewer queries once.
QUERIES, ROWS, LIGHTER, FEWER = "queries", "rows", "lighter", "fewer"


@dataclass(frozen=True, slots=True)
class Release:
    """One deployment to production, newest first in ``RELEASES``."""

    name: str
    subject: str
    pull: int | None
    # How many days ago its deploy ended, and how.
    days: float
    outcome: str = "live"
    # What HQ read of itself once it went live; the newest's is the
    # container's own reading.
    memory_mb: int = 72
    failed: tuple[str, ...] = ()
    # Each page it changed, by its place in the listed pages, and how.
    changes: tuple[tuple[int, str], ...] = ()
    # The release whose commit it deployed again, by its name.
    again: str = ""

    @property
    def sha(self) -> str:
        return HQ_REVISION if self.name == "running" else hexed("release", self.again or self.name, length=40)

    @property
    def went_live(self) -> bool:
        return self.outcome in {"live", "live-check-failed"}


RELEASES = (
    Release(
        "running",
        "Show what changed in each release",
        286,
        1.2,
        "live-check-failed",
        changes=((1, QUERIES), (2, ROWS), (3, LIGHTER)),
    ),
    Release("undeployed", "Draw the dashboard's tiles from one part", 284, 3.4, "not-deployed"),
    Release(
        "previous",
        "Cut the map query to one join",
        281,
        5.7,
        memory_mb=70,
        failed=(DRIFT_UNIT,),
        changes=((5, LIGHTER),),
    ),
    # Its commit's first deploy, which nobody approved: the one above retried it.
    Release("held", "Cut the map query to one join", 281, 5.8, "not-approved", again="previous"),
    # The release before it deployed again: a release is never compared with itself.
    Release("redeploy", "Name each container's network", 277, 8.1, again="networks"),
    Release("networks", "Name each container's network", 277, 9.3),
    Release("filters", "Keep the audit log's filters in the address", 274, 12.8, memory_mb=74, changes=((6, QUERIES),)),
    Release("tailnet", "Keep the tailnet policy between reads", 270, 16.6, memory_mb=73, changes=((8, FEWER),)),
    Release("index", "Drop the unused search index", None, 21.4),
    Release("issuers", "Show each certificate's issuer", 259, 25.9, memory_mb=85, changes=((7, ROWS),)),
    Release("registrars", "Group the domain list by registrar", 255, 30.7, memory_mb=83),
)
RUNNING = RELEASES[0]
# Releases older than any the GitHub reading keeps, newest first, each
# known by the Mac's report of it alone, which names it by 12 characters.
MEASURED_ON_THE_MAC = (
    Release("imported", "Measure each page on the Mac", 248, 33.3),
    Release("mac-cache", "Cache the navigation per person", 246, 35.6),
    Release("mac-forms", "Draw every form from its command", 243, 38.2),
    Release("mac-search", "Rank search by recency", 240, 41.4),
    Release("mac-start", "Start HQ without the extensions", 236, 44.1),
)
IMPORTED = MEASURED_ON_THE_MAC[0]
IMPORTED_SHA = "0123456789ab" + hexed("release", IMPORTED.name, length=28)


def mac_sha(release: Release) -> str:
    return IMPORTED_SHA if release is IMPORTED else hexed("release", release.name, length=40)


# What the image of each release composed.
EXTENSIONS = ({"id": "example.alpha", "version": "1.4.0"},)


def _drawn(page: str, changes: frozenset[str]) -> dict:
    """A page's costs, the same for every release but for the ``changes`` the
    releases up to it made."""

    if page == "/":
        # The dashboard's address redirects, drawing nothing of its own.
        return dict.fromkeys(("queries", "repeated_queries", "rows", "html_bytes", "row_html_bytes"), 0) | {
            "page": page,
            "status": 302,
            "queries": 3,
        }
    seed = int(hexed("page", page, length=8), 16)
    rows = 5 + seed % 35
    row_bytes = rows * (300 + seed % 500) + (rows * 120 if ROWS in changes else 0)
    more = rows if QUERIES in changes else 0
    return {
        "page": page,
        "status": 200,
        "queries": 8 + seed % 30 + more - (3 if FEWER in changes else 0),
        "repeated_queries": seed % 5 + more,
        "rows": rows,
        "html_bytes": 30_000 + seed % 40_000 + row_bytes - (15_000 if LIGHTER in changes else 0),
        "row_html_bytes": row_bytes,
    }


def pages(release: Release) -> tuple[RehearsedPage, ...]:
    """Each page as ``release``'s rehearsal drew it: every change it and the
    live releases before it made. Only the running one draws the last page."""

    at = RELEASES.index(release)
    made = [
        (place, change)
        for earlier in RELEASES[at:]
        if earlier.went_live or earlier is release
        for place, change in earlier.changes
    ]
    listed = listed_pages() if release is RUNNING else listed_pages()[:-1]
    return tuple(
        RehearsedPage.model_validate(_drawn(page, frozenset(change for place, change in made if place == index)))
        for index, page in enumerate(listed)
    )


def walked() -> None:
    """The rehearsal of the release production runs, as the controller read
    it, before the sweep that keeps the release's snapshot."""

    store(
        REHEARSAL_KIND,
        {
            "revision": RUNNING.sha,
            "pages": [page.model_dump() for page in pages(RUNNING)],
            "extensions": list(EXTENSIONS),
            **held(RUNNING),
        },
    )


def held(release: Release) -> dict[str, int]:
    """Its rehearsal's web container: the bytes it held before the walk and
    at most, and milliseconds from its start to ready."""

    at = RELEASES.index(release)
    return {
        "memory_before": (release.memory_mb + 30) * 1_048_576,
        "memory_peak": (release.memory_mb + 52 + at % 3 * 4) * 1_048_576,
        "ready_ms": 2_400 + at % 4 * 150,
    }


def reported(at: int) -> tuple[str, ReleaseReadings]:
    """The ``at``th of ``MEASURED_ON_THE_MAC`` by its commit, as the Mac's report
    of it was imported, each a few queries more than the release before it."""

    release = MEASURED_ON_THE_MAC[at]
    before = MEASURED_ON_THE_MAC[at + 1] if at + 1 < len(MEASURED_ON_THE_MAC) else None
    short, base = mac_sha(release)[:12], mac_sha(before)[:12] if before else "ba9876543210"
    queries = 480 - 4 * at

    def run(page_queries: int, row_queries: int, idle_mb: float, html_kb: float) -> MacRun:
        return MacRun(
            pages=43,
            memory_idle=round(idle_mb * 1_048_576),
            queries=page_queries + row_queries,
            repeated_queries=row_queries,
            html_bytes=round(html_kb * 1024),
        )

    report = ImportedReport(
        release=short,
        base=base,
        pull=release.pull,
        mac=run(queries, 79, 87.1, 3547.7),
        mac_base=run(queries - 4, 78, 87.2, 3506.0),
        memory=round(150.8 * 1_048_576),
        memory_peak=round(164.6 * 1_048_576),
        cpu_time=15_700_000_000,
        uptime=8.1 * 60,
        drift_said="The host is its release",
        markdown=f"""# Release {short}

release {short} beside {base}: 1 of 43 pages moved past their spread (/design/); every reading taken

| measure | {base} | {short} | moved |
| --- | --- | --- | --- |
| page q, every page summed | {queries - 4} | {queries} | +4 |
| row q, every page summed | 78 | 79 | +1 |
""",
    )
    return mac_sha(release), ReleaseReadings(
        went_live_at=timezone.now() - ended(release),
        subject=release.subject,
        imported=report,
        memory=report.memory,
        memory_basis="anon",
        memory_peak=report.memory_peak,
        cpu_time=report.cpu_time,
        units=(UnitRun(unit=DRIFT_UNIT, status=report.drift_said),),
    )


def kept_at(commit: str) -> datetime:
    """When the sweep after the release ``commit`` went live kept its snapshot."""

    mac = {mac_sha(release): release for release in MEASURED_ON_THE_MAC}
    release = mac.get(commit) or next(release for release in RELEASES if release.sha == commit)
    return timezone.now() - ended(release) + timedelta(minutes=40)


def ended(release: Release) -> timedelta:
    """How long ago its deploy ended."""

    return timedelta(days=release.days)
