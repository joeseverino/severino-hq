"""What changed in a release of HQ since the release production ran before it,
and whether anything is worse: each judged measure of a page that moved
between their rehearsals on a copy of production's data
(``release_measures``), each unit that failed or recovered, and the requests
HQ failed. Worked out once (``verdict``), for the releases' pages, the
``releases`` resource and the release findings.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import Annotated, Any, TypedDict

from django.utils.text import get_text_list

from .describe import Describe
from .labels import capfirst, dotted, short_commit
from .release_measures import MEASURES, ROWS, STATUS, Measure
from .release_snapshots import ReleaseReading
from .tables import Cell, DataTable, Field
from .tone import Tone
from .ui import counted, ended
from .web_addresses import link_url

# The words each kind of change is counted in, the worse way and the better.
PAGE, UNIT = "page", "unit"
# Each measure a page is judged by, in the order a page lists them.
JUDGED = tuple(each for each in MEASURES.values() if each.per_page and each.judged is not None)
COUNTED = {
    PAGE: (("page heavier", "pages heavier"), ("page lighter", "pages lighter")),
    UNIT: (("unit failing", "units failing"), ("unit no longer failing", "units no longer failing")),
}


@dataclass(frozen=True, slots=True)
class Moved:
    """One figure that moved past its bar from the release before: the kind of
    thing it is of, which one, and the change in words."""

    kind: str
    about: str
    said: str
    worse: bool

    @property
    def line(self) -> str:
        """The change on its own, naming what it is of."""

        return f"{self.about}: {self.said}" if self.kind == PAGE else self.said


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
    unsettled: Annotated[
        str, Describe("Why its queries were not measured: the derivation that kept running; empty where they were.")
    ]


class VerdictRecord(TypedDict):
    """What changed since the release production ran before it, and whether anything is worse."""

    said: Annotated[
        str,
        Describe(
            "What moved, in a few words: 2 pages heavier, Nothing moved, or Redeploy of 6e4a9b8 before what got"
            " worse; where nothing did, what could not be compared beside it; empty where it never went live or"
            " nothing was kept to compare."
        ),
    ]
    sentence: Annotated[str, Describe("The verdict as a sentence, naming the release it was compared with.")]
    tone: Annotated[str, Describe("attention where anything got worse, good where only better, neutral else.")]
    compared_with: Annotated[str, Describe("The release it was compared with; empty for none.")]
    worse: Annotated[list[str], Describe("Each figure that got worse, in words, naming its page or unit.")]
    better: Annotated[list[str], Describe("Each figure that got better, in words, naming its page or unit.")]
    server_errors: Annotated[int, Describe("The requests HQ failed with an unhandled error while it was live.")]
    redeploy: Annotated[str, Describe("The commit it deployed again; empty for a release of its own.")]


@dataclass(frozen=True, slots=True)
class Verdict:
    """A release beside the one production ran before it: every figure that
    moved past its bar, and the requests HQ failed while it was live."""

    went_live: bool
    compared_with: str = ""
    moves: tuple[Moved, ...] = ()
    server_errors: int = 0
    # The commit this deployment ran again, which it is never compared with.
    redeploy: str = ""
    # Whether production's units were read in both releases, and how many pages' queries were not measured.
    units: bool = True
    unmeasured: int = 0

    @property
    def worse(self) -> tuple[Moved, ...]:
        return tuple(change for change in self.moves if change.worse)

    @property
    def better(self) -> tuple[Moved, ...]:
        return tuple(change for change in self.moves if not change.worse)

    @property
    def parts(self) -> list[str]:
        """Each kind of change counted, worse first."""

        return [*self._words(worse=True), *self._words(worse=False)]

    def _words(self, *, worse: bool) -> list[str]:
        said = []
        for kind in (PAGE, UNIT):
            # A page that moved two ways counts once, the worse way.
            found = {change.about for change in self.moves if change.kind == kind and change.worse is worse}
            if not worse:
                found -= {change.about for change in self.worse}
            if found:
                one, many = COUNTED[kind][0 if worse else 1]
                said.append(counted(len(found), one, many))
        if worse and self.server_errors:
            said.append(counted(self.server_errors, "server error", "server errors"))
        return said

    @property
    def said(self) -> str:
        """The verdict in a few words: what got worse, else what got better."""

        if not self.went_live:
            return ""
        if self.redeploy:
            return ", ".join((f"Redeploy of {short_commit(self.redeploy)}", *self._words(worse=True)))
        parts = self._words(worse=True) or self._words(worse=False)
        if parts:
            return capfirst(", ".join(parts))
        return ", ".join((self._still, *self._uncompared)) if self.compared_with else ""

    @property
    def _still(self) -> str:
        """What stood where nothing moved: never more than was compared."""

        return "Nothing moved" if self.units else "No page moved"

    @property
    def _uncompared(self) -> list[str]:
        pages = f"{counted(self.unmeasured, 'page', 'pages')} not measured" if self.unmeasured else ""
        return [each for each in ("" if self.units else "production not compared", pages) if each]

    @property
    def tone(self) -> Tone:
        if self.worse or self.server_errors:
            return Tone.ATTENTION
        return Tone.GOOD if self.better else Tone.NEUTRAL

    @property
    def sentence(self) -> str:
        """The verdict as the release's page opens with it."""

        before = f"release {short_commit(self.compared_with)}"
        if not self.went_live:
            return ended(f"Production stayed on {before}") if self.compared_with else ""
        if self.redeploy:
            again = f"Redeploy of release {short_commit(self.redeploy)}"
            return ended(get_text_list([again, *self._words(worse=True)], "and"))
        said = capfirst(get_text_list(self.parts, "and"))
        if not self.compared_with:
            return ended(said) if said else ""
        if said:
            return ended(f"{said} since {before}")
        beside = capfirst(get_text_list(self._uncompared, "and"))
        return " ".join(filter(None, (ended(f"{self._still} since {before}"), ended(beside) if beside else "")))

    @property
    def record(self) -> VerdictRecord:
        return {
            "said": self.said,
            "sentence": self.sentence,
            "tone": str(self.tone),
            "compared_with": self.compared_with,
            "worse": [change.line for change in self.worse],
            "better": [change.line for change in self.better],
            "server_errors": self.server_errors,
            "redeploy": self.redeploy,
        }


