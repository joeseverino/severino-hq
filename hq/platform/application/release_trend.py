"""Each measure a release keeps, read from its snapshot, and each drawn across
the releases HQ kept: the trend the releases list draws, and a release's page
draws with that release marked.

An imported figure is a series of its own beside the one HQ reads, never
joined to it: the Mac measured its showcase seed and production from outside
its container, and the rehearsal and the snapshot measure from inside.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from operator import attrgetter
from typing import Any

from .moments import moment
from .release_reports import Kind, MacRun, marks as report_marks
from .release_snapshots import TIMED, ReleaseReadings
from .ui import LineChart, line_chart

type Read = Callable[[ReleaseReadings], float | None]


@dataclass(frozen=True, slots=True)
class Kept:
    """One measure a release keeps: its key, its series' label, and how it is read."""

    key: str
    label: str
    read: Read


@dataclass(frozen=True, slots=True)
class Trend:
    """One chart of kept measures: the tabs it is drawn among, its title,
    its unit, what a figure is divided by to be written in it, and whether
    its figures are totals over the pages walked, which step with the page
    set."""

    group: str
    title: str
    description: str
    unit: str
    series: tuple[Kept, ...]
    scale: float = 1
    paged: bool = False


def _own(read: Read) -> Read:
    """A reading HQ took of a release itself, none for an imported one."""

    return lambda taken: read(taken) if taken.imported is None else None


def _reported(read: Read) -> Read:
    """A reading an imported report of a release of its own holds."""

    return lambda taken: read(taken) if taken.imported is not None and taken.imported.kind == Kind.HISTORY else None


def _rehearsed(page_figure: Callable[[Any], int]) -> Read:
    """A figure summed over every page HQ's own rehearsal drew."""

    return _own(lambda taken: sum(page_figure(page) for page in taken.pages) if taken.pages else None)


def _mac(figure: Callable[[MacRun], float | None]) -> Read:
    """A figure of the Mac's run of an imported release of its own."""

    return _reported(lambda taken: figure(taken.imported.mac) if taken.imported and taken.imported.mac else None)


def _unit(unit: str) -> Read:
    def took(taken: ReleaseReadings) -> float | None:
        run = taken.run_of(unit)
        return run.took.total_seconds() if run is not None and run.took is not None else None

    return _own(took)


TRENDS = (
    Trend(
        "pages",
        "Queries",
        "Every page's queries summed.",
        "",
        (
            Kept("queries", "Queries", _rehearsed(lambda page: page.queries)),
            Kept("repeated_queries", "Repeated", _rehearsed(lambda page: page.repeated_queries)),
            Kept("mac_queries", "Queries (Mac reports)", _mac(lambda run: run.queries)),
            Kept("mac_repeated_queries", "Repeated (Mac reports)", _mac(lambda run: run.repeated_queries)),
        ),
        paged=True,
    ),
    Trend(
        "pages",
        "Rows",
        "Every page's records summed.",
        "",
        (
            Kept("rows", "Rows", _rehearsed(lambda page: page.rows)),
            Kept("mac_rows", "Rows (Mac reports)", _mac(lambda run: run.rows)),
        ),
        paged=True,
    ),
    Trend(
        "pages",
        "HTML",
        "Every page's HTML summed.",
        "KB",
        (
            Kept("html_bytes", "HTML", _rehearsed(lambda page: page.html_bytes)),
            Kept("mac_html_bytes", "HTML (Mac reports)", _mac(lambda run: run.html_bytes)),
        ),
        scale=1024,
        paged=True,
    ),
    Trend(
        "rehearsal",
        "Rehearsal memory",
        "Its rehearsal's web container before the walk and at most.",
        "MB",
        (
            Kept("rehearsal_memory", "Before the walk", lambda taken: taken.rehearsal_memory),
            Kept("rehearsal_peak", "Peak", lambda taken: taken.rehearsal_peak),
            Kept("mac_memory_idle", "Idle (Mac reports)", _mac(lambda run: run.memory_idle)),
            Kept("mac_memory_after_pass", "After every page (Mac reports)", _mac(lambda run: run.memory_after_pass)),
        ),
        scale=1_048_576,
    ),
    Trend(
        "rehearsal",
        "Time to ready",
        "From its web container's start to its first ready answer.",
        "s",
        (
            Kept("ready_seconds", "Rehearsal", lambda taken: taken.ready_seconds),
            Kept("mac_cold_start", "Cold start (Mac reports)", _mac(lambda run: run.cold_start)),
        ),
    ),
    Trend(
        "production",
        "Memory",
        "Its container's memory once each release went live.",
        "MB",
        (
            Kept("memory", "In use", _own(attrgetter("memory"))),
            Kept("memory_peak", "Peak", _own(attrgetter("memory_peak"))),
            Kept("mac_memory", "In use (Mac reports)", _reported(attrgetter("memory"))),
            Kept("mac_memory_peak", "Peak (Mac reports)", _reported(attrgetter("memory_peak"))),
        ),
        scale=1_048_576,
    ),
    Trend(
        "production",
        "CPU",
        "Its CPU from start to its reading, as a share of one core.",
        "%",
        (
            Kept("cpu_percent", "CPU", _own(attrgetter("cpu_percent"))),
            Kept("mac_cpu_percent", "CPU (Mac reports)", _reported(attrgetter("cpu_percent"))),
        ),
    ),
    Trend(
        "production",
        "Unit runs",
        "How long each timed unit's last run took once each release went live.",
        "s",
        tuple(Kept(unit, word, _unit(unit)) for unit, word in TIMED.items()),
    ),
)


