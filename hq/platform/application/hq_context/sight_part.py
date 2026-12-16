"""What HQ can see: every kind the controller reads, by the connection
provider that takes it, and how current each is."""

from dataclasses import dataclass
from typing import Any

from hq.platform.application.labels import Listed
lazy from hq.domains.control_plane.connection_kinds import CONNECTION_LABELS
lazy from hq.domains.control_plane.observations import OBSERVATIONS
lazy from hq.domains.control_plane.providers import Read, provider_reads

from ..absence import NotRead
from ..card_items import Answer, Kpi
from ..freshness import LAST_READ, OUT_OF_DATE, age_of, unswept
from ..labels import capfirst, dotted
from ..projection import iso, read_once
from ..tables import Below, Cell, DataTable, Group, Row, TableColumn
from ..tone import Phrase, Tone
from ..ui import counted
lazy from ..automation_runs import readers
lazy from ..cadence import own_clock
lazy from ..connections.credential_sight import (
    NEVER_SWEPT,
    NOT_CONNECTED,
    READABLE,
    Standing,
    asked_when,
    sight as sight_of,
)
lazy from ..connections.rows import connection_rows
lazy from ..facts import stored_snapshots
lazy from ..inbound_events import covers
lazy from ..routes import reverse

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
    # Providers no connection reads, by label.
    unconnected: tuple[str, ...] = ()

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
    def failing(self) -> int:
        """Kinds a connection tried and could not read; not-connected ones are not failures."""

        return sum(row.failed for row in self.rows)

    @property
    def behind(self) -> Listed[Phrase]:
        """Each way the readings fall behind, in the tone that asks."""

        return dotted(
            Phrase(f"{self.stale} {OUT_OF_DATE.lower()}", Tone.ATTENTION) if self.stale else None,
            Phrase(f"{self.failing} could not be read", Tone.ATTENTION) if self.failing else None,
            Phrase(f"{self.owed} never read", Tone.ATTENTION) if self.owed else None,
        )

    @property
    def said(self) -> Phrase:
        """How current the readings are, in the one wording HQ's page and the
        Controller's say it, and its tone."""

        behind = self.behind
        return Phrase(str(behind), Tone.ATTENTION) if behind else Phrase("All current", Tone.GOOD)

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

    cells = tuple(column.cell(standing) for column in _SEES_COLUMNS if column.cell)
    reasons = standing.sight.part_refusals
    anchor = reading_anchor(standing.sight.kind)
    if not reasons:
        return (Row(cells, id=anchor),)
    return (
        Row(cells, folds=anchor),
        *(Row((Cell(reason, muted=True, tip=cause),), folded=anchor, across=True) for reason, cause in reasons),
    )


def _reading(row: Standing) -> Cell:
    """A reading kind, with why it is not read beneath: how many of its parts
    were refused, whose reasons its row folds, else its remedy, else the
    error that stopped it, else, for one only a playbook's run states, that
    no adopted playbook reads it, linked to the Playbooks page."""

    seen = row.sight
    if seen.part_reasons:
        unread = {part.part.label for part in seen.parts if not part.unoffered}
        said: tuple[tuple[str, str], ...] = ((f"{counted(len(unread), 'part')} not read", ""),) if unread else ()
    else:
        said = seen.why if seen.missing or not row.read else ()
    lines = tuple(Cell(line, muted=True, tip=cause) for line, cause in said)
    if not lines and row.state != READABLE and _unread_by_any_run(seen.kind):
        lines = (Cell(NO_READER, muted=True, url=reverse("control_plane:playbooks")),)
    return Cell(seen.label, title=seen.kind, fold=bool(seen.part_reasons), lines=lines)


# Why a reading only a playbook's run states is not current, where no adopted
# playbook states it.
NO_READER = "No adopted playbook reads it"


def _unread_by_any_run(kind: str) -> bool:
    """Whether ``kind`` is a reading only a playbook's run takes, and no
    adopted playbook takes it."""

    spec = OBSERVATIONS.get(kind)
    return spec is not None and spec.read_by == "run" and not readers(kind)


