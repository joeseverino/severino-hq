"""A page's sections as its view returns them (``application.page_body``),
each drawn by what it holds, so no page writes one's markup."""

from collections.abc import Iterable
from dataclasses import replace
from typing import Annotated, Any, assert_never

from django import template
from django.template.context import Context
from django.utils.html import conditional_escape
from django.utils.safestring import SafeString

from hq.platform.application.command_routes import declared_runs
from hq.platform.application.describe import Describe
from hq.platform.application.findings.told import Told
from hq.platform.application.page_body import (
    Asked,
    Band,
    Body,
    Change,
    Checks,
    Confirm,
    Empty,
    Filters,
    Form,
    History,
    Notice,
    Part as PagePart,
    Problems,
    Readout,
    Section,
    Split,
    Steps,
    Switch,
    Way,
    Words,
    arranged,
    saying,
    shares,
)
from hq.platform.application.page_parts import href
from hq.platform.application.pages import DENIED, PageAction, PageDialog, runs_here
from hq.platform.application.printable import format_html
from hq.platform.application.security import opened_from
from hq.platform.application.tables import Cell, DataTable, Piece, Region, Said
from hq.platform.application.url_query import with_query
from hq.platform.application.where_it_runs import named_links
from hq.platform.core.drawn_values import Drawing, as_read, block, joined, lone_link, safe, value_html
from hq.platform.core.part_examples import pages
from hq.platform.core.template_parts import Part, Purpose, enclosed, placed, slotted
from hq.platform.core.templatetags.action_tags import button
from hq.platform.core.templatetags.change_tags import CHANGE_TABLE
from hq.platform.core.templatetags.facts_tags import FACTS
from hq.platform.core.templatetags.filter_tags import FILTER_BAR
from hq.platform.core.templatetags.frame_tags import BUTTON_ROW, CARD, STEPS, muted
from hq.platform.core.templatetags.history_tags import HISTORY_TABLE
from hq.platform.core.templatetags.ladder_tags import CHECK_LADDER, CHECK_RUNG
from hq.platform.core.templatetags.layout_tags import LAYOUT
from hq.platform.core.templatetags.list_tags import LIST
from hq.platform.core.templatetags.notice_tags import NOTICE
from hq.platform.core.templatetags.part_tags import framed, unique_id
from hq.platform.core.templatetags.select_tags import SELECT
from hq.platform.core.templatetags.switch_tags import CHOICE, SWITCH
from hq.platform.core.templatetags.table_tags import DATA_TABLE
from hq.platform.core.templatetags.value_tags import data_attributes
lazy from hq.platform.core.writes import PostedOnce

register = template.Library()


def _line(said: Said, context: Context) -> SafeString:
    """A value and what follows it, on one line."""

    cell = Cell.saying(said)
    drawing = Drawing.of(context, (cell,))
    return joined(cell, value_html(cell, None, drawing), cell.parts, None, drawing)


def status_line(
    context: Any, parts: Annotated[Iterable[Said], Describe("Each part of the line, a value.")]
) -> SafeString:
    """How a page's thing stands (``STATUS_LINE``'s rules)."""

    held = [cell for each in parts if not (cell := Cell.saying(each)).says_nothing]
    items = (
        safe("<li", data_attributes(cell.data), ">", _line(replace(cell, data={}), context), "</li>") for cell in held
    )
    return enclosed(LIST, safe(*items), kind="dots", muted=True) if held else SafeString("")


def _said(cell: Cell, context: Context) -> SafeString:
    """A value standing alone: a paragraph, the run of a fitted one, or the drawing it is."""

    if cell.fit or cell.piece:
        return block((cell,), None, Drawing.of(context, (cell,)))
    line = _line(replace(cell, muted=False, data={}), context)
    if cell.muted and not lone_link(cell, tuple(cell.parts)):
        return muted(
            line, element="p", **{f"data_{name.replace('-', '_')}": of or True for name, of in cell.data.items()}
        )
    return safe("<p", data_attributes(cell.data), ">", line, "</p>")


