"""The queue as a declared table (``WORK_QUEUE``'s rules): a row per item,
its family folded under a row of its own, each said once by its decision
(``application.decisions``)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from django.utils.text import slugify

from hq.platform.application import action_items
from hq.platform.application.action_links import read_now_link
from hq.platform.application.asks import Ask, read_ask, said_in
from hq.platform.application.cadence import CONTROLLER_REFRESH
from hq.platform.application.decisions import decision
from hq.platform.application.derived_inputs import region
from hq.platform.application.pages import PageAction
from hq.platform.application.pieces import Partial
from hq.platform.application.security import Principal
from hq.platform.application.tables import Below, Cell, DataTable, Group, Piece, Row, TableColumn
from hq.platform.application.tone import Tone
from hq.platform.application.url_query import with_query
from hq.platform.core.included_queue import ICON_LINKS, INSIGHT_FACTS, OPERATOR_STEPS
from hq.platform.core.templatetags.action_tags import remedies, triage
from hq.platform.core.templatetags.status_tags import origin_tip
from hq.platform.core.templatetags.value_tags import _is_this_page

_COLUMNS = (TableColumn("Item"),)
# A queue's rows are the rest of what a part says, each sizing its own controls.
_QUEUE: dict[str, Any] = {"headed": False, "data": {"line": "flat"}, "controls_per_row": True}


@dataclass(frozen=True, slots=True)
class Where:
    """Where the queue is drawn: under a domain's own heading (``grouped``),
    on the page of the thing it is about (``here``), where the reader sorts
    their own queue (``triage``), away from the queue (``glance``), and, on
    a page holding several, the id its families' rows keep apart (``prefix``)
    with the address that dismisses a family whole (``aside_url``)."""

    grouped: bool = False
    here: bool = False
    triage: bool = False
    glance: bool = False
    prefix: str = ""
    aside_url: str = ""


def table(context: Any, items: Iterable[Mapping[str, Any]], where: Where, *, fold: bool = False) -> DataTable:
    """The queue drawn whole: its entries, a family folded under its name when ``fold``."""

    found = action_items.families(list(items), fold=fold)
    return DataTable("Queue", _COLUMNS, tuple(_entries(context, found, where)), **_QUEUE)


def by_domain(context: Any, groups: Iterable[Any], where: Where, *, titled: bool = True) -> DataTable:
    """The queue under its domains (``action_items.by_source``), a group
    each, headed by its domain unless the card around it is."""

    bodies = tuple(
        Group(
            group["label"] if titled else "",
            tuple(_entries(context, group["entries"], where)),
            counted=True,
            href=group.get("url") or "",
        )
        for group in groups
    )
    return DataTable("Queue", _COLUMNS, groups=bodies, **_QUEUE)


def _entries(context: Any, entries: Iterable[Mapping[str, Any]], where: Where) -> Iterable[Row]:
    for entry in entries:
        if not entry["folded"]:
            yield from _rows(context, entry["items"], where)
            continue
        family = slugify(f"{where.prefix}-{entry['id']}")
        away = triage(family=entry["id"], url=where.aside_url) if where.aside_url else triage(sorts=False)
        yield _family(context, entry, family, away, where)
        yield from _rows(context, entry["items"], where, folded=family)


def _family(context: Any, entry: Mapping[str, Any], family: str, away: Any, where: Where) -> Row:
    """A family's row: what kind, how many and how bad, what is inside, and the act its items share,
    else the way to its lead's own."""

    status = entry["status"]
    css = "is-mark" if status == "serious" else "is-mark visually-hidden"
    words = Tone(status).urgency
    mark = Cell.toned(words, "", css=css, tip=words)
    gist = Cell(entry["summary"], shows="gist", data={"attention-detail": ""})
    name = Cell(entry["family"], lead=True, count=len(entry["items"]), fold=True, parts=(mark, gist))
    lead = decision(entry["items"][0])
    return Row(
        (name,),
        actions=_offers(context, entry["lead"], lead, _id(lead, where)),
        put_away=away,
        folds=family,
        heads=True,
        data={"queue-family": ""},
    )


def _rows(context: Any, items: Iterable[Mapping[str, Any]], where: Where, *, folded: str = "") -> Iterable[Row]:
    for entry in items:
        item = decision(entry)
        away = triage(item, sorts=where.triage)
        title = _title(context, item, where)
        if item.get("aside"):
            yield Row((title,), put_away=away, id=_id(item, where), data={"attention-item": ""}, folded=folded)
            continue
        row = _id(item, where)
        yield Row(
            (_said(item, title, where),),
            actions=_offers(context, item["actions"], item, row),
            put_away=away,
            id=row,
            # A row HQ is acting on is drawn again as that work moves, until it ends.
            data={"attention-item": "", **region("queue", bool(item.get("under_way")))},
            folded=folded,
        )


