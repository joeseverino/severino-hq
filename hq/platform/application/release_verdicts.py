"""What changed in a release of HQ since the release production ran before it,
and whether anything is worse: each unit that failed or recovered, and the
requests HQ failed; and what each page cost in its rehearsal, a figure of its
own, never judged across two copies of production's data. Worked out once
(``verdict``), for the releases' pages, the ``releases`` resource and the
release findings.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import Annotated, Any, TypedDict

from django.utils.text import get_text_list

from .describe import Describe
from .labels import capfirst, dotted, short_commit
from .release_measures import PAGE_HTML, QUERIES, REPEATED, ROW_HTML, ROWS, STATUS, Measure
from .release_snapshots import ReleaseReading
from .routes import routed_to
from .tables import Cell, DataTable, Field
from .tone import Tone
from .ui import counted, ended
from .web_addresses import link_url


class PageRecord(TypedDict):
    """One page as the release's rehearsal drew it on a copy of production's data."""

    page: Annotated[str, Describe("The page's path.")]
    figures: Annotated[dict[str, float], Describe("Each measure of the page, by its name (`release_measures`).")]
    unsettled: Annotated[
        str, Describe("Why its queries were not measured: the derivation that kept running; empty where they were.")
    ]


class VerdictRecord(TypedDict):
    """What changed since the release production ran before it, and whether anything is worse."""

    said: Annotated[
        str,
        Describe(
            "What moved, in a few words: 1 unit failing, No new failures, or Redeploy of 6e4a9b8 before what got"
            " worse; Production not compared where its units were not read in both; empty where it never went live,"
            " nothing was kept to compare, or its units are still to be read."
        ),
    ]
    sentence: Annotated[str, Describe("The verdict as a sentence, naming the release it was compared with.")]
    tone: Annotated[str, Describe("attention where anything got worse, good where only better, neutral else.")]
    compared_with: Annotated[str, Describe("The release it was compared with; empty for none.")]
    failing: Annotated[list[str], Describe("Each unit failing in it and not in the release before.")]
    recovered: Annotated[list[str], Describe("Each unit that failed in the release before and not in it.")]
    server_errors: Annotated[int, Describe("The requests HQ failed with an unhandled error while it was live.")]
    redeploy: Annotated[str, Describe("The commit it deployed again; empty for a release of its own.")]


@dataclass(frozen=True, slots=True)
class Verdict:
    """A release beside the one production ran before it: each unit that failed
    or recovered, and the requests HQ failed while it was live."""

    went_live: bool
    compared_with: str = ""
    failing: tuple[str, ...] = ()
    recovered: tuple[str, ...] = ()
    server_errors: int = 0
    # The commit this deployment ran again, which it is never compared with.
    redeploy: str = ""
    # Whether production's units were read in both releases.
    units: bool = True

    @property
    def _worse(self) -> list[str]:
        return [
            counted(n, one, many)
            for n, one, many in (
                (len(self.failing), "unit failing", "units failing"),
                (self.server_errors, "server error", "server errors"),
            )
            if n
        ]

    @property
    def _better(self) -> list[str]:
        n = len(self.recovered)
        return [counted(n, "unit no longer failing", "units no longer failing")] if n else []

    @property
    def said(self) -> str:
        """The verdict in a few words: what got worse, else what got better."""

        if not self.went_live:
            return ""
        if self.redeploy:
            return ", ".join((f"Redeploy of {short_commit(self.redeploy)}", *self._worse))
        if parts := self._worse or self._better:
            return capfirst(", ".join(parts))
        if not self.compared_with:
            return ""
        return "No new failures" if self.units else "Production not compared"

    @property
    def tone(self) -> Tone:
        if self._worse:
            return Tone.ATTENTION
        return Tone.GOOD if self.recovered else Tone.NEUTRAL

    @property
    def sentence(self) -> str:
        """The verdict as the release's page opens with it."""

        before = f"release {short_commit(self.compared_with)}"
        if not self.went_live:
            return ended(f"Production stayed on {before}") if self.compared_with else ""
        if self.redeploy:
            again = f"Redeploy of release {short_commit(self.redeploy)}"
            return ended(get_text_list([again, *self._worse], "and"))
        said = capfirst(get_text_list([*self._worse, *self._better], "and")) or self.said
        if not said:
            return ""
        return ended(f"{said} since {before}" if self.compared_with and self.units else said)

    @property
    def record(self) -> VerdictRecord:
        return {
            "said": self.said,
            "sentence": self.sentence,
            "tone": str(self.tone),
            "compared_with": self.compared_with,
            "failing": list(self.failing),
            "recovered": list(self.recovered),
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
    runs: bool = False,
) -> Verdict:
    """The verdict on a release whose readings are ``taken``, beside ``before``,
    the release production ran before it, and its readings ``earlier``;
    ``redeploy`` is the commit it ran again, when it did, and ``runs`` whether
    production still runs it."""

    if not went_live:
        return Verdict(False, before)
    # Two releases are compared only where HQ rehearsed both, since one it did
    # not kept no unit.
    if taken is None or earlier is None or not taken.rehearsed or not earlier.rehearsed:
        return Verdict(True, server_errors=server_errors, redeploy=redeploy)
    # Its units are read once it has run ``SETTLE``, and compared then.
    if runs and earlier.read_live and not taken.read_live:
        return Verdict(True, server_errors=server_errors, redeploy=redeploy)
    units = taken.read_live and earlier.read_live
    return Verdict(
        True,
        before,
        tuple(unit for unit in taken.failed if units and unit not in earlier.failed),
        tuple(unit for unit in earlier.failed if units and unit not in taken.failed),
        server_errors,
        redeploy,
        units,
    )


def rows(taken: ReleaseReading | None) -> list[PageRecord]:
    """Each page the release's rehearsal drew."""

    if taken is None:
        return []
    return [
        {"page": page, "figures": figures, "unsettled": _why(*taken.unsettled.get(page, ("", "")))}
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
    # One HQ no longer has, or whose section is off, is its address alone.
    return Cell(page["page"], link_url(page["page"]) if routed_to(page["page"]) else "")


def _figure(measure: Measure) -> Field[Any]:
    def cell(page: Mapping[str, Any]) -> Cell:
        value = page["figures"].get(measure.name)
        return Cell(measure.written(value) if value is not None else "")

    return Field(measure.label, kind="numeric", value=cell)


def unsettled_table(release: Mapping[str, Any]) -> DataTable:
    """The pages whose queries the rehearsal could not measure, each with what kept running."""

    columns = (
        Field("Page", kind="identifier", value=_page),
        Field("Still running", kind="status", css="key-col", value=lambda page: Cell(page["unsettled"])),
    )
    return DataTable.of("Queries not measured", columns, [page for page in release["pages"] if page["unsettled"]])


def table(release: Mapping[str, Any]) -> DataTable:
    """What each page cost in the release's rehearsal."""

    pages = release["pages"]
    columns = (
        Field("Page", kind="identifier", value=_page),
        *(_figure(measure) for measure in (QUERIES, REPEATED, PAGE_HTML, ROW_HTML, ROWS)),
        *_status(pages),
    )
    return DataTable.of("Every page", columns, pages)