def _presses(presses: Iterable[Any], context: Context, look: str = "") -> SafeString:
    """Each press its reader may make, quiet unless it keeps its box, or is drawn in a look of its own or in ``look``."""

    drawing = Drawing(context)
    drawn = (
        drawing.included(
            "partials/_page_action.html",
            action=press,
            extra=look or ("compact" if press.look or press.boxed else "ghost compact"),
        )
        for press in presses
        if press is not None
    )
    return safe(*(part for each in drawn for part in (each, " ")))


def _body(body: Body, heading: str, context: Context) -> SafeString:
    """One body of the section under ``heading``, drawn by the part of its kind."""

    match body:
        case tuple():
            return placed(FACTS, context, items=body)
        case Band():
            if body.size == "line":
                return placed(FACTS, context, items=body.facts, layout="inline")
            return placed(FACTS, context, items=body.facts, layout="band", size=body.size)
        case Switch():
            choices = (
                placed(
                    CHOICE,
                    context,
                    content=conditional_escape(each.label),
                    url=each.url,
                    current=each.current,
                    count=each.count,
                    note=each.note,
                    mark=each.mark,
                )
                for each in body.choices
            )
            return placed(SWITCH, context, content=safe(*choices), label=body.label)
        case DataTable():
            return placed(DATA_TABLE, context, body)
        case History():
            return placed(HISTORY_TABLE, context, heading, body.groups, hide_who=body.hide_who)
        case Steps():
            return placed(STEPS, context, of=body.of, listed=body.offered)
        case Readout():
            return as_read(body.text)
        case Words():
            return Drawing(context).included("partials/_linked_text.html", parts=named_links(body.text))
        case Notice():
            # Its words are why a refused press is, so that one says no reason of its own.
            refused = next((press for press in body.presses if press is not None and press.refusal), None)
            presses = _presses((press for press in body.presses if press is not refused), context, "compact")
            each_said = (Cell.saying(each) for each in (body.said if isinstance(body.said, tuple) else (body.said,)))
            cells = [cell for cell in each_said if cell.piece or not cell.says_nothing]
            said = [_line(cell, context) for cell in cells]
            one_line = len(cells) == 1 and not (body.title or cells[0].piece)
            if one_line:
                # One line takes its presses on the line.
                said, presses = [safe(*said, " ", presses)], safe()
            if cells and all(cell.url for cell in cells):
                # A link alone is an item, never words to underline it among: several are marked as a list's are.
                items = safe(*(safe("<li>", line, "</li>") for line in said))
                said = [enclosed(LIST, items, kind="prose" if len(cells) > 1 else "down")]
            elif not one_line:
                # A drawing, a command to copy say, is no line of words.
                said = [
                    line if cell.piece else safe("<p>", line, "</p>") for cell, line in zip(cells, said, strict=True)
                ]
            asks = ("<p>", presses, "</p>") if presses else ()
            return placed(NOTICE, context, content=safe(*said, *asks), title=body.title, tone=body.tone, press=refused)
        case Empty():
            return Drawing(context).included(
                "partials/_empty_state.html",
                why=body.why,
                remedy=body.remedy,
                **{"message" if isinstance(body.said, str) else "absent": body.said},
            )
        case Form():
            back = _back(body.cancel, context)
            return Drawing(context).included(
                "partials/_form.html",
                form=body.of,
                verb=_verb(body),
                cancel_url=back or body.cancel,
                # A press kept to be sent again (``KeptForm``) holds its own.
                next="" if body.method == "get" or "next" in body.of.fields else back,
                note=body.note,
                method=body.method,
                fields=body.fields,
                action=body.action,
                hooks=body.hook,
                submit=body.submit or _withheld(body, context),
                choice_field=body.switch[0],
                choices=body.switch[1],
                holds=safe(*(_body(each, heading, context) for each in body.holds)),
                bar=body.bar,
            )
        case Way():
            return Drawing(context).included("core/_route.html", route=body.route)
        case Change():
            return placed(CHANGE_TABLE, context, body.of)
        case Asked():
            return _asked(body, heading, context)
        case Checks():
            rungs = safe(*(placed(CHECK_RUNG, context, result=result) for result in body.results))
            return placed(CHECK_LADDER, context, content=rungs)
        case Cell():
            return _said(body, context)
        case Piece():
            return Drawing(context).included(body.partial, **body.context)
        case Section():
            return _section(body, context)
    assert_never(body)


