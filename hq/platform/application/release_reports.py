"""The release reports the Mac wrote before HQ measured its own releases, as
each imported release's snapshot keeps it: the readings it held and the
report whole. Its figures are in bytes and seconds.
"""

from collections.abc import Sequence
from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class Kind(StrEnum):
    """What a report is a record of."""

    # Its own release, measured.
    HISTORY = "history"
    # A release never deployed: its production readings are the release before's.
    RAW = "raw"
    # Another commit's measure, under the release's name.
    RECORD = "record"


# The marks a report's neighbors give it, in the words its page says.
FEWER = "fewer pages than the release before"
CONFLICT = "its counts differ from the next report's"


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
