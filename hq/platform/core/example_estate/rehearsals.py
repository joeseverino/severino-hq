"""HQ's releases to production, as many as the GitHub reading keeps, and what
each page cost in each one's rehearsal: the release production runs, as the
controller last read it, and every one before it, as its snapshot kept them.

Each release moves what its own row says and keeps what the releases before
it moved, so each draws one verdict beside the one before: a unit failing or
recovered, nothing moved, and a commit deployed again.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import get_args

from django.utils import timezone

from hq.domains.control_plane.observations.github import Deployment
from hq.domains.control_plane.observations.host import (
    REHEARSAL_FAILED,
    REHEARSAL_KIND,
    REHEARSAL_PASSED,
    RehearsalCheckName,
    RehearsedPage,
)
from hq.platform.core.page_costs import listed_pages
lazy from hq.platform.application.release_measures import (
    ANONYMOUS,
    CPU,
    PAGE_HTML,
    PAGES,
    PEAK,
    QUERIES as PAGE_QUERIES,
    READY,
    REPEATED,
    SETTLE,
    Measurement,
    Testbed,
)
lazy from hq.platform.application.release_snapshots import KeptRelease

from .names import HQ_DIGEST, HQ_PULL_HEAD, HQ_REVISION, digest, hexed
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
    # False for one replaced before HQ read production's figures of it.
    read_live: bool = True
    # Each page it changed, by its place in the listed pages, and how.
    changes: tuple[tuple[int, str], ...] = ()
    # Each page that never settled in its rehearsal, by its place, and what
    # moved the findings it derived; "" where their answer is not kept.
    unsettled: tuple[tuple[int, str], ...] = ()
    # The release whose commit it deployed again, by its name.
    again: str = ""

    @property
    def sha(self) -> str:
        return HQ_REVISION if self.name == "running" else hexed("release", self.again or self.name, length=40)

    @property
    def image(self) -> str:
        """The digest-pinned image its deploy ran."""

        return f"ghcr.io/example/hq@{HQ_DIGEST if self.name == 'running' else digest('hq', self.name)}"

    @property
    def went_live(self) -> bool:
        return self.outcome == "live"


RELEASES = (
    Release(
        "running",
        "Show what changed in each release",
        286,
        1.2,
        changes=((3, LIGHTER),),
    ),
    Release("tiles", "Draw the dashboard's tiles from one part", 284, 3.4),
    Release(
        "previous",
        "Cut the map query to one join",
        281,
        5.7,
        memory_mb=70,
        changes=((5, LIGHTER),),
    ),
    # The release before it deployed again: a release is never compared with itself.
    Release("redeploy", "Name each container's network", 277, 8.1, again="networks"),
    Release("networks", "Name each container's network", 277, 9.3),
    Release("filters", "Keep the audit log's filters in the address", 274, 12.8, memory_mb=74, changes=((6, QUERIES),)),
    Release(
        "tailnet",
        "Keep the tailnet policy between reads",
        270,
        16.6,
        memory_mb=73,
        changes=((8, FEWER),),
        read_live=False,
    ),
    Release(
        "index",
        "Drop the unused search index",
        None,
        21.4,
        unsettled=((2, "core_auditlog"), (4, "")),
    ),
    Release(
        "issuers",
        "Show each certificate's issuer",
        259,
        25.9,
        memory_mb=85,
        failed=("severino-hq-backup.service",),
        changes=((7, ROWS),),
    ),
    Release("registrars", "Group the domain list by registrar", 255, 30.7, memory_mb=83),
)
RUNNING = RELEASES[0]
# A release after it, which its rehearsal refused: its deploy is the newest.
REFUSED = Release("refused", "Read each check of the rehearsal", 290, 0.02, "not-deployed")
# A release after it whose image root's hq-host refused as not signed by the
# compose workflow: its deploy is the newest.
UNSIGNED = Release("unsigned", "Pin the worker's image", 291, 0.02, "refused")
# The deploy that waits on production's reviewer once one does (``work.awaiting_deploy``).
APPROVED = Release("approved", "Say who approved each deploy", 288, 0.06, changes=((4, FEWER),))
# What a check that holds finds, where that is more than "ok".
_HELD = {"migrate": "ok,12", "live": "untouched"}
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


def _at(release: Release) -> int:
    """Its place in ``RELEASES``; one newer than them all stands first."""

    return RELEASES.index(release) if release in RELEASES else 0


def pages(release: Release) -> tuple[RehearsedPage, ...]:
    """Each page as ``release``'s rehearsal drew it: every change it and the
    live releases before it made. Only the newest live one draws the last page."""

    made = [
        (place, change)
        for earlier in (RELEASES[RELEASES.index(release) :] if release in RELEASES else (release, *RELEASES))
        if earlier.went_live or earlier is release
        for place, change in earlier.changes
    ]
    listed = listed_pages() if release in (RUNNING, APPROVED) else listed_pages()[:-1]
    again = dict(release.unsettled)
    return tuple(
        RehearsedPage.model_validate(
            _drawn(page, frozenset(change for place, change in made if place == index))
            | ({"unsettled": "infrastructure.findings", "moved": again[index]} if index in again else {})
        )
        for index, page in enumerate(listed)
    )


def walked() -> None:
    """The rehearsal of the release production runs, as the controller read
    it, before the sweep that keeps the release's snapshot."""

    store(REHEARSAL_KIND, rehearsal(RUNNING))