def _age(row: Standing) -> Cell:
    """When it was last read, the moment alone since its column's header and
    its state say the rest, with when it was tried beside it where that try
    failed (``freshness.age_of``). Its own clock, where it is read on one
    rather than by every sweep, or only when asked, which a state never read
    already says, is on its open line."""

    seen = row.sight
    asked = asked_when(seen.kind) if seen.state != NEVER_SWEPT else ""
    clock = asked or (
        capfirst(f"{row.age.cadence}{' and on each event' * covers(seen.kind)}")
        if own_clock(seen.kind) is not None
        else ""
    )
    tried = age_of(row.age, tried=seen.tried_at).note if row.failed and seen.tried_at else ""
    return Cell(
        moment=seen.observed_at,
        parts=Listed(Cell(tried, muted=True) if tried else None),
        below=(Below("", (Cell(clock, muted=True),)),) if clock else (),
    )


def _state(row: Standing) -> Cell:
    """Its state, in bold unless it reads as it should, as one nobody has
    asked for does."""

    unasked = row.state == NEVER_SWEPT and not _owed(row)
    return Cell(row.label, name=row.state != READABLE and not unasked)


def _owed(row: Standing) -> bool:
    """Whether a kind never read is owed a reading: one read when asked is
    owed nothing until someone asks."""

    return row.sight.state == NEVER_SWEPT and not asked_when(row.sight.kind)


_SEES_COLUMNS = (
    TableColumn("Reading", cell=_reading),
    TableColumn("State", kind="status", css="key-col", cell=_state),
    TableColumn("Records", kind="numeric", drop=2, cell=lambda row: Cell(str(row.sight.records) if row.read else "")),
    TableColumn(LAST_READ, kind="status", css="optional-col", drop=1, cell=_age),
)


def sight() -> HqSight:
    """Every kind the controller reads, by provider, as last read: what the
    Controller page lists and HQ's page counts."""

    return read_once("hq_context.sight", _sight)


def _sight() -> HqSight:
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
        for read in reads:
            if read.source == "part":
                continue
            seen = sight_of(read.kind, read.label, read.source, stored.get(read.kind), permissions=read.permissions)
            label = SEVERAL if provider is None else CONNECTION_LABELS.get(provider, KEYLESS)
            groups.setdefault(label, []).append(Standing.of(seen))
    # A provider that takes a connection and has none is said in one line; a
    # reading that needs no connection, or no one connection, is always listed,
    # read or not, and so is
    # every reading of a connection the controller has reported, read yet or not.
    shown = {
        label: tuple(rows)
        for label, rows in groups.items()
        if label in (KEYLESS, SEVERAL)
        or label in reported
        or any(row.sight.state not in (NOT_CONNECTED, NEVER_SWEPT) for row in rows)
    }
    return HqSight(
        groups=tuple(sorted(shown.items(), key=lambda group: (group[0] == KEYLESS, group[0]))),
        unconnected=tuple(sorted(label for label in groups if label not in shown)),
    )


def sight_tile(seen: HqSight) -> Kpi:
    return Kpi("Sees", Answer.of(seen.sees, *(seen.behind or (seen.said,))), url=readings_url(), icon="eye")


def sight_json(seen: HqSight) -> dict[str, Any]:
    return {
        "read": seen.read,
        "out_of_date": seen.stale,
        "could_not_read": seen.failing,
        "never_read": seen.owed,
        "not_connected": list(seen.unconnected),
        "readings": [
            {
                "kind": row.sight.kind,
                "label": row.sight.label,
                "provider": provider,
                "state": row.sight.state,
                "records": row.sight.records,
                "observed_at": iso(row.sight.observed_at),
                "out_of_date": row.stale,
                "remedy": row.sight.remedy,
                "error": row.sight.error,
            }
            for provider, rows in seen.groups
            for row in rows
        ],
    }
