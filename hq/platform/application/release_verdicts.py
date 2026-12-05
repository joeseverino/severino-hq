"""What changed in a release of HQ since the release production ran before it,
and whether anything is worse: the one verdict the releases' pages, the
``releases`` resource and the release findings read.
"""

from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

from django.utils.text import get_text_list

from .describe import Describe
from .labels import capfirst, short_commit
from .release_measures import Testbed
from .release_pages import Moved, page_moves
from .release_snapshots import KeptRelease
from .tone import Tone
from .ui import counted, ended

# The words each kind of change is counted in, the worse way and the better.
PAGE, UNIT = "page", "unit"
# The testbed two releases must share to be judged: HQ's own rehearsal of each.
JUDGED_ON = Testbed.REHEARSAL
COUNTED = {
    PAGE: (("page heavier", "pages heavier"), ("page lighter", "pages lighter")),
    UNIT: (("unit failing", "units failing"), ("unit no longer failing", "units no longer failing")),
}


class VerdictRecord(TypedDict):
    """What changed since the release production ran before it, and whether anything is worse."""

    said: Annotated[
        str,
        Describe(
            "What moved, in a few words: 2 pages heavier, Nothing moved, Redeploy of 6e4a9b8; empty where it"
            " never went live or nothing was kept to compare."
        ),
    ]
    sentence: Annotated[str, Describe("The verdict as a sentence, naming the release it was compared with.")]
    tone: Annotated[str, Describe("attention where anything got worse, good where only better, neutral else.")]
    compared_with: Annotated[str, Describe("The release it was compared with; empty for none.")]
    worse: Annotated[list[str], Describe("Each figure that got worse, in words.")]
    better: Annotated[list[str], Describe("Each figure that got better, in words.")]
    server_errors: Annotated[int, Describe("The requests HQ failed with an unhandled error while it was live.")]
    redeploy: Annotated[str, Describe("The commit it deployed again; empty for a release of its own.")]


@dataclass(frozen=True, slots=True)
class Verdict:
    """A release beside the one production ran before it: every figure that
    moved past its bar, and the requests HQ failed while it was live."""

    went_live: bool
    compared_with: str = ""
    moves: tuple[tuple[str, Moved], ...] = ()
    server_errors: int = 0
    # The commit this deployment ran again, which it is never compared with.
    redeploy: str = ""

    @property
    def worse(self) -> tuple[Moved, ...]:
        return tuple(change for _, change in self.moves if change.worse)

    @property
    def better(self) -> tuple[Moved, ...]:
        return tuple(change for _, change in self.moves if not change.worse)

    @property
    def parts(self) -> list[str]:
        """Each kind of change counted, worse first."""

        return [*self._words(worse=True), *self._words(worse=False)]

    def _words(self, *, worse: bool) -> list[str]:
        said = []
        for kind in (PAGE, UNIT):
            # A page that moved two ways counts once, the worse way.
            found = {change.about for each, change in self.moves if each == kind and change.worse is worse}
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
            return f"Redeploy of {short_commit(self.redeploy)}"
        parts = self._words(worse=True) or self._words(worse=False)
        if parts:
            return capfirst(", ".join(parts))
        return "Nothing moved" if self.compared_with else ""

    @property
    def tone(self) -> Tone:
        if self.worse or self.server_errors:
            return Tone.ATTENTION
        return Tone.GOOD if self.better else Tone.NEUTRAL

    @property
    def sentence(self) -> str:
        """The verdict as the release's page opens with it."""

        before = f"release {short_commit(self.compared_with)}"
        said = capfirst(get_text_list(self.parts, "and"))
        if not self.went_live:
            return ended(f"Production stayed on {before}") if self.compared_with else ""
        if self.redeploy:
            return ended(f"Redeploy of release {short_commit(self.redeploy)}")
        if not self.compared_with:
            return ended(said) if said else ""
        return ended(f"{said or 'Nothing moved'} since {before}")

    @property
    def record(self) -> dict[str, Any]:
        return {
            "said": self.said,
            "sentence": self.sentence,
            "tone": str(self.tone),
            "compared_with": self.compared_with,
            "worse": [change.said for change in self.worse],
            "better": [change.said for change in self.better],
            "server_errors": self.server_errors,
            "redeploy": self.redeploy,
        }


def verdict(
    went_live: bool,
    taken: KeptRelease | None,
    before: str,
    earlier: KeptRelease | None,
    *,
    server_errors: int = 0,
    redeploy: str = "",
) -> Verdict:
    """The verdict on a release whose readings are ``taken``, beside ``before``,
    the release production ran before it, and its readings ``earlier``;
    ``redeploy`` is the commit it ran again, when it did."""

    if not went_live:
        return Verdict(False, before)
    if redeploy:
        return Verdict(True, redeploy=redeploy)
    # Two releases are judged only where HQ rehearsed both: its pages, and its
    # units beside them, never another testbed's sums.
    if taken is None or earlier is None or JUDGED_ON not in taken.testbeds or JUDGED_ON not in earlier.testbeds:
        return Verdict(True, server_errors=server_errors)
    return Verdict(True, before, _moves(taken, earlier), server_errors)


def _moves(taken: KeptRelease, before: KeptRelease) -> tuple[tuple[str, Moved], ...]:
    pages = tuple((PAGE, change) for change in page_moves(taken, before))
    if not (taken.read_live and before.read_live):
        return pages
    failing = [Moved(unit, f"{unit} failing", True) for unit in taken.failed if unit not in before.failed]
    recovered = [Moved(unit, f"{unit} no longer failing", False) for unit in before.failed if unit not in taken.failed]
    return (*pages, *((UNIT, change) for change in (*failing, *recovered)))
