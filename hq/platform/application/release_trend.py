"""Each kept measure drawn across releases: a series is one measure on one
testbed, its steps are releases, and a change in the pages its walk measured
is marked where it happened, so two figures on one line were always taken
alike (``release_measures``)."""

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from .drawings import SERIES_SLOTS
from .labels import capfirst
from .moments import moment
from .release_measures import MEASURES, PAGES, Measure, Testbed
from .release_snapshots import TIMED
from .tables import Cell, DataTable, Field, Group, Row
from .ui import LineChart, line_chart

# The charts a testbed draws, in the order its tabs list them.
CHARTS = tuple(dict.fromkeys(each.chart for each in MEASURES.values() if each.chart))


def _label(measure: Measure, subject: str) -> str:
    """A series' words: a unit by its name, any other subject after its measure."""

    return TIMED.get(subject) or capfirst(f"{measure.label} {subject}".strip())


def charts(
    history: Sequence[Mapping[str, Any]], testbeds: Sequence[Testbed], commit: str = ""
) -> tuple[tuple[str, str, tuple[LineChart, ...]], ...]:
    """Each chart of each of ``testbeds`` across ``history`` (newest first, as
    releases keep it), ``commit``'s release marked: by the testbed whose tabs
    they are drawn among, each chart two releases measured."""

    drawn = []
    # Every chart of a page's figures sums its pages alike, so the first says so for all.
    summed = "Every page summed."
    for testbed in testbeds:
        on = [
            (at, item, figures)
            for item in reversed(history)
            if (at := moment(item["went_live_at"])) is not None
            and (
                figures := {
                    (m["measure"], m["subject"]): m["value"] for m in item["measurements"] if m["testbed"] == testbed
                }
            )
        ]
        marks = [(at, item["short"]) for at, item, _ in on if item["commit"] == commit]
        walked = None
        for at, _, figures in on:
            pages = figures.get((PAGES.name, ""))
            if pages is not None and walked is not None and pages != walked:
                marks.append((at, f"{pages:.0f} pages"))
            walked = pages if pages is not None else walked
        steps: dict[date, str] = {at: item["short"] for at, item, _ in on}
        tabs = []
        for title in CHARTS:
            keys = list(
                dict.fromkeys(key for _, _, figures in on for key in figures if MEASURES[key[0]].chart == title)
            )
            if sum(any(key in figures for key in keys) for _, _, figures in on) < 2:
                continue
            first = MEASURES[keys[0][0]]
            said, summed = (summed, "") if first.per_page else ("", summed)
            tabs.append(
                line_chart(
                    title,
                    said,
                    tuple(
                        (
                            _label(MEASURES[name], subject),
                            tuple(
                                (at, figures[name, subject] / first.scale)
                                for at, _, figures in on
                                if (name, subject) in figures
                            ),
                            slot,
                        )
                        for slot, (name, subject) in zip(SERIES_SLOTS, keys, strict=False)
                    ),
                    unit=first.shown,
                    marks=tuple(marks),
                    steps=steps,
                )
            )
        if tabs:
            drawn.append((str(testbed), testbed.label, tuple(tabs)))
    return tuple(drawn)


def figures_table(release: Mapping[str, Any]) -> DataTable:
    """Each figure of the release whole beside the previous release's, a
    group per testbed: every one reported, since what is judged is judged
    page by page."""

    previous = release["previous"]["short"] if release["previous"] else "Previous"
    columns = (
        Field("Measure", kind="prose", value=lambda row: Cell(row["label"])),
        Field("This release", kind="numeric", css="key-col", value=lambda row: Cell(row["written"])),
        Field(previous, kind="numeric", value=lambda row: Cell(row["before"])),
        Field("Change", kind="numeric", value=lambda row: Cell(row["change"])),
    )
    groups = []
    for testbed in Testbed:
        rows = []
        for figure in sorted(
            (each for each in release["figures"] if each["testbed"] == testbed),
            key=lambda each: list(MEASURES).index(each["measure"]),
        ):
            measure, value, before = MEASURES[figure["measure"]], figure["value"], figure["previous"]
            rows.append(
                {
                    "label": _label(measure, figure["subject"]),
                    "written": measure.written(value),
                    "before": measure.written(before) if before is not None else "",
                    "change": measure.change(value, before) if before is not None else "",
                }
            )
        if rows:
            groups.append(Group(testbed.label, tuple(Row(tuple(c.cell(r) for c in columns)) for r in rows)))
    return DataTable("Measures", columns, groups=tuple(groups), keeps_order=True)
