"""Every measure a release keeps, declared once, and a release's measurements
in the shape continuous-benchmarking stores keep them (Bencher's, and
github-action-benchmark's): a flat list of ``{measure, subject, value, unit,
testbed}``.

A measure is named as OpenTelemetry's semantic conventions name it where they
have one (``container.memory.usage``) and under ``hq.`` where they do not, with
its unit in UCUM, so an exporter is a mapping later. A testbed is where and how
a figure was taken: two testbeds never meet on one axis, so a series is one
measure on one testbed across releases. Only a count or a size, which the same
code on the same data repeats exactly, is ``judged``: a figure load moves
(memory, CPU, seconds) is reported, never judged.
"""

from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

from .thresholds import Threshold
from .ui import measured

# How far past the release before's a size moves before it moved. A count is
# exact, so one more has moved.
GROWTH = Threshold(0.10, "share")
EXACT = Threshold(0.0, "share")
# How long a release's container runs before its production figures are
# taken: a peak since start and CPU since start grow with uptime, so two
# releases compare only at the same one. By then every hourly unit has run.
SETTLE = timedelta(hours=1)


class Testbed(StrEnum):
    """Where and how a release's figures were taken."""

    REHEARSAL = "rehearsal"
    PRODUCTION = "production"
    MAC = "mac-showcase"

    @property
    def label(self) -> str:
        return TESTBEDS[self]


# The testbed two releases must share to be judged: HQ's own rehearsal of each.
JUDGED_ON = Testbed.REHEARSAL
TESTBEDS = {
    Testbed.REHEARSAL: "Rehearsal on production's copy",
    Testbed.PRODUCTION: "Production once it went live",
    Testbed.MAC: "The Mac's report on its showcase seed",
}


@dataclass(frozen=True, slots=True)
class Measure:
    """One measure: its name and UCUM unit, the label a page heads it with,
    the unit and scale a page writes it in, how far it moves before it moved
    (None for a figure load moves), whether its subject is a page and a
    release's figure sums its pages, and the chart it is drawn in."""

    name: str
    unit: str
    label: str
    shown: str = ""
    scale: float = 1
    places: int | None = 0
    judged: Threshold | None = None
    per_page: bool = False
    summed: bool = True
    chart: str = ""

    def written(self, value: float) -> str:
        return measured(self._shown(value), self.shown, self.places)

    def change(self, now: float, before: float) -> str:
        """How far ``now`` is from ``before``, signed, worked from the two as
        they are written; empty where they are written alike."""

        moved = self._shown(now) - self._shown(before)
        return measured(moved, self.shown, self.places, plus=True) if moved else ""

    def _shown(self, value: float) -> Decimal:
        """``value`` in the unit a page writes it in, rounded as it is written."""

        shown = Decimal(str(value)) / Decimal(str(self.scale))
        if self.places is None:
            return shown
        return shown.quantize(Decimal(1).scaleb(-self.places), rounding=ROUND_HALF_UP)


QUERIES = Measure("hq.page.queries", "{query}", "Queries", judged=EXACT, per_page=True, chart="Queries")
REPEATED = Measure(
    "hq.page.queries.repeated", "{query}", "Repeated queries", judged=EXACT, per_page=True, chart="Queries"
)
ROWS = Measure("hq.page.rows", "{row}", "Rows", per_page=True)
PAGE_HTML = Measure(
    "hq.page.html.size", "By", "HTML outside rows", "KB", 1024, judged=GROWTH, per_page=True, chart="HTML"
)
ROW_HTML = Measure("hq.page.html.row.size", "By", "HTML per row", "B", judged=GROWTH, per_page=True, summed=False)
STATUS = Measure("http.response.status_code", "1", "Status", per_page=True, summed=False)
PAGES = Measure("hq.walk.pages", "{page}", "Pages walked")
MEMORY = Measure("container.memory.usage", "By", "Memory", "MB", 1_048_576, chart="Memory")
ANONYMOUS = Measure("container.memory.rss", "By", "Anonymous memory", "MB", 1_048_576, chart="Memory")
WORKING_SET = Measure("container.memory.working_set", "By", "Memory less file cache", "MB", 1_048_576, chart="Memory")
FILE_CACHE = Measure("hq.container.memory.file", "By", "File cache", "MB", 1_048_576, chart="Memory")
PEAK = Measure("hq.container.memory.peak", "By", "Peak memory", "MB", 1_048_576, chart="Memory")
CPU = Measure("container.cpu.usage", "{cpu}", "CPU", "%", 0.01, 1)
# A keeper's pass (``core.ahead``), over the hour before production's figures are taken.
PASS_CPU = Measure("hq.pass.cpu.time", "s", "CPU per pass", "ms", 0.001)
PASSES = Measure("hq.passes", "{pass}/h", "Passes an hour")
READY = Measure("hq.ready.duration", "s", "Time to ready", "s", places=1, chart="Time to ready")
READY_CPU = Measure("hq.ready.cpu.time", "s", "CPU to ready", "s", places=1, chart="Time to ready")
UNIT_RUN = Measure("hq.unit.run.duration", "s", "Run", "s", places=1, chart="Unit runs")

# Each measure by its name, in the order a page lists them.
MEASURES = {
    each.name: each
    for each in (
        PAGES,
        QUERIES,
        REPEATED,
        PAGE_HTML,
        ROW_HTML,
        ROWS,
        STATUS,
        MEMORY,
        ANONYMOUS,
        WORKING_SET,
        FILE_CACHE,
        PEAK,
        CPU,
        PASS_CPU,
        PASSES,
        READY,
        READY_CPU,
        UNIT_RUN,
    )
}


class Measurement(BaseModel):
    """One figure of a release: the measure, what it is of (a page's path, a
    unit, a moment such as "when idle"; empty for the release whole),
    its value in the measure's unit, and the testbed it was taken on."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    measure: str
    subject: str = ""
    value: float
    unit: str = ""
    testbed: Testbed

    @model_validator(mode="before")
    @classmethod
    def _unit(cls, data: object) -> object:
        if isinstance(data, dict) and not data.get("unit") and data.get("measure") in MEASURES:
            return {**data, "unit": MEASURES[data["measure"]].unit}
        return data

    @model_validator(mode="after")
    def _declared(self) -> Self:
        declared = MEASURES.get(self.measure)
        if declared is None:
            raise ValueError(f"No measure is named {self.measure!r}.")
        if self.unit != declared.unit:
            raise ValueError(f"{self.measure} is counted in {declared.unit}, not {self.unit!r}.")
        return self

    @property
    def of(self) -> Measure:
        return MEASURES[self.measure]


def totals(measurements: tuple[Measurement, ...]) -> dict[tuple[Testbed, str, str], float]:
    """A release's figures whole, by testbed, measure and subject: each
    measure of a page summed over the pages, where its pages add up; every
    other figure as it was taken."""

    found: dict[tuple[Testbed, str, str], float] = {}
    for each in measurements:
        if each.of.per_page and each.subject:
            if each.of.summed:
                key = (each.testbed, each.measure, "")
                found[key] = found.get(key, 0) + each.value
        else:
            found[each.testbed, each.measure, each.subject] = each.value
    return found