def verdict(
    went_live: bool,
    taken: ReleaseReading | None,
    before: str,
    earlier: ReleaseReading | None,
    *,
    server_errors: int = 0,
    redeploy: str = "",
) -> Verdict:
    """The verdict on a release whose readings are ``taken``, beside ``before``,
    the release production ran before it, and its readings ``earlier``;
    ``redeploy`` is the commit it ran again, when it did."""

    if not went_live:
        return Verdict(False, before)
    # Two releases are judged only where HQ rehearsed both: its pages, and its
    # units beside them, never another testbed's sums.
    if taken is None or earlier is None or not taken.rehearsed or not earlier.rehearsed:
        return Verdict(True, server_errors=server_errors, redeploy=redeploy)
    return Verdict(
        True,
        before,
        (*_pages_moved(taken, earlier), *_answers_kept(taken, earlier), *_units_moved(taken, earlier)),
        server_errors,
        redeploy,
        units=taken.read_live and earlier.read_live,
        unmeasured=len(taken.unsettled),
    )


def _pages_moved(taken: ReleaseReading, before: ReleaseReading) -> Iterator[Moved]:
    """Each judged measure of each page both rehearsals drew that moved past
    its bar, in words. More of any measure is worse."""

    for page, figures in taken.pages.items():
        for measure in JUDGED:
            now, was = figures.get(measure.name), before.pages.get(page, {}).get(measure.name)
            if now is None or was is None or measure.judged is None or abs(now - was) <= was * measure.judged.value:
                continue
            written, before_it = measure.written(now), measure.written(was)
            if written != before_it:
                way = "up" if now > was else "down"
                yield Moved(PAGE, page, f"{measure.label} {written}, {way} from {before_it}", now > was)


def _answers_kept(taken: ReleaseReading, before: ReleaseReading) -> Iterator[Moved]:
    """Each page that derives on every visit in this release and did not in
    the one before: the fault its query count would show, were it measured."""

    for page, (name, moved) in taken.unsettled.items():
        if page in before.pages and not moved and before.unsettled.get(page, ("", ""))[0] != name:
            yield Moved(PAGE, page, f"Recomputes {name} on every visit", True)