def _withheld(form: Form, context: Context) -> PageAction | None:
    """The verb of a form its reader may not send, or whose command would be
    refused whatever it holds, refused as any press is: what is posted to a
    page runs what the page's view declares it ``runs``, its ``press``."""

    if "view" not in context or form.method != "post" or form.action:
        return None
    view = context["view"]
    runs = declared_runs(view)
    if runs and not any(runs_here(name) for name, _variant in runs):
        return PageAction(form.verb, "", refusal=DENIED["body"])
    press = view.press(form.of) if isinstance(view, PostedOnce) else None
    refused = press.refused if press is not None else None
    return PageAction(form.verb, "", refusal=refused.said, fix_url=refused.fix_url) if refused is not None else None


def _verb(form: Form) -> str | SafeString:
    """What a form's button says. One whose words turn with what its fields hold (one that says what
    changing it does is edited, its box asks for a preview) holds each, and the stylesheet shows the
    one that is so in the width of the widest (forms.css)."""

    marks = [vars(field) for field in form.of.fields.values()]
    words = {"drawn": form.verb}
    if any("change_effect" in each for each in marks):
        words["changed"] = "Save and apply"
    for each in marks:
        if "previews" in each:
            words["drawn"], words["preview"] = each["previews"]
    if len(words) == 1:
        return form.verb
    drawn = (format_html('<span data-says="{}">{}</span>', when, said) for when, said in words.items())
    return safe(format_html('<span class="form-verb" data-words="{}">', "\n".join(words.values())), *drawn, "</span>")


def _asked(asked: Asked, heading: str, context: Context) -> SafeString:
    """What a fold holds, or, until it is opened, the region that asks for it:
    a link to the page with it open where no script runs."""

    # A page a dialog shows too is asked by its own address, wherever it stands.
    here = context["request"].path if getattr(context.get("view"), "panel", "") else ""
    region = format_html('<div id="{0}" data-fragment="{1}" data-fragment-name="{0}"', asked.name, here)
    if asked.body is not None:
        return safe(region, ">", *(_body(each, heading, context) for each in asked.bodies), "</div>")
    opened = with_query(here, {"open": asked.name}, fragment=asked.name)
    waits = format_html(
        ' data-fragment-load data-fragment-failure="{}" data-fragment-fallback="{}"', asked.failure, opened
    )
    return safe(region, waits, ">", format_html("<a{}>{}</a>", href(opened), asked.words), "</div>")


def _opened(context: Context) -> list[str]:
    """The folds the page's address opens."""

    request = context.get("request")
    return request.GET.getlist("open") if request else []


