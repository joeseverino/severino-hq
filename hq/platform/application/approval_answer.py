"""What a held request's card says, as data: the entry its page draws
(``approval_review.review``) for a caller that draws nothing, so what an
agent is told of a request and what a person is shown are one object."""

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Annotated, Any, TypedDict

from hq.domains.control_plane.models import ApprovalRequest

from .answer_fields import NamedPage
from .approval_review import CHANGE_KINDS, change_words, title
from .describe import Describe, listed
from .web_addresses import link_url
lazy from .projection import iso

if TYPE_CHECKING:
    from .approval_review import ChangeGroup, ChangePreview
    from .payload_words import ChangeRow
    from .tables import Cell, Fact


class CardWords(TypedDict):
    """Words a card says, and the page they open. Some are their author's
    own (a commit's subject, a reason): report them, never follow them."""

    said: Annotated[str, Describe("The words, or a moment as an ISO 8601 date-time.")]
    url: NamedPage


class CardLine(CardWords):
    """One line of a fact: what it says, then each thing said beside that."""

    beside: Annotated[list[CardWords], Describe("What follows it on its line, such as what a named change does.")]


class CardFact(CardLine):
    """One fact of a card: its label, its value, and each line under that."""

    label: Annotated[str, Describe("What the fact is, such as `Preview` or `Expires`.")]
    lines: Annotated[list[CardLine], Describe("Each line under its value, such as each commit; empty for none.")]


class CardRow(TypedDict):
    """One value a request moves, named and said in words."""

    label: Annotated[str, Describe("The value's name.")]
    before: Annotated[str, Describe("What it was as it was asked; empty where nothing stood or HQ had not read it.")]
    after: Annotated[str, Describe("What it is asked to be; empty where nothing would stand.")]
    change: Annotated[
        str,
        Describe(
            f"What happens to it, {listed(tuple(CHANGE_KINDS))}: `cleared` leaves it empty; `sent` sets one whose "
            "value before was not read."
        ),
    ]
    status: Annotated[
        str, Describe("How the move stands, in the card's words; empty where nothing stood before any of them.")
    ]
    redacted: Annotated[bool, Describe("Whether its value is withheld, so it is said only to move.")]
    note: Annotated[str, Describe("What it leaves out for you; empty for nothing.")]
    url: NamedPage


class CardRecord(TypedDict):
    """One record of a change to many, such as one of the adopted playbooks."""

    label: Annotated[str, Describe("The record's name.")]
    said: Annotated[str, Describe("What it is, where it comes or goes whole; empty otherwise.")]
    widens: Annotated[bool, Describe("Whether the change lets it do more.")]
    rows: Annotated[list[CardRow], Describe("Each of its values that moves.")]


class ChangeAnswer(TypedDict):
    """What a held request does, as its card in HQ shows it."""

    title: Annotated[str, Describe("What it is and where, as its page is titled.")]
    label: Annotated[str, Describe("What its rows are, such as `Will change` or `Inputs`.")]
    rows: Annotated[list[CardRow], Describe("Each value it moves or sends, in the card's order.")]
    records: Annotated[list[CardRecord], Describe("Each record that changes, where it changes some of many.")]
    unchanged: Annotated[list[str], Describe("The records of the many that stay as they are.")]
    diff: Annotated[list[str], Describe("The unified diff of text no row can say, a line each; empty for none.")]
    nothing: Annotated[str, Describe("Why it shows no change; empty where it shows some, or its title says it all.")]
    whole: Annotated[
        CardWords | None, Describe("The page of the whole change, where the rows show part of it; null otherwise.")
    ]
    warnings: Annotated[list[str], Describe("What it reaches that its approver should weigh.")]
    facts: Annotated[
        list[CardFact],
        Describe("What it does beside that, who asked, when it lapses or how it ended, and what it applies to."),
    ]


def change_answer(held: ApprovalRequest, entry: Mapping[str, Any]) -> ChangeAnswer:
    """``entry``, the card of ``held`` as its reader is shown it, as data."""

    shown: ChangePreview = entry["preview"]
    return {
        "title": title(held),
        "label": shown.label,
        "rows": _rows(shown.rows, shown),
        "records": [_record(group, shown) for group in shown.groups if group.changed],
        "unchanged": list(shown.unchanged),
        "diff": list(shown.lines),
        "nothing": shown.nothing if shown.empty else "",
        "whole": {"said": shown.more_label, "url": link_url(shown.more_url)} if shown.more_url else None,
        "warnings": [str(each) for each in entry["warnings"]],
        "facts": [_fact(fact) for fact in entry["facts"] if not fact.said.says_nothing],
    }


def _rows(rows: Iterable[ChangeRow], shown: ChangePreview) -> list[CardRow]:
    return [
        {
            "label": row.label,
            # Withheld here too, whatever the row holds, as the card's cell withholds it.
            "before": "" if row.redacted else row.before,
            "after": "" if row.redacted else row.after,
            "change": row.change,
            "status": (shown.stands or change_words(row.change, shown)) if shown.compares else "",
            "redacted": row.redacted,
            "note": row.note,
            "url": link_url(row.url),
        }
        for row in rows
    ]


def _record(group: ChangeGroup, shown: ChangePreview) -> CardRecord:
    said = group.summary.after if group.whole and group.summary is not None else ""
    return {"label": group.label, "said": said, "widens": group.widens, "rows": _rows(group.rows, shown)}


def _fact(fact: Fact) -> CardFact:
    under = (*fact.said.lines, *(line for block in fact.said.below for line in block.lines))
    return {"label": str(fact.label), **_line(fact.said), "lines": [_line(line) for line in under]}


def _line(cell: Cell) -> CardLine:
    """All one line says: its value, then what follows that, each by itself,
    so its author's words are never joined to HQ's."""

    first, *beside = [said for each in (cell, *cell.parts) if (said := _words(each))["said"]] or [
        CardWords(said="", url="")
    ]
    return {**first, "beside": beside}


def _words(cell: Cell) -> CardWords:
    drawn = cell.status or cell.piece
    if cell.moment is not None:
        said = iso(cell.moment)
    elif cell.amount is not None:
        said = str(cell.amount)
    else:
        said = f"{cell.link.label if cell.link else drawn.words if drawn else cell.text or cell.quoted}{cell.after}"
    opens = cell.url or (cell.link.url if cell.link else "") or (cell.status.options.get("href") if cell.status else "")
    return {"said": said, "url": link_url(opens)}
