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
        return self.outcome != "not-deployed"


RELEASES = (
    Release(
        "running",
        "Show what changed in each release",
        286,
        1,
        "live-check-failed",
        memory_mb=88,
        changes=((1, QUERIES), (2, ROWS), (3, LIGHTER)),
    ),
    Release("undeployed", "Draw the dashboard's tiles from one part", 284, 3, "not-deployed"),
    Release(
        "previous",
        "Cut the map query to one join",
        281,
        6,
        memory_mb=70,
        failed=(DRIFT_UNIT,),
        changes=((5, LIGHTER),),
    ),
    # The release before it deployed again: a release is never compared with itself.
    Release("redeploy", "Name each container's network", 277, 8, again="networks"),
    Release("networks", "Name each container's network", 277, 9),
    Release("filters", "Keep the audit log's filters in the address", 274, 13, memory_mb=74, changes=((6, QUERIES),)),
    Release("tailnet", "Keep the tailnet policy between reads", 270, 17, memory_mb=73, changes=((8, FEWER),)),
    Release("index", "Drop the unused search index", None, 21),
    Release("issuers", "Show each certificate's issuer", 259, 26, memory_mb=85, changes=((7, ROWS),)),
    Release("registrars", "Group the domain list by registrar", 255, 31, memory_mb=83),
)
RUNNING = RELEASES[0]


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
        {"revision": RUNNING.sha, "pages": [page.model_dump() for page in pages(RUNNING)]},
    )


def kept_at(commit: str) -> datetime:
    """When the sweep after the release ``commit`` went live kept its snapshot."""

    release = next(release for release in RELEASES if release.sha == commit)
    return timezone.now() - ended(release) + timedelta(minutes=40)


def ended(release: Release) -> timedelta:
    """How long ago its deploy ended."""

    return timedelta(days=release.days)
