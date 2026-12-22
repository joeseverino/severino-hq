"""What each page cost in a release's rehearsal on a copy of production's data,
beside the previous release's on the same testbed, and each judged measure
that moved between them (``release_measures``), for the ``releases`` resource,
the release's page and its findings."""

from collections.abc import Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import Annotated, Any, TypedDict

from .describe import Describe
from .release_measures import MEASURES, ROWS, STATUS, Measure, Testbed
from .release_snapshots import KeptRelease
from .tables import Cell, DataTable, TableColumn
from .tone import Tone
from .web_addresses import link_url

# Each measure a page is judged by, in the order a page lists them.
JUDGED = tuple(each for each in MEASURES.values() if each.per_page and each.judged is not None)


@dataclass(frozen=True, slots=True)
class Moved:
    """One figure that moved past its bar from the release before: what it is
    about (a page), the measure, and the change in words."""

    about: str
    said: str
    worse: bool

    @property
    def record(self) -> dict[str, Any]:
        return {"said": self.said, "worse": self.worse}


def _tone(worse: bool) -> Tone:
    return Tone.ATTENTION if worse else Tone.GOOD


def moved(about: str, measure: Measure, now: float | None, before: float | None) -> Moved | None:
    """How ``measure`` moved from ``before`` to ``now``, in words, where it
    moved past its bar; None where it did not, either is unread, or the
    measure is one load moves. More of any measure is worse."""

    if now is None or before is None or measure.judged is None:
        return None
    if abs(now - before) <= before * measure.judged.value or measure.written(now) == measure.written(before):
        return None
    worse = now > before
    way = "up" if worse else "down"
    return Moved(about, f"{measure.label} {measure.written(now)}, {way} from {measure.written(before)}", worse)


class MovedRecord(TypedDict):
    """One measure that moved past its bar from the previous release's."""

    said: Annotated[str, Describe("How it moved, in words: Queries 41, up from 3.")]
    worse: Annotated[bool, Describe("Whether it moved the worse way: more of any measure is worse.")]


class PageRecord(TypedDict):
    """One page as the release's rehearsal drew it on a copy of production's data."""

    page: Annotated[str, Describe("The page's path.")]
    figures: Annotated[dict[str, float], Describe("Each measure of the page, by its name (`release_measures`).")]
    previous: Annotated[
        dict[str, float] | None, Describe("The previous release's figures, where its rehearsal drew the page.")
    ]
    moved: Annotated[list[MovedRecord], Describe("Each judged measure that moved past its bar.")]


def moves(page: str, figures: Mapping[str, float], before: Mapping[str, float] | None) -> tuple[Moved, ...]:
    """Each judged measure of ``page`` that moved past its bar from the release before's."""

    if before is None:
        return ()
    return tuple(
        change
        for measure in JUDGED
        if (change := moved(page, measure, figures.get(measure.name), before.get(measure.name)))
    )


def rows(taken: KeptRelease | None, before: KeptRelease | None) -> list[dict[str, Any]]:
    """Each page the release's rehearsal drew, beside the previous release's drawing of it."""

    if taken is None:
        return []
    earlier = before.pages(Testbed.REHEARSAL) if before is not None else {}
    return [
        {
            "page": page,
            "figures": figures,
            "previous": earlier.get(page),
            "moved": [change.record for change in moves(page, figures, earlier.get(page))],
        }
        for page, figures in taken.pages(Testbed.REHEARSAL).items()
    ]


def page_moves(taken: KeptRelease, before: KeptRelease) -> tuple[Moved, ...]:
    """Every judged page measure that moved between the two releases' rehearsals."""

    earlier = before.pages(Testbed.REHEARSAL)
    return tuple(
        change
        for page, figures in taken.pages(Testbed.REHEARSAL).items()
        for change in moves(page, figures, earlier.get(page))
    )


def _fails(page: Mapping[str, Any]) -> bool:
    """Whether the rehearsal fails a release for the status this page answered."""

    status = int(page["figures"].get(STATUS.name, HTTPStatus.OK))
    return status != HTTPStatus.OK and not HTTPStatus(status).is_redirection


def _status(pages: list[Mapping[str, Any]]) -> tuple[TableColumn, ...]:
    """The status each page answered, only where one fails the release."""

    def answered(page: Mapping[str, Any]) -> Cell:
        said = STATUS.written(page["figures"].get(STATUS.name, HTTPStatus.OK))
        return Cell.toned(said, Tone.SERIOUS) if _fails(page) else Cell(said)

    return (TableColumn("Status", kind="status", cell=answered),) if any(map(_fails, pages)) else ()


def _page(page: Mapping[str, Any]) -> Cell:
    return Cell(page["page"], link_url(page["page"]))


def _changes(page: Mapping[str, Any]) -> Cell:
    """Each measure that moved, a line each, worse in the tone a reader checks."""

    return Cell(lines=tuple(Cell.toned(change["said"], _tone(change["worse"])) for change in page["moved"]))


def _figure(measure: Measure) -> TableColumn:
    def cell(page: Mapping[str, Any]) -> Cell:
        value = page["figures"].get(measure.name)
        return Cell(measure.written(value) if value is not None else "")

    return TableColumn(measure.label, kind="numeric", cell=cell)


def moved_table(release: Mapping[str, Any]) -> DataTable:
    """The pages whose costs moved from the release before's, each with how."""

    pages = [page for page in release["pages"] if page["moved"]]
    columns = (
        TableColumn("Page", kind="identifier", cell=_page),
        TableColumn("What moved", kind="status", css="key-col", cell=_changes),
        *_status(pages),
    )
    return DataTable.of("Pages that moved", columns, pages)


def table(release: Mapping[str, Any]) -> DataTable:
    """What each page that did not move cost in the release's rehearsal."""

    pages = [page for page in release["pages"] if not page["moved"]]
    columns = (
        TableColumn("Page", kind="identifier", cell=_page),
        *(_figure(measure) for measure in (*JUDGED, ROWS)),
        *_status(pages),
    )
    return DataTable.of("Pages that did not move", columns, pages)
