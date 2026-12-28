"""What HQ can see: every kind the controller reads, by the connection
provider that takes it, and how current each is."""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, NamedTuple, TypedDict

from hq.platform.application.labels import Listed
lazy from hq.domains.control_plane.connection_kinds import CONNECTION_LABELS
lazy from hq.domains.control_plane.observations import OBSERVATIONS
lazy from hq.domains.control_plane.providers import Read, provider_reads

from ..absence import NotRead
from ..card_items import Answer
from ..connections.credential_sight import (
    NEVER_SWEPT,
    NOT_CONNECTED,
    READABLE,
    Standing,
    asked_when,
    sight as sight_of,
)
from ..describe import Describe
from ..freshness import LAST_READ, OUT_OF_DATE, age_of, unswept
from ..labels import capfirst, dotted, short_commit
from ..projection import projected
from ..tables import Below, Cell, DataTable, Fact, Field, Group, Row
from ..tone import Phrase, Tone
from ..ui import counted
lazy from ..action_links import Press
lazy from ..automation_runs import HERE, READS, capability_name, readers
lazy from ..automation_sources import adopting_reads, entry_url
lazy from ..cadence import controller_standing, own_clock, swept
lazy from ..connections.rows import connection_rows
lazy from ..facts import stored_snapshots
lazy from ..inbound_events import covers
lazy from ..outbound_work import last_job
lazy from ..page_reads import here
lazy from ..pages import PageAction
lazy from ..playbook_reach import reachable
lazy from ..routes import reverse
lazy from ..work_runs import ENDED_BADLY

# The group of readings no connection holds a credential for.
KEYLESS = "Needs no connection"
# The group of readings a controller gathers through several connections, so
# no one provider takes them (a machine's figures).
SEVERAL = "Through several connections"
# Where the Controller page draws the readings, which every link to one opens.
READINGS = "readings"


def reading_anchor(kind: str) -> str:
    """The id of a reading kind's row in the table of readings."""

    return f"reading-{kind.replace('.', '-')}"


def readings_url(kind: str = "") -> str:
    """The table of readings on the Controller page, at ``kind``'s row when
    the table lists it, else at its head."""

    listed = kind and any(row.sight.kind == kind for row in sight().rows)
    return f"{reverse('control_plane:controller')}#{reading_anchor(kind) if listed else READINGS}"


@dataclass(frozen=True, slots=True)
class HqSight:
    """Every reading kind, by the connection provider that takes it."""

    groups: tuple[tuple[str, tuple[Standing, ...]], ...] = ()

    @property
    def rows(self) -> tuple[Standing, ...]:
        return tuple(row for _label, rows in self.groups for row in rows)

    @property
    def read(self) -> int:
        return sum(row.read for row in self.rows)

    @property
    def sees(self) -> str:
        """How many readings the table lists, as HQ's page and the Controller's count them."""

        return counted(len(self.rows), "reading")

    @property
    def stale(self) -> int:
        return sum(row.stale for row in self.rows)

    @property
    def never(self) -> int:
        """Listed kinds nothing has read yet, asked for or not."""

        return sum(row.sight.state == NEVER_SWEPT for row in self.rows)

    @property
    def absent(self) -> NotRead | None:
        """Why the table says nothing, where no sweep has read any of its kinds."""

        return unswept() if self.never == len(self.rows) else None

    @property
    def owed(self) -> int:
        """Of those never read, the ones owed a reading, each a "Never read" row."""

        return sum(_owed(row) for row in self.rows)

    @property
    def late(self) -> int:
        """Those owed and not taken, though a controller arrives to take them."""

        return sum(_late(row) for row in self.rows)

    @property
    def failing(self) -> int:
        """Kinds a connection tried and could not read; not-connected ones are not failures."""

        return sum(row.failed for row in self.rows)

    @property
    def behind(self) -> Listed[Phrase]:
        """Each way the readings fall behind, in the tone that asks."""

        return dotted(
            Phrase(f"{self.stale} {OUT_OF_DATE.lower()}", Tone.ATTENTION) if self.stale else None,
            Phrase(f"{self.failing} could not be read", Tone.ATTENTION) if self.failing else None,
            Phrase(f"{self.late} not read yet", Tone.ATTENTION) if self.late else None,
        )

    @property
    def said(self) -> Phrase:
        """How current the readings are, in the one wording HQ's page and the
        Controller's say it, and its tone."""

        if behind := self.behind:
            return Phrase(str(behind), Tone.ATTENTION)
        if self.owed:
            return Phrase(f"{self.read} of {self.sees} read")
        return Phrase("All current", Tone.GOOD)

    @property
    def anchor(self) -> str:
        return READINGS

    @property
    def table(self) -> DataTable:
        """Every reading kind under the provider that takes it."""

        return DataTable(
            "Readings by connection",
            _SEES_COLUMNS,
            groups=tuple(
                Group(provider, tuple(row for standing in rows for row in _rows(standing)), counted=True)
                for provider, rows in self.groups
            ),
        )