def _section(section: Section, context: Context) -> SafeString:
    """A section in its frame."""

    match section.bodies:
        case () if section.asks:
            return format_html(
                '<div id="{0}" data-fragment data-fragment-name="{0}" data-fragment-asks="{1}"></div>',
                section.id,
                section.asks if section.asks == "nothing" else "",
            )
        case (Piece(context={"heading": _}) as part,):
            # Its part writes the heading, over frames of its own.
            return _body(part, section.heading, context)

    def parts() -> dict[str, str]:
        whole = [body.whole for body in section.bodies if isinstance(body, History) and body.whole]
        said, presses = _aside(section.aside, context), _presses(section.presses, context)
        if section.menu:
            more = unique_id(context, f"{section.id}-more")
            presses += Drawing(context).included("partials/_page_head.html#menu", id=more, rest=section.menu)
        return {
            "body": _bodies(section, context),
            "aside": safe(said, " " if said and presses else "", presses),
            "foot": format_html("Every row in the <a{}>audit log</a>", href(whole[0])) if whole else "",
        }

    return framed(
        context,
        section.heading,
        parts,
        moment=section.moment,
        when=section.when,
        id=unique_id(context, section.id),
        counts=section.counts,
        lede=section.lede,
        fold=section.folded,
        open=section.opened
        or section.id in _opened(context)
        or any(isinstance(body, Asked) and body.body is not None for body in section.bodies),
        more_label=section.more or "",
        more_url=section.more.href if section.more else "",
        # Asked for by its own name, which a record's page answers with it alone.
        data={"fragment_live": section.follows, "fragment_name": section.follows and section.id}
        | ({section.hook: True} if section.hook else {})
        | (_turned(section.id) if section.turns else {})
        | ({"fragment": True, "fragment_name": section.id, "fragment_asks": section.asks} if section.asks else {}),
    )


def _turned(name: str) -> dict[str, Any]:
    """What a part turned in place is asked for and found by (fragment.js)."""

    return {"fragment": True, "fragment_name": name, "fragment_links": True, "fragment_history": "replace"}


def _aside(said: Said, context: Context) -> SafeString:
    """What is said beside a heading: a line of words, or the drawing it is."""

    cell = Cell.opening(said)
    if cell.says_nothing and cell.piece is None:
        return SafeString("")
    line = _line(cell, context)
    return line if cell.piece else safe("<span>", line, "</span>")


def _bodies(section: Section, context: Context) -> SafeString:
    """What is open about a section's part, then each of its bodies."""

    drawn = [_body(body, section.heading, context) for body in section.bodies]
    if section.problems:
        drawn.insert(0, Drawing(context).included("partials/_problems.html#rest", rest=section.problems))
    return safe(*drawn)


def _filters(bar: Filters, context: Context) -> SafeString:
    """What narrows a page's list: its selects fold beside its search, and stand where it has none."""

    selects = (
        placed(SELECT, context, each.name, each.options, chosen=each.chosen, label=each.label, every=each.every)
        for each in bar.selects
    )
    return placed(
        FILTER_BAR,
        context,
        **{"choices" if bar.search else "content": safe(*selects)},
        summary=_line(bar.says, context),
        search=bar.search,
        query=bar.query,
        autofocus=bar.asks,
        verb="Search" if bar.asks else "",
        filtered=bar.filtered,
        clear=bar.clear,
        shown=bar.shown,
        total=bar.total,
        keep=bar.keep,
    )


def _way_on(part: Confirm, context: Context) -> SafeString:
    """The press that does it, then the way back."""

    does = _presses((part.press,), context, " ")
    back = _back(part.cancel, context) or part.cancel
    return safe(does, button(context, "Cancel", back, look="ghost") if does else button(context, "Back", back))


def _back(home: str, context: Context) -> str:
    """The page the form being drawn was opened from, "" for none or for a form with no way back."""

    request = context.get("request")
    return opened_from(request, home) if home and request is not None else ""


