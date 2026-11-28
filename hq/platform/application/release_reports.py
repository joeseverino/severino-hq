"""The release reports the Mac wrote before HQ measured its own releases, read
into the readings each holds: the dataset ``release_imports`` keeps as each
release's snapshot. ``parse`` is pure, and ``EXAMPLES`` holds one report of
each format the writer printed, with what it reads as, which one test walks.

A report compares its release with the release before it (its base), both
measured by perf on the Mac's showcase seed, then reads production's container
and the host. Its figures are in MiB, KiB and seconds, as the writer printed
them (1024-based).
"""

import re
from collections.abc import Iterable, Sequence
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

# The writer's units, in bytes and nanoseconds.
_MB, _KB, _SECOND = 1024**2, 1024, 1_000_000_000
_NUMBER = r"(-?\d+(?:\.\d+)?)"
_SHA = r"[0-9a-f]{8,12}"


class Kind(StrEnum):
    """What a report is a record of."""

    # Its own release, measured.
    HISTORY = "history"
    # A release never deployed: its production readings are the release before's.
    RAW = "raw"
    # Another commit's measure, under the release's name.
    RECORD = "record"


# What makes a report unlike its neighbors, in the words its page says.
CARRIED = "the base's readings carried from another run"
PERF_UNREAD = "no perf run read"
HOST_UNREAD = "production and the host not read"
UNSPLIT = "queries not split into page and row"
SUMMARY = "summarized by hand"
FEWER = "fewer pages than the release before"
CONFLICT = "its counts differ from the next report's"


class NotAReport(ValueError):
    """A file that is no release report the Mac wrote."""


class MacRun(BaseModel):
    """One side of a report's perf run: every page summed, on the Mac's showcase seed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pages: int | None = None
    memory_idle: int | None = None
    memory_after_pass: int | None = None
    cold_start: float | None = None
    queries: int | None = None
    repeated_queries: int | None = None
    rows: int | None = None
    html_bytes: int | None = None
    page_bytes: int | None = None

    @property
    def counts(self) -> tuple[int | None, ...]:
        """Its queries, which a second measure of the same release on the
        same pages repeats exactly; its rows move with the seed's data."""

        return self.queries, self.repeated_queries