def _units_moved(taken: ReleaseReading, before: ReleaseReading) -> Iterator[Moved]:
    """Each unit failing in one release's production and not in the other's."""

    if taken.read_live and before.read_live:
        yield from (Moved(UNIT, unit, f"{unit} failing", True) for unit in taken.failed if unit not in before.failed)
        recovered = (unit for unit in before.failed if unit not in taken.failed)
        yield from (Moved(UNIT, unit, f"{unit} no longer failing", False) for unit in recovered)


def rows(found: Verdict, taken: ReleaseReading | None, before: ReleaseReading | None) -> list[PageRecord]:
    """Each page the release's rehearsal drew, beside the previous release's
    drawing of it, with what ``found`` says of it."""

    if taken is None:
        return []
    earlier = before.pages if before is not None else {}
    return [
        {
            "page": page,
            "figures": figures,
            "previous": earlier.get(page),
            "moved": [{"said": each.said, "worse": each.worse} for each in found.moves if each.about == page],
            "unsettled": _why(*taken.unsettled.get(page, ("", ""))),
        }
        for page, figures in taken.pages.items()
    ]


def _why(name: str, moved: str) -> str:
    return str(dotted(name, f"{moved} moved" if moved else "not kept")) if name else ""


def _fails(page: Mapping[str, Any]) -> bool:
    """Whether the rehearsal fails a release for the status this page answered."""

    status = int(page["figures"].get(STATUS.name, HTTPStatus.OK))
    return status != HTTPStatus.OK and not HTTPStatus(status).is_redirection


def _status(pages: list[Mapping[str, Any]]) -> tuple[Field[Any], ...]:
    """The status each page answered, only where one fails the release."""

    def answered(page: Mapping[str, Any]) -> Cell:
        said = STATUS.written(page["figures"].get(STATUS.name, HTTPStatus.OK))
        return Cell.toned(said, Tone.SERIOUS) if _fails(page) else Cell(said)

    return (Field("Status", kind="status", value=answered),) if any(map(_fails, pages)) else ()


def _page(page: Mapping[str, Any]) -> Cell:
    return Cell(page["page"], link_url(page["page"]))


def _changes(page: Mapping[str, Any]) -> Cell:
    """Each measure that moved, a line each, worse in the tone a reader checks."""

    return Cell(
        lines=tuple(
            Cell.toned(change["said"], Tone.ATTENTION if change["worse"] else Tone.GOOD) for change in page["moved"]
        )
    )


def _figure(measure: Measure) -> Field[Any]:
    def cell(page: Mapping[str, Any]) -> Cell:
        value = page["figures"].get(measure.name)
        return Cell(measure.written(value) if value is not None else "")

    return Field(measure.label, kind="numeric", value=cell)


def moved_table(release: Mapping[str, Any]) -> DataTable:
    """The pages whose costs moved from the release before's, each with how."""

    pages = [page for page in release["pages"] if page["moved"]]
    columns = (
        Field("Page", kind="identifier", value=_page),
        Field("What moved", kind="status", css="key-col", value=_changes),
        *_status(pages),
    )
    return DataTable.of("Pages that moved", columns, pages)


def unsettled_table(release: Mapping[str, Any]) -> DataTable:
    """The pages whose queries the rehearsal could not measure, each with what kept running."""

    columns = (
        Field("Page", kind="identifier", value=_page),
        Field("What kept running", kind="status", css="key-col", value=lambda page: Cell(page["unsettled"])),
    )
    return DataTable.of("Queries not measured", columns, [page for page in release["pages"] if page["unsettled"]])


def table(release: Mapping[str, Any]) -> DataTable:
    """What each page that did not move cost in the release's rehearsal."""

    pages = [page for page in release["pages"] if not page["moved"]]
    columns = (
        Field("Page", kind="identifier", value=_page),
        *(_figure(measure) for measure in (*JUDGED, ROWS)),
        *_status(pages),
    )
    return DataTable.of("Pages that did not move", columns, pages)