def _part(part: PagePart, context: Context, problems: Iterable[Told], headed: Section | None) -> SafeString:
    """One part of a page, whose title already heads ``headed``: its own heading is said only aloud."""

    match part:
        case Section() if part is headed or part.names_itself:
            return placed(
                CARD, context, content=_bodies(part, context), id=unique_id(context, part.id), label=part.heading
            )
        case Section():
            return _section(part, context)
        case Split():
            beside = safe(*(_section(each, context) for each in part.beside if each.bodies))
            companion = placed(LAYOUT, context, content=beside, aside=True) if beside else ""
            # What turns takes the sections beside it along, so the row they stand in is what is asked for.
            main, turned = part.main, {}
            if isinstance(main, Section) and main.turns:
                turned = {"id": unique_id(context, main.id)} | {
                    f"data_{name}": of for name, of in _turned(main.id).items()
                }
                main = replace(main, turns=False)
            return placed(
                LAYOUT, context, content=safe(_part(main, context, (), None), companion), kind="split", **turned
            )
        case Problems():
            return Drawing(context).included("partials/_problems.html", problems=problems)
        case Filters():
            return _filters(part, context)
        case Form():
            return placed(CARD, context, content=_body(part, "", context), data_frame="form")
        case Confirm():
            asked = (field.as_field_group() for field in part.asks) if part.asks and part.press else ()
            row = placed(BUTTON_ROW, context, content=_way_on(part, context))
            told = (_body(each, "", context) for each in part.said)
            return placed(CARD, context, content=safe(*told, *asked, row))
        case Cell():
            return _said(replace(part, muted=True), context)
        case Empty(remedy=None):
            return _body(replace(part, remedy=getattr(context.get("page"), "remedy", None)), "", context)
        case DataTable() if not (part.things or part.region["remedy"]):
            filled = Region(**{**part.region, "remedy": getattr(context.get("page"), "remedy", None)})
            return _body(replace(part, region=filled), "", context)
        case Switch() | Notice() | Piece() | DataTable() | Empty():
            return _body(part, "", context)
    assert_never(part)


# What stands over what a page holds, which its title still heads.
_STANDING_OVER = (Problems, Notice, Switch, Filters, Cell)


def page_sections(
    context: Any,
    items: Annotated[Iterable[PagePart | Asked], Describe("The page's whole body, each a `page_body.Part`.")],
    *,
    problems: Annotated[Iterable[Told], Describe("The open problems of what the page is about.")] = (),
    alone: Annotated[bool, Describe("One section or what one asks for, by itself.")] = False,
    under: Annotated[bool, Describe("Under what the page is, so its title heads none of them.")] = False,
) -> SafeString:
    """A page's body, laid out by what each section holds (``PAGE_SECTIONS``'s rules)."""

    if alone:
        return safe(
            *(
                _asked(each, "", context) if isinstance(each, Asked) else _part(each, context, (), None)
                for each in items
            )
        )
    held = saying(each for each in items if not isinstance(each, Asked))
    title = getattr(context.get("page"), "title", "")
    # What a page opens on: a section after the table or the chart it is opened for keeps its heading.
    opening = next((each for each in held if not isinstance(each, _STANDING_OVER)), None)
    headed = None if under or not isinstance(opening, Section) else opening
    if headed and not (headed.sums_up or headed.heading == title):
        headed = None
    if Problems() not in held:
        # What sums the thing up stands over what is wrong with it.
        held.insert(headed is held[0] and isinstance(headed.body, Band) if headed else 0, Problems())
    drawn: list[SafeString] = []
    runs = tuple(arranged(held))
    for run in runs:
        members = safe(*(_part(each, context, problems, headed) for each in run))
        # A section alone in its row is a card of the flow as one of several is.
        framed_run = isinstance(run[0], Section) or shares(run[0])
        drawn.append(placed(LAYOUT, context, content=members) if framed_run else members)
    bar = next((at for at, run in enumerate(runs) if isinstance(run[0], Filters)), None)
    if bar is not None:
        # Drawn again as the bar asks: what it narrows, and a switch over it, whose links and counts carry what it asks.
        drawn[bar + 1 :] = [
            safe(
                '<div data-table-results data-fragment-entries data-fragment-failure="Couldn\'t load results.">',
                *drawn[bar + 1 :],
                "</div>",
            )
        ]
        for at, run in enumerate(runs[:bar]):
            if isinstance(run[0], Switch):
                drawn[at] = safe("<div data-fragment-entries>", drawn[at], "</div>")
    # Each dialog a section's press opens, as the head's own are drawn by page.html.
    for dialog in dict.fromkeys(filter(None, map(_dialog, _pressed(held)))):
        with context.push(dialog=dialog):
            drawn.append(context.template.engine.get_template("page.html#dialog").render(context))
    return safe(*drawn)