class ImportedReport(BaseModel):
    """What one report held, and the report itself, whole."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Its release and base, as short as it wrote them.
    release: str
    base: str = ""
    kind: Kind = Kind.HISTORY
    # Each mark the report itself shows (``marks`` adds its neighbors').
    marks: tuple[str, ...] = ()
    pull: int | None = None
    mac: MacRun | None = None
    mac_base: MacRun | None = None
    # Production's container: its anonymous memory and cgroup peak,
    # CPU since it started and how long it had been up.
    memory: int | None = None
    memory_peak: int | None = None
    cpu_time: int | None = None
    uptime: float | None = None
    failed: tuple[str, ...] = ()
    drift_said: str = ""
    markdown: str


def parse(markdown: str) -> ImportedReport:
    """The readings one report holds; ``NotAReport`` for a file that is none."""

    body = _body(markdown)
    named = re.search(rf"^# (?:HQ )?(?i:release) (?:Performance\b.*|({_SHA})\b.*)$", body, re.MULTILINE)
    if named is None:
        raise NotAReport("It has no title naming a release.")
    measured = re.search(rf"\(`({_SHA})`, measured at `({_SHA})`", body)
    if measured is not None:
        base = re.search(rf"beside the previous release `({_SHA})`", body)
        return ImportedReport(
            release=measured[1], base=base[1] if base else "", kind=Kind.RECORD, pull=_pull(body), markdown=markdown
        )
    verdict = re.search(rf"\b(?i:release) ({_SHA})\b[^\n]*?\bbeside ({_SHA})\b", body)
    if verdict is None or (named[1] is not None and not verdict[1].startswith(named[1][:8])):
        raise NotAReport("It has no verdict naming its release and the release before it.")
    tables = _tables(body)
    perf, production, host = tables[PERF], tables[PRODUCTION], tables[HOST]
    marks = [
        mark
        for mark, held in (
            (CARRIED, " kept from " in body),
            (PERF_UNREAD, "reading failed (perf)" in body or "not read" in str(perf.get("perf", ""))),
            (HOST_UNREAD, any("not read" in value for value in (*production.values(), *host.values()))),
            (UNSPLIT, "queries, every page summed" in perf),
            (SUMMARY, not re.search(rf"\b(?i:release) {verdict[1]}(?: \([^)]*\))? beside {verdict[2]}\b", body)),
        )
        if held
    ]
    pages = re.search(r"\b\d+ of (\d+) pages\b", body)
    peak = _first(production, "cgroup memory peak since", "MB")
    cpu = _first(production, "CPU since", "s")
    uptime = _first(production, "container", "min")
    return ImportedReport(
        release=verdict[1],
        base=verdict[2],
        kind=Kind.RAW if "not deployed" in body else Kind.HISTORY,
        marks=tuple(marks),
        pull=_pull(body),
        mac=_run(perf, 1, int(pages[1]) if pages else None) if PERF_UNREAD not in marks else None,
        mac_base=_run(perf, 0, int(pages[1]) if pages else None) if PERF_UNREAD not in marks else None,
        memory=_bytes(_first(production, "anonymous memory now", "MB"), _MB),
        memory_peak=_bytes(peak, _MB),
        cpu_time=_bytes(cpu, _SECOND),
        uptime=uptime * 60 if uptime is not None else None,
        failed=_failed(host.get("failed units", "")),
        drift_said=host.get("drift check", "").split(" (")[0].strip(),
        markdown=markdown,
    )


def marks(reports: Sequence[ImportedReport]) -> dict[str, tuple[str, ...]]:
    """Each history report's marks by its release, in the order the reports
    went live: its own, fewer pages than the history report before it, and
    counts the next report measured differently of it on the same pages."""

    history = [report for report in reports if report.kind == Kind.HISTORY]
    found = {report.release: list(report.marks) for report in history}
    walked: int | None = None
    for report in history:
        pages = report.mac.pages if report.mac else None
        if pages is not None and walked is not None and pages < walked:
            found[report.release].append(FEWER)
        walked = pages if pages is not None else walked
    own = {report.release: report.mac for report in history if report.mac}
    for report in history:
        base = own.get(report.base)
        measured = report.mac_base
        if base and measured and base.pages == measured.pages and base.counts != measured.counts:
            found[report.base].append(CONFLICT)
    return {release: tuple(dict.fromkeys(said)) for release, said in found.items()}


def _body(markdown: str) -> str:
    """The report without its frontmatter."""

    if markdown.startswith("---\n"):
        _, _, rest = markdown[4:].partition("\n---\n")
        return rest
    return markdown


# The writer's three tables, told apart by their header rows: the perf run's
# ends in "moved", production's reads "measure | reading", the host's starts
# with "check".
PERF, PRODUCTION, HOST = "perf", "production", "host"


def _table(header: list[str]) -> str:
    if header[-1] == "moved":
        return PERF
    return HOST if header[0] == "check" else PRODUCTION if header == ["measure", "reading"] else ""


def _tables(body: str) -> dict[str, dict[str, str]]:
    """Each of the writer's tables, its rows by their first cell with the
    cells after it joined; one the report lacks is empty."""

    tables: dict[str, dict[str, str]] = {PERF: {}, PRODUCTION: {}, HOST: {}}
    current: dict[str, str] | None = None
    for line in body.splitlines():
        if not line.startswith("|"):
            current = None
            continue
        if set(line.strip()) <= set("|- "):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if current is None:
            current = tables.get(_table(cells), {})
            continue
        current[cells[0]] = " | ".join(cells[1:])
    return tables


def _cell(rows: dict[str, str], label: str) -> str:
    return next((value for name, value in rows.items() if name.startswith(label)), "")


def _first(rows: dict[str, str], label: str, unit: str) -> float | None:
    found = re.search(rf"{_NUMBER} ?{unit}\b", _cell(rows, label))
    return float(found[1]) if found else None


def _bytes(value: float | None, unit: int) -> int | None:
    return round(value * unit) if value is not None else None


def _run(perf: dict[str, str], side: int, pages: int | None) -> MacRun | None:
    """One side of the before-and-after table: 0 the base, 1 the release."""

    def figure(label: str) -> float | None:
        cells = _cell(perf, label).split(" | ")
        found = re.match(_NUMBER, cells[side]) if len(cells) > side else None
        return float(found[1]) if found else None

    page_q, row_q, queries = figure("page q,"), figure("row q,"), figure("queries,")
    run = MacRun(
        pages=pages,
        memory_idle=_bytes(figure("memory idle"), _MB),
        memory_after_pass=_bytes(figure("memory after a pass"), _MB),
        cold_start=figure("cold start"),
        queries=int(page_q + row_q) if page_q is not None and row_q is not None else _whole(queries),
        repeated_queries=_whole(row_q),
        rows=_whole(figure("rows,")),
        html_bytes=_bytes(figure("HTML KB"), _KB),
        page_bytes=_bytes(figure("page KB"), _KB),
    )
    return run if run != MacRun(pages=pages) else None


def _whole(value: float | None) -> int | None:
    return int(value) if value is not None else None


def _pull(body: str) -> int | None:
    found = re.search(r"#(\d{1,4})\b", body)
    return int(found[1]) if found else None


def _failed(said: str) -> tuple[str, ...]:
    return tuple(sorted(set(re.findall(r"[\w@.-]+\.service", said))))


def counted(reports: Iterable[ImportedReport]) -> dict[str, int]:
    """How many reports are each class: history, marked, raw and record."""

    reports = list(reports)
    marked = marks(reports)
    classes = [
        report.kind.value if report.kind != Kind.HISTORY else ("marked" if marked[report.release] else "history")
        for report in reports
    ]
    return {name: classes.count(name) for name in ("history", "marked", "raw", "record")}


_TITLE = "---\ndoc_id: report-release-0123456789ab\nstatus: active\nlast_reviewed: 2026-11-25\n---\n\n"
_HOST = """
## Production

