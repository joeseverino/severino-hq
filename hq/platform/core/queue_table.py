"""The queue as a declared table (``WORK_QUEUE``'s rules): a row per item,
its family folded under a row of its own, each said once by its decision
(``application.decisions``)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from django.utils.text import slugify

from hq.platform.application import action_items
from hq.platform.application.action_links import offer, read_now
from hq.platform.application.asks import Ask, Standing, read_ask
from hq.platform.application.cadence import CONTROLLER_REFRESH, ControllerSweepCommand
from hq.platform.application.decisions import decision
from hq.platform.application.derived_inputs import region
from hq.platform.application.display_words import Code
from hq.platform.application.findings.derived import rule_of
from hq.platform.application.findings.rules import rule_origin
from hq.platform.application.findings.told import Told
from hq.platform.application.labels import Listed
from hq.platform.application.moments import moment
from hq.platform.application.pages import PageAction
from hq.platform.application.pieces import Partial
from hq.platform.application.quoted import Quoted
from hq.platform.application.routes import reverse
from hq.platform.application.security import Principal
from hq.platform.application.tables import Below, Cell, DataTable, Fact, Field, Group, Piece, Row, Said, codes
from hq.platform.application.tone import Tone
from hq.platform.application.ui import ended
from hq.platform.application.url_query import with_query
from hq.platform.core.included_queue import ICON_LINKS, INSIGHT_FACTS, OPERATOR_STEPS
from hq.platform.core.templatetags.action_tags import remedies, triage
from hq.platform.core.templatetags.value_tags import _is_this_page

_COLUMNS = (Field("Item"),)
# A queue's rows are the rest of what a part says, each sizing its own controls.
_QUEUE: dict[str, Any] = {"headed": False, "controls_per_row": True}


def _shaped(where: Where) -> dict[str, Any]:
    """The queue's table options, the cut drawn away from the queue (``glance``) marked so."""

    return {**_QUEUE, "data": {"line": "flat", **({"glance": ""} if where.glance else {})}}


@dataclass(frozen=True, slots=True)
class Where:
    """Where the queue is drawn: under a domain's own heading (``grouped``),
    on the page of the thing it is about (``here``), where the reader sorts
    their own queue (``triage``), away from the queue (``glance``), and, on
    a page holding several, the id its families' rows keep apart (``prefix``)
    with the address that dismisses a family whole (``aside_url``), the words
    the heading over its rows says already (``heading``), and the keys of the
    rows whose own address says what raised them (``dashboard.rows_by_key``);
    any other row carries it."""

    grouped: bool = False
    here: bool = False
    triage: bool = False
    glance: bool = False
    prefix: str = ""
    aside_url: str = ""
    heading: str = ""
    answered: frozenset[str] = frozenset()


def table(context: Any, items: Iterable[Told], where: Where, *, fold: bool = False) -> DataTable:
    """The queue drawn whole: its entries, a family folded under its name when ``fold``."""

    found = action_items.families(list(items), fold=fold)
    return DataTable("Queue", _COLUMNS, tuple(_entries(context, found, where)), **_shaped(where))


def in_groups(context: Any, groups: Iterable[Any], where: Where, *, titled: bool = True) -> DataTable:
    """The queue under what each item asks (``action_items.by_doing``), a
    group each, headed with its count unless the card around it is."""

    # Untitled, a lone group's words head the section around it.
    bodies = tuple(
        Group(
            group["label"] if titled else "",
            tuple(_entries(context, group["entries"], replace(where, heading=group["label"]))),
            counted=True,
        )
        for group in groups
    )
    return DataTable("Queue", _COLUMNS, groups=bodies, **_shaped(where))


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
    """A family's row: what kind, how many and how bad, what is inside, and
    the press its items share, else none: each item offers its own."""

    severity = entry["severity"]
    css = "is-mark" if _marked(severity, where) else "is-mark visually-hidden"
    words = Tone(severity).urgency
    mark = Cell.toned(words, "", css=css, tip=words)
    gist = Cell(entry["summary"], shows="gist", data={"attention-detail": ""})
    name = Cell(
        entry["family"], lead=True, count=len(entry["items"]), fold=True, parts=Listed(mark, gist, join="spaced")
    )
    lead = tuple(remedies(context, entry["lead"]))
    return Row(
        (name,),
        actions=lead,
        # With no press its items share, the row is its fold alone: each item
        # says its own step and is dismissed on its own.
        put_away=away if lead else None,
        folds=family,
        heads=True,
        data={"queue-family": ""},
    )