def passed_next(*, asked: bool = True) -> None:
    """The rehearsal of ``APPROVED``, passed as its deploy goes on, or before
    anyone was ``asked``, without the deploy's own check: the running release's record beside it."""

    checks = [check for check in checked() if asked or check["name"] != "sandbox"]
    store(REHEARSAL_KIND, rehearsal(APPROVED) | {"checks": checks}, rehearsal(RUNNING))


def runs_next() -> None:
    """``APPROVED``'s rehearsal once HQ runs it, by the commit HQ's own build names, the replaced release's beside it."""

    store(REHEARSAL_KIND, rehearsal(APPROVED) | {"revision": HQ_PULL_HEAD}, rehearsal(RUNNING))


def rehearsal(release: Release) -> dict:
    """The record of ``release``'s rehearsal that passed, as the host writes it."""

    return {
        "revision": release.sha,
        "image": release.image,
        "result": REHEARSAL_PASSED,
        "checks": checked(),
        "pages": [page.model_dump() for page in pages(release)],
        **held(release),
    }


def refused() -> None:
    """The rehearsal of ``REFUSED``, whose release phase failed to migrate the copy."""

    store(
        REHEARSAL_KIND,
        {
            "revision": REFUSED.sha,
            "image": REFUSED.image,
            "result": REHEARSAL_FAILED,
            "checks": checked("migrate"),
        },
    )


def checked(failed: str = "") -> list[dict]:
    """Each check a rehearsal runs, every one held; or, given the one that
    ``failed``, those up to it and the live web left untouched."""

    names = get_args(RehearsalCheckName)
    ran = (*names[: names.index(failed) + 1], "live") if failed else names
    return [
        {"name": name, "outcome": "failed,4", "held": False}
        if name == failed
        else {"name": name, "outcome": _HELD.get(name, "ok"), "held": True}
        for name in ran
    ]


def held(release: Release) -> dict[str, int]:
    """Its rehearsal's web container: the bytes it held once warm and at
    most, and the milliseconds and CPU from its start to ready."""

    at = _at(release)
    return {
        "memory_anon": release.memory_mb * 1_048_576,
        "memory_file": (30 + at % 2) * 1_048_576,
        "memory_peak": (release.memory_mb + 52 + at % 3 * 4) * 1_048_576,
        "ready_ms": 2_400 + at % 4 * 150,
        "ready_cpu_us": 1_900_000 + at % 3 * 50_000,
    }


def reported(at: int) -> tuple[str, KeptRelease, tuple[Deployment, ...]]:
    """The ``at``th of ``MEASURED_ON_THE_MAC`` by its commit, as the Mac's report
    of it keeps it, and its deployment, of which HQ kept no more than when it
    went live: each a few queries more than the release before it, on
    its showcase seed, one page more from the second, and production as the
    Mac read it."""

    release = MEASURED_ON_THE_MAC[at]
    mac, production = Testbed.MAC, Testbed.PRODUCTION
    figures = (
        (mac, PAGES, "", 43 if at >= 3 else 44),
        (mac, PAGE_QUERIES, "", 480 - 4 * at),
        (mac, REPEATED, "", 79 - at % 2),
        (mac, PAGE_HTML, "", round((3547.7 - 6 * at) * 1024)),
        (mac, ANONYMOUS, "when idle", round((87.1 + at % 3 * 0.4) * 1_048_576)),
        (mac, READY, "", 1.4 + at % 2 * 0.2),
        (production, ANONYMOUS, "", round((150.8 - at) * 1_048_576)),
        (production, PEAK, "", round(164.6 * 1_048_576)),
        (production, CPU, "", round(15.7 / (8.1 * 60), 4)),
    )
    sha, live = mac_sha(release), timezone.now() - ended(release)
    kept = KeptRelease(
        went_live_at=live,
        measurements=tuple(
            Measurement(measure=measure.name, subject=subject, value=value, testbed=testbed)
            for testbed, measure, subject, value in figures
        ),
    )
    deployment = Deployment(
        environment="production",
        sha=sha,
        subject=release.subject,
        state="inactive",
        outcome=release.outcome,
        created_at=live,
        ended_at=live,
    )
    return sha, kept, (deployment,)


def kept_at(commit: str) -> datetime:
    """When the sweep after the release ``commit`` went live kept its snapshot."""

    mac = {mac_sha(release): release for release in MEASURED_ON_THE_MAC}
    release = mac.get(commit) or next(release for release in RELEASES if release.sha == commit)
    return timezone.now() - ended(release) + SETTLE


def ended(release: Release) -> timedelta:
    """How long ago its deploy ended."""

    return timedelta(days=release.days)