def _pages(taken: ReleaseReadings) -> int | None:
    if taken.imported is None:
        return len(taken.pages) or None
    mac = taken.imported.mac
    return mac.pages if mac is not None and taken.imported.kind == Kind.HISTORY else None


def kept(went_live_at: str | None, taken: ReleaseReadings) -> dict[str, Any]:
    """What one release's history item holds beyond its link."""

    return {
        "went_live_at": went_live_at,
        "pages": _pages(taken),
        "measures": {
            each.key: float(figure)
            for trend in TRENDS
            for each in trend.series
            if (figure := each.read(taken)) is not None
        },
    }


def marks(snapshots: Mapping[str, ReleaseReadings]) -> dict[str, tuple[str, ...]]:
    """Each imported report's marks by its release, its neighbors' among them."""

    imported = sorted(
        (taken for taken in snapshots.values() if taken.imported is not None),
        key=lambda taken: (taken.went_live_at is None, taken.went_live_at),
    )
    return report_marks([taken.imported for taken in imported if taken.imported is not None])


def charts(history: list[Mapping[str, Any]], commit: str = "") -> tuple[tuple[str, tuple[LineChart, ...]], ...]:
    """Each trend across ``history``, newest first as releases keep it, with
    a rule where the pages walked changed, and ``commit``'s release marked;
    by the tabs each is drawn among, each trend that two releases kept."""

    dated = [(at, item) for item in reversed(history) if (at := moment(item["went_live_at"])) is not None]
    marked = tuple((at, item["short"]) for at, item in dated if item["commit"] == commit)
    stepped: list[tuple[Any, str]] = []
    walked = None
    for at, item in dated:
        if item["pages"] is not None and walked is not None and item["pages"] != walked:
            stepped.append((at, f"{item['pages']} pages"))
        walked = item["pages"] if item["pages"] is not None else walked
    drawn = [
        (
            trend.group,
            line_chart(
                trend.title,
                trend.description,
                tuple(
                    (
                        each.label,
                        tuple(
                            (at, item["measures"][each.key] / trend.scale)
                            for at, item in dated
                            if each.key in item["measures"]
                        ),
                        slot,
                    )
                    for slot, each in enumerate(trend.series, 1)
                ),
                unit=trend.unit,
                marks=(*marked, *(stepped if trend.paged else ())),
                in_order=True,
            ),
        )
        # A trend is across releases: one release's readings are its own page's.
        for trend in TRENDS
        if sum(any(each.key in item["measures"] for each in trend.series) for _, item in dated) > 1
    ]
    return tuple(
        (group, tuple(chart for of, chart in drawn if of == group)) for group in dict.fromkeys(of for of, _ in drawn)
    )