def _rows(context: Any, items: Iterable[Told], where: Where, *, folded: str = "") -> Iterable[Row]:
    for entry in items:
        item = decision(entry, here=where.here)
        # On its own thing's page a dismissed item still says all it says, and is brought back on the queue's.
        away = triage(item, sorts=where.triage and not (item["dismissed"] and where.here))
        title = _title(context, item, where)
        if item["dismissed"] and away:
            yield Row((title,), put_away=away, id=_id(item, where), data={"attention-item": ""}, folded=folded)
            continue
        row = _id(item, where)
        offers = tuple(remedies(context, item["actions"]))
        # A row with nothing to press or open copies the command a person runs by hand.
        copied = item if offers else _copied(item, f"{row}-command")
        if copied is not item:
            item, offers = copied, (PageAction.copy(f"{row}-command"),)
        yield Row(
            (_said(item, title, where, _refused(offers)),),
            actions=offers,
            put_away=away,
            id=row,
            # A row HQ is acting on is drawn again as that work moves, until it ends.
            data={
                "attention-item": "",
                # What raised it opens from its row, asked for there unless the row carries it (app.js).
                "origin": with_query(reverse("action_item_origin"), {"key": item["key"]})
                if item["key"] in where.answered
                else "",
                **region("queue", bool(item.get("under_way"))),
            },
            folded=folded,
        )


def _copied(item: dict[str, Any], box: str) -> dict[str, Any]:
    """``item`` with its first command a person runs by hand drawn in the box
    ``box``, which its row's one control then copies, where it offers nothing
    else; ``item`` itself where it has none."""

    steps = item["steps"]
    first = next((at for at, step in enumerate(steps) if step["kind"] == "run"), None)
    if first is None:
        return item
    return {**item, "steps": [{**step, "copied": box} if at == first else step for at, step in enumerate(steps)]}


def _id(item: Mapping[str, Any], where: Where) -> str:
    # A row that follows its work is found by its id in each answer, the
    # one that ends it included; a page holding several queues keeps them apart.
    return item["anchor"] if where.triage or not where.prefix else f"{where.prefix}-{item['anchor']}"


def _title(context: Any, item: Mapping[str, Any], where: Where) -> Cell:
    """What is wrong, linked to the thing it is about, or to the row's own
    page away from the queue; plain on that thing's own page, which says it
    without naming the thing again."""

    # A row of work leads to the work itself, from anywhere it is drawn but its own page.
    work = _of_work(item)
    url = item["page"] if where.glance and not work else "" if where.here and not work else item["href"]
    if work and _is_this_page(context, url):
        url = ""
    words = item["claim"] if _is_this_page(context, (item.get("subject") or {}).get("url", "")) else item["title"]
    return Cell(words, url, role="prose", lead=True, data={"attention-title": "", **({"work": ""} if work else {})})


def _refused(offers: tuple[PageAction, ...]) -> frozenset[str]:
    """Why the row's presses are refused, which their panels say (``drawn_tables``)."""

    return frozenset(ask.refusal for offer in offers if (ask := offer.asked) is not None and ask.refusal)


def _said(item: Mapping[str, Any], title: Cell, where: Where, refused: frozenset[str]) -> Cell:
    """The row's line (its title, its urgency, what HQ read of it and how
    old its reading is), and what its open line holds."""

    quiet = where.glance or item.get("notice") or not _marked(item["tone"], where)
    mark = Cell.state(
        item["urgency"],
        css="is-mark visually-hidden" if quiet else "is-mark",
        tip=f"{item['urgency']}. {ended(_why(item))} ⌘-click for more.",
    )
    standing = Standing.of(stands) if (stands := item.get("standing")) else None
    # A step's own claim of its subject ("Renewal due") ends in the mark's words; a workflow's title never does.
    said_by_title = (
        standing is not None
        and item["claim"] != item["title"]
        and item["claim"].casefold().endswith(standing.label.casefold())
    )
    work = _of_work(item)
    # A row that says how its work stands says that alone. A row of work's latest word is cut to the room its line leaves,
    # whole in its title, only where the row links to the page that says it.
    line = [
        *(() if standing and standing.label else (mark,)),
        *((Cell(asker, muted=True),) if (asker := item.get("asked_by")) else ()),
        *((_mark_of(standing),) if standing and standing.label and not said_by_title else ()),
    ]
    late = Cell.reading(reading=item["late"]) if item.get("late") else None
    if detail := item["gist"]:
        cut = work and bool(title.url)
        # Its age follows as the next words, so what was read ends its sentence.
        words = ended(detail) if late else detail
        said = Cell(
            words,
            shows="gist",
            data={"attention-detail": "", **({"phrase": ""} if cut else {})},
            title=words if cut else "",
            cut=cut,
            parts=Listed(late, join="spaced"),
        )
        line.append(said)
    elif late:
        line.append(replace(late, shows="gist"))
    if item["key"] not in where.answered:
        line.append(Cell(piece=Piece(Partial.ORIGIN_PANEL, raised_by(item), words="")))
    # What the work does now, where its claim is not that work's own words, is said in its fold.
    doing = Cell(standing.note) if standing and standing.note and not item["says_its_work"] else None
    # Away from the queue a row of work folds nothing: what it did is its page's.
    below = () if where.glance and work else _below(item, refused, doing, where)
    return replace(title, parts=Listed(*line, join="spaced"), below=below)