def _offers(context: Any, actions: list[dict[str, Any]], lead: Mapping[str, Any], row: str) -> tuple[PageAction, ...]:
    """What a queue row offers: its ``actions`` to press, else a link to the
    ``row`` of ``lead``, which lands on it open (tables.js), in the words of
    what that row offers first: its own press, else its first step's short words."""

    if pressed := tuple(remedies(context, actions)):
        return pressed
    first = next((each["label"] for each in (*lead["actions"], *lead["steps"])), "")
    return (PageAction(first, f"#{row}", primary=True),) if first else ()


def _id(item: Mapping[str, Any], where: Where) -> str:
    # A row that follows its work is found by its id in each answer, the
    # one that ends it included; a page holding several queues keeps them apart.
    return item["anchor"] if where.triage or not where.prefix else f"{where.prefix}-{item['anchor']}"


def _title(context: Any, item: Mapping[str, Any], where: Where) -> Cell:
    """What is wrong, linked to the thing it is about, or to the row's own
    page away from the queue; plain on that thing's own page, which says it
    without naming the thing again."""

    url = item["page"] if where.glance else "" if where.here else item["href"]
    words = item["claim"] if _is_this_page(context, (item.get("subject") or {}).get("url", "")) else item["label"]
    return Cell(words, url, role="prose", lead=True, data={"attention-title": ""})


def _said(item: Mapping[str, Any], title: Cell, where: Where) -> Cell:
    """The row's line (its title, its urgency and what it means), what raised
    it, how old its reading is, and what its open line holds."""

    dialog = f"modal-{item['origin']['panel']}"
    quiet = where.glance or item.get("notice") or item["status"] != "serious"
    mark = Cell.state(
        item["urgency"],
        css="is-mark visually-hidden" if quiet else "is-mark",
        tip=origin_tip(item, "mark"),
        data={"origin": dialog},
    )
    # What raised it opens from its urgency, drawn on its line and never seen there.
    line = [mark, Cell(piece=Piece(Partial.ORIGIN_PANEL, {"item": item}, words=""))]
    if item.get("detail"):
        line.insert(1, Cell(item["detail"], shows="gist", data={"attention-detail": ""}))
    said = [] if where.grouped else [Cell(item["source"])]
    if late := item.get("late"):
        said.append(Cell.reading(reading=late))
    under = item.get("under_way")
    lines: tuple[Cell, ...] = _under_way(under, f"{item['claim']} {item.get('detail') or ''}") if under else ()
    if said:
        first, *rest = said
        lines = (
            *lines,
            replace(first, muted=True, parts=tuple(replace(each, dot=True) for each in rest)),
        )
    return replace(title, parts=tuple(line), lines=lines, below=_below(item))


def _under_way(standing: Mapping[str, Any], said: str) -> tuple[Cell, ...]:
    """How the work HQ does on it now stands, as every follower of it says
    it (``asks.Standing``): its state's word in its tone, linked to its page,
    then what it does, each where the row's claim and detail (``said``) do
    not already say it; no line where they say it all. Since when it stands
    so is among the row's facts."""

    note = standing["note"] if not said_in(standing["note"], said) else ""
    if not (note or standing["url"]) and said_in(standing["label"], said):
        return ()
    word = Cell.toned(standing["label"], standing["tone"], standing["url"])
    return (replace(word, parts=(Cell(note, dot=True),) if note else ()),)


def _below(item: Mapping[str, Any]) -> tuple[Below, ...]:
    """What was read, what to do and why it cannot be done here, and the pages that help."""

    lines = []
    if item["facts"]:
        lines.append(Cell(piece=Piece(Partial.INSIGHT_FACTS, {"facts": item["facts"]}, words=INSIGHT_FACTS.about)))
    if item["advice"]:
        lines.append(Cell(item["advice"]))
    if item["steps"]:
        lines.append(Cell(piece=Piece(Partial.OPERATOR_STEPS, {"steps": item["steps"]}, words=OPERATOR_STEPS.about)))
    if item["reason"]:
        lines.append(Cell(item["reason"], data={"attention-reason": ""}))
    if item.get("links"):
        lines.append(Cell(piece=Piece(Partial.ICON_LINKS, {"links": item["links"]}, words=ICON_LINKS.about)))
    return (Below("", tuple(lines)),) if lines else ()


def refresh(items: Iterable[Mapping[str, Any]], principal: Principal, here: str) -> Ask | None:
    """The one press over a queue that reads again what its rows rest on
    (each item's ``read_now``), then shows ``here`` anew; None when no row
    rests on a reading or its reader may not ask for one.

    A row never carries its own: the press asks, in one call, for every
    connection and kind the rows it stands over rest on, or for every
    connection where one of them does.
    """

    asked = [item["read_now"] for item in items if item.get("read_now")]
    if not asked:
        return None
    every = any(read.get("every_connection") for read in asked)
    read = read_now_link(
        principal,
        connection_refs=()
        if every
        else dict.fromkeys(ref for read in asked for ref in read.get("connection_refs", ())),
        kinds=() if every else dict.fromkeys(kind for read in asked for kind in read.get("kinds", ())),
        every_connection=every,
    )
    if read is None:
        return None
    return read_ask(CONTROLLER_REFRESH.words(), with_query(read.url, {"next": here}), title=read.reason, compact=True)
