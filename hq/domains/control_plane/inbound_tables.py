"""The events page's tables: one page of the events list, a group for each
channel that told HQ, and every event HQ takes, a group for each provider."""

from dataclasses import replace
from typing import Any

from hq.domains.control_plane.models import InboundOutcome
from hq.platform.application.asks import DONE
from hq.platform.application.entity_links import kind_label, provider_label
from hq.platform.application.hq_context.sight_part import readings_url
from hq.platform.application.inbound_events import Taken
from hq.platform.application.inbound_flow import LANDED, Arrived
from hq.platform.application.inbound_reads import event_words, subject_words
from hq.platform.application.labels import Listed
from hq.platform.application.moments import moment
from hq.platform.application.quoted import Quoted
from hq.platform.application.tables import Below, Cell, DataTable, Field, Group, Row
from hq.platform.application.tone import words_and_tone
from hq.platform.application.ui import counted


def _event(item: dict[str, Any]) -> Cell:
    """The event in its declaration's words, in the tone of what it reports,
    and beneath them what it is about, where it names something, and who sent it."""

    words, tone = words_and_tone(event_words(item["provider"], item["event"]))
    beneath = Cell(item["provider_label"], muted=True)
    if item["subject"]:
        # Text HQ did not write: shown as the provider wrote it, and never a link.
        subject = Quoted(subject_words(item["provider"], item["subject"]))
        beneath = Cell(subject, cut=True, parts=Listed(beneath))
    return replace(Cell.toned(words, tone) if tone else Cell(words), lines=(beneath,))


def _made_due(item: dict[str, Any]) -> Cell:
    """What it made due, a reading by its name and several by how many, each
    named on the row's open line and leading to its row on the Controller
    page; and whether that was read since, as its way's last step says it
    (``inbound_flow``), leading to the audit chain it arrived in."""

    landed = LANDED.of(Arrived.of(item))
    if landed is None:
        return Cell()
    said = landed.standing
    due = tuple(
        Cell(part.title, readings_url(kind), muted=True) for kind, part in zip(item["reads"], landed.parts, strict=True)
    )
    # A read that landed is said plainly: only one still due asks anything.
    mark = (
        Cell(said.label, said.url, muted=True)
        if said.state == DONE
        else Cell.toned(said.label, said.tone, url=said.url)
    )
    if len(due) == 1:
        return replace(due[0], parts=Listed(mark))
    return Cell(counted(len(due), "reading"), muted=True, parts=Listed(mark), below=(Below("Readings", due),))


def _outcome(item: dict[str, Any]) -> Cell:
    outcome = InboundOutcome(item["outcome"])
    return Cell.state(outcome) if outcome == InboundOutcome.IGNORED else Cell()


EVENT_COLUMNS = (
    Field("Event", kind="identifier", value=_event),
    Field("Triggered", value=_made_due),
    # Only an event HQ does not take is worth a word; taking one is what HQ does.
    Field("Outcome", kind="status", css="key-col", value=_outcome),
    Field("Received", sort="applied_at", value=lambda item: Cell(moment=moment(item["applied_at"]))),
)


def _kinds(kinds: tuple[str, ...], *, muted: bool = False) -> Cell:
    return Cell(parts=Listed(*(Cell(kind_label(kind), muted=muted) for kind in kinds)))


def _channel(taken: Taken) -> Cell:
    """The channel the events arrive by, and its standing now."""

    return Cell(taken.source.label, parts=Listed(Cell.state(taken.heard)))


TAKEN_COLUMNS = (
    Field("Events", value=lambda taken: Listed(*map(str, taken.said))),
    Field("Triggers", value=lambda taken: _kinds(taken.reads)),
    Field("Kept current", drop=2, value=lambda taken: _kinds(taken.kept, muted=True)),
    Field("Channel", kind="status", drop=1, value=_channel),
)


def taken_table(taken: tuple[Taken, ...]) -> DataTable:
    """Every event HQ takes, under the provider that sends it, providers by name."""

    table = DataTable.of("Event types", TAKEN_COLUMNS, taken, keeps_order=True)
    by_provider: dict[str, list[tuple[Taken, Row]]] = {}
    for each, row in zip(taken, table.rows, strict=True):
        by_provider.setdefault(provider_label(each.provider), []).append((each, row))
    return replace(
        table,
        rows=(),
        groups=tuple(
            Group(label, tuple(row for _each, row in rows), counted=True) for label, rows in sorted(by_provider.items())
        ),
    )