def _pressed(parts: Iterable[PagePart]) -> Iterable[Any]:
    return (press for part in parts if isinstance(part, Section) for press in (*part.presses, *part.menu))


def _dialog(press: Any) -> PageDialog | None:
    return press.brought_dialog if isinstance(press, PageAction) else None


def page_bodies(
    context: Any, bodies: Annotated[Iterable[Body], Describe("Each body, a `page_body.Body`, one under another.")]
) -> SafeString:
    """What a dialog holds, under its own title (``PAGE_BODIES``'s rules)."""

    return safe(*(_body(each, "", context) for each in bodies))


PAGE_BODIES = Part(
    purpose=Purpose.FRAME,
    name="page_bodies",
    about="Bodies with no card of their own, as a dialog holds them.",
    rules="""
    A dialog's body is the `Body` parts a section takes, drawn one under another by
    `{% page_bodies body %}` inside the frame it already is (`partials/_modal.html`).
    """,
    function=page_bodies,
    example=pages.PAGE_BODIES,
)
slotted(PAGE_BODIES, library=register)


STATUS_LINE = Part(
    purpose=Purpose.FRAME,
    name="status_line",
    about="How a page's thing stands, on the line under its title.",
    rules="""
    A page says how its thing stands in `PageMixin.status`, each part a value: the state in its tone
    and since when, what it means, how old the reading is. The head draws them as one dots list, so a
    part wraps whole to the next line.
    """,
    function=status_line,
    example=pages.STATUS_LINE,
)
slotted(STATUS_LINE, library=register)


PAGE_SECTIONS = Part(
    purpose=Purpose.FRAME,
    name="page_sections",
    about="A page's whole body, from the sections its view returns.",
    rules="""
    A page is what its view's `body()` returns, drawn by `page.html`, the one template of every page, or on
    a list between its toolbar and its table. The page says what its thing holds, in the order it is read, and never how that sits: short
    sections in a row share it, and a fold, a wide table, a band, steps, a readout or a
    drawing takes one of its own (`Section.spans_row`). A run is of short sections or of drawings
    (a chart, `charted`, a calendar or a week's plan, and the lead figures that sum one up), never both
    (`page_body.shares`). A drawing given its `heading` is the whole section. The facts a page opens with
    stand under its title, their own heading only said aloud where nothing stands beside it and they are no fold,
    and what is wrong with the thing stands above them, or under them when they are a band, which sums
    it up; a page where neither holds places `Problems()` itself. Between sections may stand a
    `Switch` between its views, a `Notice` with the press that answers it and a value alone, a quiet line. A page that is one table
    is that `DataTable`, or the `Form` it is, which its title heads, a list something narrows has its `Filters` over it, and one with nothing to show is an `Empty`, filled by
    the page's own way unless it names one. What may be asked of a
    section, and what is open about its part of the thing, are its `presses` and `problems`, whose
    Refresh is the head's. A press is quiet beside its heading, unless what it does asks to be seen (`boxed`),
    and one rarely asked is behind its `menu`.
    What cannot be taken back is a `Confirm`: what it does, the one press that does it and the way back.
    One thing with what is beside it on a wide page is a `Split`.
    One that `follows` a read set is named in the page's `regions`, and is built alone when it is asked for.
    So is what a fold holds that costs a read of its own: `PageMixin.asked` draws the link that asks for it
    until the fold is opened.
    """,
    function=page_sections,
    example=pages.PAGE_SECTIONS,
    states=pages.PAGE_SECTIONS_STATES,
)
slotted(PAGE_SECTIONS, library=register)