def _rows(standing: Standing) -> tuple[Row, ...]:
    """A reading's row, by its anchor, and folded under it each reason its
    refused parts were not read for: a row that folds is named by the fold."""

    cells = tuple(column.cell(standing) for column in _SEES_COLUMNS if column.value)
    reasons = standing.sight.part_refusals
    anchor = reading_anchor(standing.sight.kind)
    left = _untaken(standing)
    press = None
    if left is not None and left.hosts:
        press = PageAction.of(Press(left.command, given={"hosts": left.hosts}, variant=HERE))
    actions = (press,) if press is not None else ()
    if not reasons:
        return (Row(cells, id=anchor, actions=actions),)
    return (
        Row(cells, folds=anchor, actions=actions),
        *(Row((Cell(reason, muted=True, tip=cause),), folded=anchor, across=True) for reason, cause in reasons),
    )


def _reading(row: Standing) -> Cell:
    """A reading kind, with why it is not read beneath: how many of its parts
    were refused, whose reasons its row folds, else its remedy, else the
    error that stopped it, else, for one only a playbook's run states and not
    current, why HQ's last try to run one was refused, or where no adopted
    playbook reads it, that adopting the scan that waits would, linked to that
    scan's page, else that none reads it, linked to the Playbooks page."""

    seen = row.sight
    if seen.part_reasons:
        unread = {part.part.label for part in seen.parts if not part.unoffered}
        said: tuple[tuple[str, str], ...] = ((f"{counted(len(unread), 'part')} not read", ""),) if unread else ()
    else:
        said = seen.why if seen.missing or not row.read else ()
    lines = tuple(Cell(line, muted=True, tip=cause) for line, cause in said)
    if not lines and _by_run(row):
        left = _untaken(row)
        if left is None:
            lines = (_unread_by(row.sight.kind),)
        elif left.why:
            lines = (Cell(left.why, muted=True),)
    return Cell(seen.label, title=seen.kind, fold=bool(seen.part_reasons), lines=lines)


# Why a reading only a playbook's run states is not current, where no adopted
# playbook states it.
NO_READER = "No adopted playbook reads it"


def _unread_by(kind: str) -> Cell:
    """Why no adopted playbook takes ``kind``: the scan whose adoption would,
    at its page, where it is adopted, else that none does."""

    if (waiting := adopting_reads(kind)) is not None:
        return Cell(f"Adopting {short_commit(waiting.revision)} reads it", muted=True, url=entry_url(waiting))
    return Cell(NO_READER, muted=True, url=reverse("control_plane:playbooks"))


def _by_run(row: Standing) -> bool:
    """Whether ``row`` is a reading only a playbook's run takes, not current."""

    spec = OBSERVATIONS.get(row.sight.kind)
    return spec is not None and spec.read_by == "run" and row.state != READABLE


class Untaken(NamedTuple):
    """Why HQ's last try to run the playbook that takes a reading was
    refused, and when, where it was; and the command that runs that
    playbook, with every machine it reaches, which its row's press asks."""

    why: str
    tried: datetime | None
    command: str
    hosts: tuple[str, ...]


def _untaken(row: Standing) -> Untaken | None:
    """What a reading only a run takes says while it is not current
    (``_untaken_kind``); None for any other reading."""

    return _untaken_kind(row.sight.kind) if _by_run(row) else None


@projected
def _untaken_kind(kind: str) -> Untaken | None:
    """The refusal HQ's last try to take ``kind`` met, where it failed, and
    its first reader's command; None while no adopted playbook states it."""

    found = readers(kind)
    if not found:
        return None
    job = last_job(READS)
    failed = job if job is not None and job.seen_state in ENDED_BADLY else None
    error, tried = (failed.seen_error, failed.finished_at or failed.heartbeat_at) if failed else ("", None)
    return Untaken(error, tried, capability_name(found[0].id), reachable(found[0]))


