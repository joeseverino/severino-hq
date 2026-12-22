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
from hq.platform.application.inbound_reads import subject_words
from hq.platform.application.labels import Listed, field_label
from hq.platform.application.moments import moment
from hq.platform.application.quoted import Quoted
from hq.platform.application.tables import Cell, DataTable, Field, Group, Row
from hq.platform.application.tone import words_and_tone
lazy from hq.domains.control_plane.provider_adapters import INBOUND


def _event(item: dict[str, Any]) -> Cell:
    """The event in its declaration's words, in the tone of what it reports,
    and beneath them who sent it."""

    event, spec = item["event"], INBOUND.get(item["provider"])
    said = spec.said(event) if spec is not None else field_label(event)
    words, tone = words_and_tone(said)
    sender = (Cell(item["provider_label"], muted=True),)
    return replace(Cell.toned(words, tone), lines=sender) if tone else Cell(words, lines=sender)


def _made_due(item: dict[str, Any]) -> Cell:
    """What it made due, each kind leading to its reading on the Controller
    page, and whether that was read since, as its way's last step says it
    (``inbound_flow``), leading to the audit chain it arrived in."""

    landed = LANDED.of(Arrived.of(item))
    if landed is None:
        return Cell()
    said = landed.standing
    first, *rest = (
        Cell(part.title, readings_url(kind), muted=True) for kind, part in zip(item["reads"], landed.parts, strict=True)
    )
    # A read that landed is said plainly: only one still due asks anything.
    mark = (
        Cell(said.label, said.url, muted=True)
        if said.state == DONE
        else Cell.toned(said.label, said.tone, url=said.url)
    )
    return replace(first, parts=Listed(*rest, mark))


def _outcome(item: dict[str, Any]) -> Cell:
    outcome = InboundOutcome(item["outcome"])
    return Cell.state(outcome) if outcome == InboundOutcome.IGNORED else Cell()


EVENT_COLUMNS = (
    Field("Event", kind="identifier", value=_event),
    # Text HQ did not write: shown as the provider wrote it, and never a link.
    Field(
        "Subject",
        kind="identifier",
        drop=2,
        value=lambda item: Cell(Quoted(subject_words(item["provider"], item["subject"])), cut=True),
    ),
    Field("Made due", drop=3, value=_made_due),
    # Only an event HQ does not take is worth a word; taking one is what HQ does.
    Field("Outcome", kind="status", css="key-col", value=_outcome),
    Field("Received", sort="applied_at", value=lambda item: Cell(moment=moment(item["applied_at"]))),
)


def _kinds(kinds: tuple[str, ...], *, muted: bool = False) -> Cell:
    return Cell(", ".join(kind_label(kind) for kind in kinds), muted=muted)


def _channel(taken: Taken) -> Cell:
    """The channel the events arrive by, and its standing now."""

    return Cell(taken.source.label, parts=Listed(Cell.state(taken.heard)))


def _events(taken: Taken) -> Cell:
    """The events in their declaration's words."""

    return Cell(", ".join(taken.said))


TAKEN_COLUMNS = (
    Field("Events", value=_events),
    Field("Makes due", value=lambda taken: _kinds(taken.reads)),
    Field("Kept current", drop=2, value=lambda taken: _kinds(taken.kept, muted=True)),
    Field("Channel", kind="status", drop=1, value=_channel),
)


def taken_table(taken: tuple[Taken, ...]) -> DataTable:
    """Every event HQ takes, under the provider that sends it, providers by name."""

    table = DataTable.of("What HQ takes", TAKEN_COLUMNS, taken, keeps_order=True)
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
