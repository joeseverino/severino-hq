"""What each page cost in a release's rehearsal on a copy of production's data,
beside the previous release's (``release_snapshots`` keeps both), and each
measure that moved between them, for the ``releases`` resource and the
release's page."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import Annotated, Any, TypedDict

from hq.platform.core.page_costs import bytes_per_row, page_bytes, page_queries

from .describe import Describe
from .entity_links import link_url
from .labels import human_bytes
from .release_snapshots import RehearsedPage, ReleaseReadings
from .tables import Cell, DataTable, TableColumn
from .thresholds import Threshold
from .tone import Tone
from .ui import measured

# How far past the release before's a figure counted in bytes moves before it
# moved. A count of queries is exact, so one more has moved.
GROWTH = Threshold(0.10, "share")


@dataclass(frozen=True, slots=True)
class Measure:
    """One measure two releases are compared by: its heading, the key that
    holds it, how its figure is written, and whether it moves by a share."""

    heading: str
    key: str
    written: Callable[[Any], str]
    by_share: bool = False


def _count(value: Any) -> str:
    return measured(value, "")


# Each measure a page is compared by: what it costs once, and per record. Its
# rows move with production's data, so they are shown alone.
COMPARED = (
    Measure("Queries", "page_queries", _count),
    Measure("Repeated queries", "row_queries", _count),
    Measure("HTML per row", "bytes_per_row", human_bytes, by_share=True),
    Measure("HTML outside rows", "page_bytes", human_bytes, by_share=True),
)


@dataclass(frozen=True, slots=True)
class Moved:
    """One figure that moved past its bar from the release before: what it is
    about (a page, a reading), the measure, and the change in words."""

    about: str
    heading: str
    said: str
    worse: bool

    @property
    def tone(self) -> Tone:
        return _tone(self.worse)

    @property
    def record(self) -> dict[str, Any]:
        return {"said": self.said, "worse": self.worse}


def _tone(worse: bool) -> Tone:
    return Tone.ATTENTION if worse else Tone.GOOD


def moved(about: str, measure: Measure, now: float | None, before: float | None) -> Moved | None:
    """How ``measure`` moved from ``before`` to ``now``, in words, where it
    moved past its bar; None where it did not or either is unread. More of any
    measure is worse."""

    if now is None or before is None:
        return None
    bar = before * GROWTH.value if measure.by_share else 0
    if abs(now - before) <= bar or measure.written(now) == measure.written(before):
        return None
    worse = now > before
    way = "up" if worse else "down"
    return Moved(
        about, measure.heading, f"{measure.heading} {measure.written(now)}, {way} from {measure.written(before)}", worse
    )


class MovedRecord(TypedDict):
    """One measure that moved past its bar from the previous release's."""

    said: Annotated[str, Describe("How it moved, in words: Queries 41, up from 3.")]
    worse: Annotated[bool, Describe("Whether it moved the worse way: more of any measure is worse.")]


class PageCostRecord(TypedDict):
    """What a page costs once, apart from what it costs per record it draws."""

    page_queries: Annotated[int, Describe("The first of each SQL statement it sent.")]
    row_queries: Annotated[int, Describe("Each repeat of a statement it had sent, which grows with its rows.")]
    bytes_per_row: Annotated[float | None, Describe("The HTML each record's rows take; null where it drew none.")]
    page_bytes: Annotated[int, Describe("Its HTML outside its records' rows, in bytes.")]


class PageRecord(PageCostRecord):
    """One page as the release's rehearsal drew it on a copy of production's data."""

    page: Annotated[str, Describe("The page's path.")]
    status: Annotated[int, Describe("The HTTP status it answered.")]
    rows: Annotated[int, Describe("The records its tables drew.")]
    html_bytes: Annotated[int, Describe("The bytes of HTML it answered.")]
    previous: Annotated[
        PageCostRecord | None, Describe("The previous release's, where its rehearsal drew the page; null else.")
    ]
    moved: Annotated[list[MovedRecord], Describe("Each measure that moved past its bar from the previous release's.")]


def rows(taken: ReleaseReadings | None, before: ReleaseReadings | None) -> list[dict[str, Any]]:
    """Each page the release's rehearsal drew, beside the previous release's drawing of it."""

    if taken is None:
        return []
    earlier = {page.page: _costs(page) for page in before.pages} if before is not None else {}
    found = []
    for page in taken.pages:
        costs, previous = _costs(page), earlier.get(page.page)
        found.append(
            {
                "page": page.page,
                "status": page.status,
                "rows": page.rows,
                "html_bytes": page.html_bytes,
                **costs,
                "previous": previous,
                "moved": [change.record for change in moves(page.page, costs, previous)],
            }
        )
    return found


def moves(page: str, costs: Mapping[str, Any], before: Mapping[str, Any] | None) -> tuple[Moved, ...]:
    """Each measure of ``page`` that moved past its bar from the release before's."""

    if before is None:
        return ()
    return tuple(
        change for measure in COMPARED if (change := moved(page, measure, costs[measure.key], before[measure.key]))
    )


def page_moves(taken: ReleaseReadings | None, before: ReleaseReadings | None) -> tuple[Moved, ...]:
    """Every page measure that moved between the two releases' rehearsals."""

    if taken is None or before is None:
        return ()
    earlier = {page.page: _costs(page) for page in before.pages}
    return tuple(change for page in taken.pages for change in moves(page.page, _costs(page), earlier.get(page.page)))


def _costs(page: RehearsedPage) -> dict[str, Any]:
    drawn = page.model_dump()
    return {
        "page_queries": page_queries(drawn),
        "row_queries": page.repeated_queries,
        "bytes_per_row": bytes_per_row(drawn),
        "page_bytes": page_bytes(drawn),
    }


def _fails(page: Mapping[str, Any]) -> bool:
    """Whether the rehearsal fails a release for the status this page answered."""

    return page["status"] != HTTPStatus.OK and not HTTPStatus(page["status"]).is_redirection


def _status(pages: list[Mapping[str, Any]]) -> tuple[TableColumn, ...]:
    """The status each page answered, only where one fails the release."""

    def answered(page: Mapping[str, Any]) -> Cell:
        return Cell.toned(str(page["status"]), Tone.SERIOUS) if _fails(page) else Cell(str(page["status"]))

    return (TableColumn("Status", kind="status", cell=answered),) if any(map(_fails, pages)) else ()


def _page(page: Mapping[str, Any]) -> Cell:
    return Cell(page["page"], link_url(page["page"]))


def _changes(page: Mapping[str, Any]) -> Cell:
    """Each measure that moved, a line each, worse in the tone a reader checks."""

    return Cell(lines=tuple(Cell.toned(change["said"], _tone(change["worse"])) for change in page["moved"]))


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
        *(
            TableColumn(
                measure.heading,
                kind="numeric",
                cell=lambda page, measure=measure: Cell(
                    measure.written(page[measure.key]) if page[measure.key] is not None else ""
                ),
            )
            for measure in COMPARED
        ),
        TableColumn("Rows", kind="numeric", cell=lambda page: Cell(measured(page["rows"], ""))),
        *_status(pages),
    )
    return DataTable.of("Pages that did not move", columns, pages)