def _age(row: Standing) -> Cell:
    """When it was last read, the moment alone since its column's header and
    its state say the rest, with when it was tried beside it where that try
    failed, HQ's try to run its playbook for one a run takes included
    (``freshness.age_of``). Its own clock, where it is read on one
    rather than by every sweep, or only when asked, which a state never read
    already says, is on its open line."""

    seen = row.sight
    asked = asked_when(seen.kind) if seen.state != NEVER_SWEPT else ""
    clock = asked or (
        capfirst(f"{row.age.cadence}{' and on each event' * covers(seen.kind)}")
        if (own_clock(seen.kind) or (swept(seen.kind) and covers(seen.kind))) and seen.state != NOT_CONNECTED
        else ""
    )
    left = _untaken(row)
    at = seen.tried_at if row.failed else left.tried if left is not None else None
    tried = age_of(row.age, tried=at).note if at else ""
    return Cell(
        moment=seen.observed_at,
        parts=Listed(Cell(tried, muted=True) if tried else None),
        below=(Below("", (Cell(clock, muted=True),)),) if clock else (),
    )


def _state(row: Standing) -> Cell:
    """Its state, in the tone the page's head counts it in (``HqSight.behind``)."""

    behind = row.stale or row.failed or _late(row)
    return Cell.toned(row.label, Tone.ATTENTION) if behind else Cell(row.label)


def _owed(row: Standing) -> bool:
    """Whether a kind never read is owed a reading: one read when asked is
    owed nothing until someone asks."""

    return row.sight.state == NEVER_SWEPT and not asked_when(row.sight.kind)


def _late(row: Standing) -> bool:
    return _owed(row) and controller_standing().known


_SEES_COLUMNS = (
    Field("Reading", value=_reading),
    Field("Status", kind="status", css="key-col", value=_state),
    Field("Records", kind="numeric", drop=2, value=lambda row: Cell(str(row.sight.records) if row.read else "")),
    Field(LAST_READ, kind="status", css="optional-col", drop=1, value=_age),
)


@projected
def sight() -> HqSight:
    """Every kind the controller reads, by provider, as last read: what the
    Controller page lists and HQ's page counts."""

    stored = {kind: rows[0] for kind, rows in stored_snapshots().items() if rows}
    reported = {CONNECTION_LABELS.get(row.provider) for row in connection_rows()}
    groups: dict[str, list[Standing]] = {}
    # Each inventory kind once, under the provider that reads it whole, and
    # each reading no one provider takes under SEVERAL.
    several = tuple(
        Read(kind, spec.label, "reading", spec.read_by, tuple(spec.requires))
        for kind, spec in OBSERVATIONS.items()
        if spec.provider is None
    )
    for provider, reads in (*provider_reads().items(), (None, several)):
        label = SEVERAL if provider is None else CONNECTION_LABELS.get(provider, KEYLESS)
        for read in reads:
            # A reading of a tool that takes no connection of its own, where the install lacks the tool.
            if read.source == "part" or (label == KEYLESS and not here((read.kind,))):
                continue
            seen = sight_of(read.kind, read.label, read.source, stored.get(read.kind), permissions=read.permissions)
            groups.setdefault(label, []).append(Standing.of(seen))
    # A provider that takes a connection and has none is left out; a reading
    # that needs no connection, or no one connection, is listed read or not, as
    # is every reading of a connection the controller has reported.
    shown = {
        label: tuple(rows)
        for label, rows in groups.items()
        if label in (KEYLESS, SEVERAL)
        or label in reported
        or any(row.sight.state not in (NOT_CONNECTED, NEVER_SWEPT) for row in rows)
    }
    return HqSight(groups=tuple(sorted(shown.items(), key=lambda group: (group[0] == KEYLESS, group[0]))))


def sight_tile(seen: HqSight) -> Fact:
    return Fact("Sees", Answer.of(seen.sees, *(seen.behind or (seen.said,))), url=readings_url(), icon="eye")


class ReadingCounts(TypedDict):
    """How current what HQ reads is, counted; `readings` lists each."""

    read: Annotated[int, Describe("How many types of reading HQ holds an answer to.")]
    out_of_date: Annotated[int, Describe("How many of those are older than they should be.")]
    could_not_read: Annotated[int, Describe("How many a connection tried and could not read.")]
    never_read: Annotated[int, Describe("How many nothing has read yet, leaving out those read only when asked.")]


def reading_counts(seen: HqSight) -> ReadingCounts:
    return {
        "read": seen.read,
        "out_of_date": seen.stale,
        "could_not_read": seen.failing,
        "never_read": seen.owed,
    }