def read_facts(read: Iterable[Mapping[str, Any]]) -> tuple[Fact, ...]:
    """What was read (``decisions._facts``): each label once, every value it was given beside it."""

    return tuple(Fact(fact["label"], Listed(*map(_read_value, fact["values"]), join="dots")) for fact in read)


def _read_value(value: Mapping[str, Any]) -> Said:
    if value["link"]:
        return value["link"]
    return Code(value["text"]) if value["code"] else moment(value["text"]) or Quoted(value["text"])


def _why(item: Mapping[str, Any]) -> str:
    """Why ``item`` is as urgent as it is, in its raiser's words, and what clears it."""

    why, clears = item.get("why", ""), item.get("clears", "")
    return f"{why} {ended(f'Clears once {clears}')}" if why and clears else why


def raised_by(item: Mapping[str, Any]) -> dict[str, Any]:
    """What a row's panel draws (``partials/_origin_panel.html``): why, then the
    domain, for a finding its rule and where that is declared, and the key."""

    rule = rule_origin(rule_of(item["key"]))
    facts = (
        Fact("Why", _why(item)),
        Fact("Domain", Quoted(item["source"])),
        *((Fact("Rule", Listed(rule["title"], Code(rule["rule"]), join="spaced")),) if rule else ()),
        *(
            (Fact("Severity", Cell.state(rule["severity"].urgency)), Fact("Defined at", Code(rule["where"])))
            if rule
            else ()
        ),
        Fact("Key", Code(item["key"])),
        *((Fact("Stands in for", codes(rule["subsumes"])),) if rule else ()),
    )
    return {"item": item, "facts": facts}


def _mark_of(standing: Standing) -> Cell:
    """How a row's step stands: its declared state's pill, as the work's own page draws it."""

    if (state := standing.mark) is not None:
        return Cell.state(state, standing.url)
    return Cell.toned(standing.label, standing.tone, standing.url)


def _of_work(item: Mapping[str, Any]) -> bool:
    """Whether ``item``'s row is a row of work: one a workflow's page is of, or whose step stands somewhere."""

    return bool(item.get("instance") or item.get("opens") or item.get("standing"))


def _marked(severity: str, where: Where) -> bool:
    """Whether a row draws its urgency: only an urgent one, and never under
    a heading that says it already."""

    return severity == "serious" and str(Tone(severity).urgency) != where.heading


def _below(item: Mapping[str, Any], refused: frozenset[str], doing: Cell | None, where: Where) -> tuple[Below, ...]:
    """What the work on it does now, what was read, what to do and why it
    cannot be done here (unless a refused press says it), and the pages that
    help. Where no heading names it, the area it is in ends what was read."""

    lines = []
    if item["advice"]:
        lines.append(Cell(item["advice"]))
    if item["steps"]:
        lines.append(Cell(piece=Piece(Partial.OPERATOR_STEPS, {"steps": item["steps"]}, words=OPERATOR_STEPS.about)))
    if item["reason"] and item["reason"] not in refused:
        lines.append(Cell(item["reason"], data={"attention-reason": ""}))
    if item.get("links"):
        lines.append(Cell(piece=Piece(Partial.ICON_LINKS, {"links": item["links"]}, words=ICON_LINKS.about)))
    facts = read_facts(item["facts"])
    if (doing or facts or lines) and not where.grouped:
        facts += (Fact("Area", Quoted(item["source"])),)
    read = [Cell(piece=Piece(Partial.INSIGHT_FACTS, {"facts": facts}, words=INSIGHT_FACTS.about))] if facts else []
    lines = [*([doing] if doing else []), *read, *lines]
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

    def named(each: str) -> tuple[str, ...]:
        return tuple(dict.fromkeys(one for read in asked for one in read.get(each, ())))

    wanted = (
        ControllerSweepCommand(every_connection=True)
        if every
        else ControllerSweepCommand(connection_refs=named("connection_refs"), kinds=named("kinds"))
    )
    read = offer(read_now(wanted), principal)
    if read is None:
        return None
    return read_ask(CONTROLLER_REFRESH.words(), with_query(read.url, {"next": here}), title=read.reason)