| measure | reading |
| --- | --- |
| container | 0f1e2d3c4b5a, up 8.1 min |
| anonymous memory now | 150.8 MB |
| cgroup memory now | 156.0 MB of 1024.0 MB |
| cgroup memory peak since it started | 164.6 MB |
| CPU since it started | 15.7 s, 3.3% of one core on average |

## Deploy host

| check | reading |
| --- | --- |
| drift check | The host is its release (0.61 s, exit 0) |
| failed units | none |
| severino-hq-controller.service, last run | 90.58 s, success (exit 0) |
"""

# One report of each format the writer printed, by its era, and what it reads as.
EXAMPLES: tuple[tuple[str, str, Kind, tuple[str, ...]], ...] = (
    (
        "a hand-written measure of another commit",
        """# HQ Release Performance, 2026-10-30

The release of PR #226 (`0a1b2c3d`, measured at `4e5f6a7b`, which adds only a fix) beside the previous release `8c9d0e1f`.

| | This release | Change |
|---|---|---|
| Memory idle | 93.3 MB | −18.7 |
""",
        Kind.RECORD,
        (),
    ),
    (
        "queries as one count",
        _TITLE
        + """# Release 0123456789ab

release 0123456789ab beside ba9876543210: 0 of 41 pages moved past their spread; every reading taken

## Before and after

| measure | ba9876543210 | 0123456789ab | moved |
| --- | --- | --- | --- |
| memory idle | 77.2 MB | 77.6 MB | +0.4 |
| memory after a pass over every page | 108.0 MB | 109.1 MB | +1.1 |
| cold start to /health/ready/, median | 1.27 s | 1.28 s | +0.01 |
| queries, every page summed | 461 | 461 | +0 |
| rows, every page summed | 320 | 321 | +1 |
| HTML KB, every page summed | 2008.2 | 2031.0 | +22.9 |
"""
        + _HOST,
        Kind.HISTORY,
        (UNSPLIT,),
    ),
    (
        "page and row queries apart",
        _TITLE
        + """# Release 0123456789ab

release 0123456789ab beside ba9876543210: 1 of 43 pages moved past their spread (/design/); every reading taken

## Before and after

| measure | ba9876543210 | 0123456789ab | moved |
| --- | --- | --- | --- |
| memory idle | 87.2 MB | 87.1 MB | -0.1 |
| page q, every page summed | 480 | 480 | +0 |
| row q, every page summed | 78 | 79 | +1 |
| HTML KB, every page summed | 3506.0 | 3547.7 | +41.7 |
| page KB, every page summed | 2440.1 | 2470.0 | +29.9 |
"""
        + _HOST,
        Kind.HISTORY,
        (),
    ),
    (
        "a base carried from another run",
        _TITLE
        + """# Release 0123456789ab

release 0123456789ab (#250) beside ba9876543210: 0 of 31 pages moved past their spread; every reading taken

## Before and after

| measure | ba9876543210 | 0123456789ab | moved |
| --- | --- | --- | --- |
| page q, every page summed | 340 | 340 | +0 |
| row q, every page summed | 24 | 24 | +0 |

The base's browser, memory and cold start were kept from the #249 run.
"""
        + _HOST,
        Kind.HISTORY,
        (CARRIED,),
    ),
    (
        "no perf run, the host unread",
        """# Release 0123456789ab

release 0123456789ab beside ba9876543210; 1 reading failed (perf)

## Before and after

| measure | ba9876543210 | 0123456789ab | moved |
| --- | --- | --- | --- |
| perf | **not read**: it kept no run |  |  |

## Production

| measure | reading |
| --- | --- |
| production | **not read**: ssh exited 255 |
""",
        Kind.HISTORY,
        (PERF_UNREAD, HOST_UNREAD),
    ),
    (
        "never deployed",
        """# Release 0123456789ab

release 0123456789ab beside ba9876543210: 0 of 44 pages moved past their spread; not deployed, production runs ba9876543210; every reading taken
"""
        + _HOST,
        Kind.RAW,
        (),
    ),
    (
        "summarized by hand",
        _TITLE
        + """# Release 0123456789ab

Release 0123456789ab (#286 with extensions #36), Deploy run 1, beside ba9876543210.

Verdict: 2 of 47 pages moved past their spread (/design/); every reading taken.

## Before and after

| measure | ba9876543210 | 0123456789ab | moved |
| --- | --- | --- | --- |
| rows, every page summed | 1744 | 1792 | +48 |
"""
        + _HOST,
        Kind.HISTORY,
        (SUMMARY,),
    ),
)
