"""Buttons: the one tag that draws every control that looks like one, and the posts it sends from anywhere on a page.

A page never writes a form for one button. HQ renders one post form, once, at
the end of base.html, and ``button`` with ``post`` names it in the button's ``form``
attribute with the button's own ``formaction``. The button therefore works
inside another form without belonging to it: HTML has no nested forms, and a
form written inside another silently detaches every control after it.
"""

from collections.abc import Iterable, Mapping
from typing import Annotated, Any
from urllib.parse import parse_qsl, urlsplit
lazy from dataclasses import asdict

from django import template
from django.template import Context
from django.template.loader import render_to_string
from django.utils.safestring import SafeString, mark_safe
lazy from django.contrib.auth.base_user import AbstractBaseUser
lazy from django.contrib.auth.models import AnonymousUser

from hq.platform.application.describe import Describe
from hq.platform.application.labels import ARROW
from hq.platform.application.printable import format_html, format_html_join, printed
from hq.platform.application.routes import reverse
from hq.platform.core.part_examples import tags
from hq.platform.core.template_literals import Reads
from hq.platform.core.template_parts import Example, Part, Purpose, answers, slotted
from hq.platform.core.templatetags.icon_tags import drawn
from hq.platform.core.templatetags.part_tags import unique_id
lazy from hq.platform.application import action_items, asks, decisions
lazy from hq.platform.application.action_links import Press, offer
lazy from hq.platform.application.asks import Ask, Standing
lazy from hq.platform.application.capabilities import capability_words
lazy from hq.platform.application.command_forms import CONFIRMATION
lazy from hq.platform.application.dashboard import QueueItem, gathered_rows, offered_rows, queue_pages
lazy from hq.platform.application.derived_inputs import region
lazy from hq.platform.application.page_parts import html_attributes
lazy from hq.platform.application.pages import PageAction, RecordPageMixin, offered_now
lazy from hq.platform.application.problems import problems_about
lazy from hq.platform.application.request.context import current as current_request
lazy from hq.platform.application.request.identity import signed_in
lazy from hq.platform.application.security import web_principal
lazy from hq.platform.application.tables import DataTable
lazy from hq.platform.application.tone import Phrase
lazy from hq.platform.application.ui import button_classes
lazy from hq.platform.application.url_query import with_query
lazy from hq.platform.application.workflow_contracts import ActionLink
lazy from hq.platform.core import live as live_reads, queue_table as queue_tables
lazy from hq.platform.core.templatetags.value_tags import (
    OUTSIDE_LINK,
    _request,
    is_this_page,
)
lazy from hq.platform.core.templatetags.write_tags import write_token

register = template.Library()

POST_FORM_ID = "hq-post"


@answers(register)
def confirmation_field() -> str:
    """``{% confirmation_field %}``: the field the shared form sends with every
    press, since a press is its own confirmation of what its command changes."""

    return CONFIRMATION


@register.filter
def row_value(item: dict[str, Any]) -> str:
    """``{{ item|row_value }}``: what a queue row's own button names, from its one owner."""

    return action_items.row_value(item)


@answers(register)
def triage(
    item: dict[str, Any] | None = None, *, sorts: object = True, family: str = "", url: str = ""
) -> PageAction | None:
    """``{% triage item sorts=triage as away %}``: the reader's own way to sort
    a queue row, Dismiss, or Restore once it is dismissed, posting the row's
    key; none where the queue is not the reader's to sort (``sorts``) or the
    row is not (``action_items.sortable``). With
    ``family`` and the part's dismiss ``url``, Dismiss of a whole family."""

    if not sorts or (item is not None and not action_items.sortable(item)):
        return None
    if family:
        # ``url`` is the part's own, whose query says which rows it shows.
        shown = dict(parse_qsl(urlsplit(url).query))
        return PageAction.command(action_items.SET_ASIDE, query={**shown, "family": family})
    if item is None:
        return None
    command = action_items.RESTORE if item.get("aside") else action_items.SET_ASIDE
    return PageAction.post(command, sends={"key": action_items.row_value(item)})


@answers(register, takes_context=True)
def queue_table(
    context: Context,
    items: Iterable[Mapping[str, Any]] | None = (),
    *,
    groups: Iterable[Any] | None = None,
    fold: object = False,
    grouped: object = False,
    here: object = False,
    triage: object = False,
    glance: object = False,
    prefix: str | None = "",
    aside_url: str | None = "",
    titled: object = True,
) -> DataTable:
    """``{% queue_table items ... as table %}``: the queue as its declared
    table (``queue_table.Where`` says each option), or with ``groups`` under
    what each item asks, for ``{% data_table %}`` to draw."""

    where = queue_tables.Where(
        grouped=bool(grouped),
        here=bool(here),
        triage=bool(triage),
        glance=bool(glance),
        prefix=prefix or "",
        aside_url=aside_url or "",
    )
    if groups is not None:
        return queue_tables.in_groups(context, groups, where, titled=titled not in (0, "0"))
    return queue_tables.table(context, items or (), where, fold=bool(fold))


@answers(register, takes_context=True)
def queue_refresh(
    context: Context, *lists: Iterable[Mapping[str, Any]] | None, groups: Iterable[Mapping[str, Any]] | None = ()
) -> Ask | None:
    """``{% queue_refresh items as refresh %}``: the one Refresh over the
    queue's rows (each list given, and ``groups``' rows), for the card that
    holds them to draw at its top (``queue_table.refresh``); none where
    nothing would be read."""

    request = _request(context)
    user = signed_in(request)
    if request is None or user is None:
        return None
    rows = [
        *(item for rows in lists for item in rows or ()),
        *(item for group in groups or () for item in group["items"]),
    ]
    return queue_tables.refresh(rows, web_principal(user), request.get_full_path())


@answers(register, takes_context=True)
def page_refresh(context: Context) -> Ask | None:
    """``{% page_refresh as refresh %}``: the head's one Refresh, which reads
    again what the rows of the page's cut of the queue rest on: those its
    view gathered (``problems``, every part's), else on a record's page, which
    draws its own (``{% open_problems %}``), those about its address; none on
    any other page."""

    request = _request(context)
    user = signed_in(request)
    if request is None or user is None:
        return None
    rows = context.get("problems")
    if rows is None and isinstance(context.get("view"), RecordPageMixin):
        rows = problems_about(request.path, web_principal(user))
    return queue_tables.refresh(rows, web_principal(user), request.get_full_path()) if rows else None


@register.filter
def families(items: Iterable[dict[str, Any]] | None, fold: object) -> list[dict[str, Any]]:
    """``{{ items|families:fold }}``: the queue's entries, a family folded under its name when ``fold``."""

    return action_items.families(list(items or ()), fold=bool(fold))


@register.filter
def decision(item: Mapping[str, Any]) -> dict[str, Any]:
    return decisions.decision(item)


@register.filter
def queue_entries(entries: Iterable[Mapping[str, Any]]) -> list[QueueItem]:
    """The entries ``plugin_attention_items`` gathers as the queue's rows, as
    the person the page is for is offered them."""

    rows, request = gathered_rows(entries, queue_pages()), current_request()
    return offered_rows(rows, web_principal(signed_in(request) or AnonymousUser()))


@register.filter
def offered_to(presses: Iterable[Press], user: AbstractBaseUser | AnonymousUser) -> list[ActionLink]:
    """``{{ presses|offered_to:user }}``: the links of those ``user`` may press."""

    reader = web_principal(user)
    return [link for press in presses if (link := offer(press, reader)) is not None]


@register.filter
def workflow_action(action: ActionLink | PageAction) -> PageAction:
    """An emitted ActionLink uses the same renderer as a page action, so one
    the command would refuse now is drawn unusable, saying why."""

    return PageAction.of(action)


@answers(register, takes_context=True)
def remedies(context: Context, actions: Iterable[ActionLink | PageAction] | None) -> list[PageAction]:
    """``{% remedies actions as shown %}``: the actions a page draws, each as a
    page action. A remedy is a way somewhere else, so one that leads only to
    the view it is drawn on is left out; a post still acts there. One its
    reader may not open is left out too (``pages.offered``). A box that holds
    remedies asks this first, so it is drawn only around a control."""

    shown = (workflow_action(action) for action in actions or ())
    return [
        action
        for action in shown
        if (action.method == "post" or not is_this_page(context, action.url)) and offered_now(action.url)
    ]


def offer_markup(offer: PageAction, *, look: str = "") -> SafeString:
    """The button ``button`` draws for ``offer``, for Python that builds a
    page's markup."""

    return _posting(offer.label, offer, classes=button_classes(look or offer.look))


def _posting(
    label: object,
    offer: object,
    *,
    classes: str,
    title: object = "",
    pressed: bool | None = None,
    hit: bool = False,
    context: Context | None = None,
) -> SafeString:
    """The one way HQ writes a button that posts: what ``offer`` sends, to
    where it sends it, through the shared form, or as a form of its own where
    it sends more than one value. The shared form carries the one value its
    button sends; each returns to the page it was pressed on unless what it
    sends names a ``next``."""

    if not isinstance(offer, PageAction) or offer.method != "post":
        raise template.TemplateSyntaxError(
            "A button posts only what an offer sends: PageAction.post or command, or a RowOrder's or RowMark's press."
        )
    if offer.refusal:
        raise template.TemplateSyntaxError(
            f"{offer.label} is refused, so the ask part draws it, saying why: partials/_page_action.html."
        )
    # The button sends the first value, and a form of its own the rest; the
    # shared form sends its own ``next``.
    (name, value), *rest = offer.sends.items() or [("", "")]
    if name == "next":
        (name, value), rest = ("", ""), [(name, value), *rest]
    shared = not rest
    button = _post_button(
        label,
        offer.url,
        name=name,
        value=value,
        css=classes,
        title=title or offer.title,
        pressed=pressed,
        hit=hit,
        shared=shared,
    )
    if shared:
        return button
    if context is None:
        raise ValueError(f"{offer.label} sends fields of its own, so it is drawn in a template, as a form.")
    request = _request(context)
    if request is None:
        raise ValueError(f"{offer.label} sends fields of its own, so it is drawn for a request.")
    sent = {"next": request.get_full_path(), **dict(rest)}
    return (
        format_html('<form method="post" action="{}" class="post-form">', offer.url)
        + write_token(context)
        + format_html_join("", '<input type="hidden" name="{}" value="{}">', sent.items())
        + button
        + mark_safe("</form>")
    )


def _post_button(
    label: object,
    url: str,
    *,
    name: str,
    value: object,
    css: str,
    title: object,
    pressed: bool | None,
    hit: bool,
    shared: bool,
) -> SafeString:
    # A button of words is named by them, so its title only describes it; a
    # glyph (an arrow, a star) says nothing aloud and is named by its title.
    # A toggle (`pressed`, true or false) says aloud which way it stands. A
    # control drawn smaller than a target asks for its hit area (`hit`,
    # page.css).
    attributes = {"name": name, "value": value, "title": title, "aria-label": title if _glyph(label) else ""}
    if pressed is not None:
        attributes["aria-pressed"] = "true" if pressed else "false"
    return format_html(
        '<button type="submit"{} class="{}"{}{}>{}</button>',
        format_html(' form="{}" formaction="{}"', POST_FORM_ID, url) if shared else "",
        css,
        format_html_join("", ' {}="{}"', ((key, val) for key, val in attributes.items() if val)),
        mark_safe(" data-hit") if hit else "",
        printed(label),
    )


# What a button a script or the platform acts on may carry besides its
# ``data_*`` hooks: the popover it opens, the dialog command it sends, and
# hidden until a script shows it.
BUTTON_ATTRIBUTES = frozenset({"popovertarget", "command", "commandfor", "aria_haspopup", "hidden"})


def _glyph(label: object) -> bool:
    """Whether ``label`` is a glyph (an arrow, a star), which says nothing aloud."""

    return not any(character.isalnum() for character in str(label))


def _button_words(
    label: object, icon: str = "", count: object = None, onward: bool = False, *, unseen: bool = False
) -> SafeString:
    # A glyph button with an icon shows the icon alone; its words name it.
    words = printed(label)
    if unseen and icon:
        words = format_html('<span class="visually-hidden">{}</span>', words)
    if onward:
        words = format_html("{}{}", words, mark_safe(ARROW))  # noqa: S308 - HQ's own literal markup
    if icon:
        # Stripping the part's markup makes it a plain string again.
        mark = mark_safe(render_to_string("partials/_icon.html", {"name": icon}).strip())  # noqa: S308 - the icon part's own markup
        words = format_html("{}{}", mark, words)
    if count not in (None, ""):
        words = format_html('{} <span class="filter-count">{}</span>', words, count)
    return words


def _look(look: str) -> str:
    button_classes(look)
    return look


# The pairings of a button's options it cannot draw (``Part.refuses``).


def _one_look(*, look: str, css: str) -> None:
    if css and look:
        raise template.TemplateSyntaxError("button takes look= or css=, not both")


def _one_way(*, url: object, offer: object, submit: bool, current: bool) -> None:
    posts = offer is not None
    if posts + submit + bool(current) > 1 or ((posts or submit or current) and url):
        raise template.TemplateSyntaxError(
            "button posts an offer (offer=), sends its form (submit=True), names this page (current=True), "
            "or links to a url"
        )


def _outside(*, outside: bool, url: object, modal: str) -> None:
    if outside and (not url or modal):
        raise template.TemplateSyntaxError("button leads outside (outside=True) to a url, with no hooks or modal")


def _sent(
    *,
    offer: object,
    url: object,
    current: bool,
    name: str,
    value: object,
    checked: bool | None,
    expanded: bool | None,
    heard: object,
) -> None:
    """A posting button sends what its offer says; a link or this page's name holds no state."""

    unknown = ["name", "value"] if offer is not None and (name or value != "") else []
    if (offer is not None or url or current) and (checked is not None or expanded is not None or heard):
        unknown += ["checked", "expanded", "heard"]
    if unknown:
        raise template.TemplateSyntaxError(f"button takes no {', '.join(unknown)}")


def button(
    context: Context,
    label: Annotated[Any, Describe("Its words.")],
    url: Annotated[Any, Describe("Where it leads.")] = "",
    *,
    outside: Annotated[bool, Describe("Its url is a page outside HQ, opened as every outside link is.")] = False,
    offer: Annotated[Any, Describe("A `PageAction` that posts, which it sends: where, its field and the rest.")] = None,
    submit: Annotated[bool, Describe("Sends its own form.")] = False,
    look: Annotated[str, Describe("How it looks, its words from `ui.BUTTON_LOOKS`."), Reads(_look)] = "",
    css: Annotated[str, Describe("Classes in place of its look, for a control not drawn as a button.")] = "",
    title: Annotated[Any, Describe("Its `title`, read where it stands.")] = "",
    current: Annotated[bool, Describe("It names the page being drawn.")] = False,
    name: Annotated[str, Describe("The field its form's own sends.")] = "",
    value: Annotated[Any, Describe("That field's value.")] = "",
    pressed: Annotated[bool | None, Describe("A toggle, and which way it stands.")] = None,
    checked: Annotated[
        bool | None, Describe("A switch, its track drawn after its words, and which way it stands.")
    ] = None,
    expanded: Annotated[bool | None, Describe("Shows or hides what it governs, and which it does now.")] = None,
    heard: Annotated[Any, Describe("Its name aloud, where its words are a glyph or none and it has no title.")] = "",
    hit: Annotated[bool, Describe("Drawn smaller than a target, so it asks for its hit area.")] = False,
    modal: Annotated[str, Describe("The dialog a link opens where script runs.")] = "",
    icon: Annotated[str, Describe("The icon its words open with."), Reads(drawn)] = "",
    count: Annotated[Any, Describe("A count of what it holds, after its words.")] = None,
    arrow: Annotated[bool, Describe("Ends with the arrow of a link onward.")] = False,
    **attributes: Annotated[
        Any, Describe("Each `data_*` hook, and the popover, dialog command or `hidden` a script acts on.")
    ],
) -> SafeString:
    """Every control that looks like a button, and the only thing that writes one.

    A link to ``url``; with an ``offer``, one that posts; with ``submit``, its
    form's own; with neither, one a script acts on (``data_*``). ``current``,
    it stays in the tab order as the page's state. A page posts only through
    an offer, built where the rule that would refuse the press is read, so no
    page shows a press its reader may not make; a refused one is the ask
    part's, which says why in words (``ask_button``).
    """

    posts = offer is not None
    _one_look(look=look, css=css)
    _one_way(url=url, offer=offer, submit=submit, current=current)
    _outside(outside=outside, url=url, modal=modal)
    _sent(
        offer=offer, url=url, current=current, name=name, value=value, checked=checked, expanded=expanded, heard=heard
    )
    # A posting button sends what its offer says, and carries no hooks.
    unknown = sorted(
        key for key in attributes if posts or (not key.startswith("data_") and key not in BUTTON_ATTRIBUTES)
    )
    if outside and attributes:
        raise template.TemplateSyntaxError("button leads outside (outside=True) to a url, with no hooks or modal")
    if unknown:
        raise template.TemplateSyntaxError(f"button takes no {', '.join(unknown)}")
    classes = css or button_classes(look)
    if posts:
        return _posting(label, offer, classes=classes, title=title, pressed=pressed, hit=hit, context=context)
    words = _button_words(label, icon, count, arrow, unseen="glyph" in look.split())
    named = {"class": classes, "title": title, "data-hit": hit} | {
        key.replace("_", "-"): val for key, val in attributes.items()
    }
    if current:
        return format_html("<span{}>{}</span>", html_attributes(named | {"aria-current": "page"}), words)
    if outside:
        named = {"css": classes, "title": title, "label": title if _glyph(label) else "", "content": words}
        return mark_safe(render_to_string(OUTSIDE_LINK, {"url": url, **named}).strip())  # noqa: S308 - the outside link part's own markup
    if url:
        return format_html("<a{}>{}</a>", html_attributes({"href": url, "data-modal-open": modal} | named), words)
    # A glyph or no words is named by its title, as a posting button is.
    stands = {
        "role": "switch" if checked is not None else "",
        "aria-checked": _way(checked),
        "aria-pressed": _way(pressed),
        "aria-expanded": _way(expanded),
        "aria-label": heard or (title if _glyph(label) else ""),
    }
    if checked is not None:
        words = format_html("<span>{}</span>{}", words, mark_safe(SWITCH_TRACK))  # noqa: S308 - the switch's own literal markup
    kind = {"type": "submit" if submit else "button", "name": name, "value": value}
    return format_html("<button{}>{}</button>", html_attributes(kind | named | stands), words)


SWITCH_TRACK = '<span class="switch-track" aria-hidden="true"><span class="switch-knob"></span></span>'


def _way(state: bool | None) -> str:
    """A state ARIA reads as ``"true"`` or ``"false"``, or none where it is not given."""

    return "" if state is None else ("true" if state else "false")


# How many controls a head draws beside its title; the rest wait in its
# menu. A page names more (``page_beside``) where a decision takes several
# controls side by side, up to ``MOST_BESIDE``.
BESIDE_THE_TITLE = 2
MOST_BESIDE = 4


def _ranked(actions: Iterable[PageAction]) -> list[PageAction]:
    """The controls in the order a head reaches for them, by what each is for
    rather than where it stands: never a destructive one while another is
    offered, then one that can be pressed, then the page's primary, then the
    page's own order. So a service's Restart leads and its Stop waits in the
    menu."""

    return [
        action
        for _at, action in sorted(
            enumerate(actions),
            key=lambda pair: (pair[1].danger, bool(pair[1].refusal), not pair[1].primary, pair[0]),
        )
    ]


@answers(register, takes_context=True)
def head_split(
    context: Context, actions: Iterable[PageAction] | None
) -> tuple[tuple[PageAction, ...], tuple[PageAction, ...], tuple[PageAction, ...]]:
    """``{% head_split page.actions as split %}``: ``head_actions`` with as
    many beside the title as the page names (``page_beside``), two where it
    names none."""

    return head_actions(actions, context.get("page_beside", ""))


def head_actions(
    actions: Iterable[PageAction] | None, beside: object = ""
) -> tuple[tuple[PageAction, ...], tuple[PageAction, ...], tuple[PageAction, ...]]:
    """``(beside, copies, rest)``: the controls a head draws beside its
    title, the first it reaches for (``BESIDE_THE_TITLE``, or ``beside`` where
    the page names more); the menu's copies of each of those but the lead;
    and every other control, for the menu. The stylesheet shows the copies
    only where the head is too narrow for the controls beside its title, and
    folds those in."""

    most = int(str(beside)) if beside else BESIDE_THE_TITLE
    if not BESIDE_THE_TITLE <= most <= MOST_BESIDE:
        raise ValueError(f"A head keeps {BESIDE_THE_TITLE} to {MOST_BESIDE} controls beside its title, not {most}.")
    every = tuple(actions or ())
    shown = tuple(_ranked(every)[:most])
    if not shown:
        return (), (), ()
    rest = tuple(action for action in every if all(action is not drawn for drawn in shown))
    return shown, shown[1:], rest


@register.filter
def as_ask(action: ActionLink | Mapping[str, Any]) -> Ask:
    """An emitted ActionLink that asks for a read now, as the control that
    follows it: a row's Refresh, standing as the read it asks for does."""

    values = asdict(action) if isinstance(action, ActionLink) else action
    return asks.read_ask(values["label"], values["url"], title=values.get("reason", ""), compact=True)


def words(
    capability: Annotated[Any, Describe("The command, by name.")],
    variant: Annotated[str, Describe("Which of its words, where it has more than one.")] = "",
) -> str:
    """``{% words "name" %}``: what a button for that command says, from its
    declaration, for prose that tells a person which one to press."""

    return capability_words(capability, variant)


@answers(register)
def waiting() -> Phrase:
    """``{% waiting %}``: what asked-for work says while it waits its turn."""

    return asks.WAITING


@answers(register)
def refreshing() -> str:
    """``{% refreshing %}``: what a reading says while it is fetched again."""

    return asks.REFRESHING


@answers(register)
def refused() -> Standing:
    """``{% refused as failed %}``: how a press refused at once stands, which
    nothing stores, so the script says it in these words and this tone."""

    return asks.Standing(asks.FAILED)


@answers(register, takes_context=True)
def live_stream(context: Context) -> str:
    """``{% live_stream %}``: where the page hears what commits, from the
    change it was drawn after (``core.live``); nowhere for a page drawn for no
    request, which no stream of this process can answer once it is served."""

    request = context.get("request")
    if request is None:
        return ""
    seen = getattr(request, "live_seen", "") or live_reads.now()
    return with_query(reverse("live"), {"after": seen})


@answers(register)
def show_newer() -> str:
    """``{% show_newer %}``: the link that loads a newer reading the page
    could not draw in place."""

    return asks.SHOW_NEWER


def _read_set(name: str) -> str:
    if name:
        region(name)
    return name


def live_region(
    name: Annotated[str, Describe("The read set it is drawn from (`derived_inputs`)."), Reads(_read_set)],
    drawn: Annotated[Any, Describe("Whether it follows that set now.")] = True,
    at: Annotated[str | None, Describe("Its own address; the page's own when empty.")] = None,
    until: Annotated[
        int | None, Describe("Seconds until it reads otherwise with no change to hear, when the page asks again.")
    ] = None,
) -> SafeString:
    """The hooks of a part of a page drawn from a read set (its Part's rules)."""

    fetched = {} if at is None else {"data-fragment": at or True}
    due = str(until) if drawn and until is not None else ""
    return html_attributes({"data-fragment-live": name if drawn else "", "data-fragment-until": due, **fetched})


@answers(register, takes_context=True)
def ask_spot(context: Context, ask: Any, place: str = "", stands: str = "") -> str:
    """``{% ask_spot ask place stands as spot %}``: the id one copy of an ask
    takes on its page, the same each time the page draws it: the control's
    while its work can move, its note's once refused."""

    spot = "-".join(part for part in (ask.anchor, place, "menu" if stands == "menu" else "") if part)
    if not ask.refusal:
        return spot
    # A refused one is no region, so nothing asks for it by its id, and one
    # press refused on many rows (each finding's) is numbered past the others.
    return unique_id(context, spot)


def ask_button(
    ask: Annotated[Any, Describe("The `application.asks.Ask` it asks for.")],
    extra: Annotated[str, Describe("Looks it takes beside the ask's own.")] = "",
    said_by: Annotated[str, Describe("The id of the words that say why it is refused.")] = "",
) -> SafeString:
    """The button of an ask (its Part's rules)."""

    # A refused one is no form's, and keeps its focus as a disabled button
    # does; its note says why, and describes it.
    if ask.refusal:
        held = {
            "class": button_classes(f"{ask.look} {extra}"),
            "role": "button",
            "aria-disabled": "true",
            "aria-describedby": said_by,
        }
        return format_html('<span{} tabindex="0">{}</span>', html_attributes(held), ask.label)
    attributes = {
        "name": ask.name,
        "value": ask.value,
        # What the work said, where a cell shows only its word (_ask.html).
        "title": ask.standing.note if ask.standing.state != asks.IDLE and ask.standing.note else ask.title,
        # What the button is for, which the title says again once the work
        # has nothing to say (ask.js).
        "data-ask-reason": ask.title,
        "aria-disabled": "true" if ask.standing.live else "",
    }
    return format_html(
        '<button type="submit" form="{}" formaction="{}" class="{}" data-ask-button{}>{}</button>',
        POST_FORM_ID,
        ask.url,
        button_classes(f"{ask.look} {extra}"),
        format_html_join("", ' {}="{}"', ((key, val) for key, val in attributes.items() if val)),
        ask.label,
    )


# A page that helps look into a problem, drawn as its mark: the read-only
# links every finding carries (application.action_links), by their name.
_LINK_ICONS = {"topology": "network", "impact": "layers"}


@register.filter
def link_icon(link: object) -> str:
    """The icon a card draws for ``link`` in place of its words, or ""."""
    name = link.get("name", "") if isinstance(link, dict) else getattr(link, "name", "")
    return _LINK_ICONS.get(name, "")


slotted(
    Part(
        purpose=Purpose.CONTROLS,
        name="button",
        rules="""
        Primary for the one thing a page is for; default for the rest; `ghost` for link-like actions that
        sit inline; `danger` in red text on the same surface as its neighbors, loud only in its
        confirmation; `compact` for one that stands in a row, a list or a head, a line tall; `glyph` for a
        square that holds a glyph or an `icon` alone (a row's order and mark, a page's links on a queue
        row with `ghost`), its words heard and unseen; `link` for one among words, drawn as a link; `quiet`
        for one among words in their muted voice, a section head's link onward or an inline edit, a page
        action's through `_page_action.html` with `extra="quiet"` so a refused one keeps its reason; `menu`
        for a row of a menu; `bar` for a control of the site header's bar, on the bar's ground. `link`,
        `quiet` and `menu` draw no box, so `button_classes` drops a look that paints one beside them, and a
        destructive row keeps only its red.

        Every control that looks like a button is `{% button label url look="primary compact" %}`, the
        one writer of `.btn` (`ui.button_classes` for Python's parts): a link, with `outside=True` one out
        of HQ drawn as `{% outside_link %}` draws it, with an `offer` one that posts, with `submit=True`
        its form's own, and with neither and no url one a script acts on (`data_*`, `popovertarget`,
        `command`). Its words may open with an `icon`, close with a `count` or end with an `arrow`; one with
        a glyph or no words is named aloud by its `heard`, else its title. A `<button>` may be a toggle
        (`pressed`), a switch drawn with its track (`checked`) or a disclosure (`expanded`). A post
        is only ever an offer's: a `PageAction` from `PageAction.command`, which is None for a reader who
        may not run the command, or a `RowOrder`'s or `RowMark`'s press, so a page has no way to draw a
        press its reader would be refused. `_page_action.html` draws one; a confirmation's is
        `PageAction.post(..., confirms=True)`, loud where it destroys. A toggle that posts is a button
        with `post` and `pressed`; the calendar's sources are a list of them, each in its series color
        (`partials/_calendar_sources.html`). What holds a button (a post's own form, an ask) draws no
        box, so every kind of control is the same box in any container, and a container's rule reaches
        the `.btn` through it, never the element a kind is drawn as.

        The push button is `.btn`, and a `<button>` with no class of its own; a button with a class (a
        menu row, a toggle, a close mark) starts from nothing painted (`base.css`) and draws itself, so no
        rule takes the push button's look back off. A label keeps its line, from the button rule alone
        (`page.css`): one too long for the room beside it moves whole to the next line, and one too long
        for a phone is shortened where it is declared. Words that carry data (the permissions a change
        needs) are a link in a sentence, which wraps, never a button. A control drawn smaller than a
        target asks for its area with `hit=True`. *Gate:*
        `test_a_controls_label_keeps_its_line_from_the_button_rule_alone`, and the
        `action-intent-names-no-value` ast-grep rule.
        """,
        about=(
            "Every control that looks like a button: a link, a post through the page's one shared form, its "
            "form's own, or one a script acts on."
        ),
        function=button,
        refuses=(_one_look, _one_way, _outside, _sent),
        public=True,
        example=tags.BUTTON,
        states=tags.BUTTON_STATES,
    ),
    library=register,
)
slotted(
    Part(
        purpose=Purpose.VALUES,
        name="words",
        about="What a button for a command says, from its declaration, for prose that names the one to press.",
        function=words,
        public=True,
        example='Press {% words "agent.access.set" %}.',
    ),
    library=register,
)
slotted(
    Part(
        purpose=Purpose.FRAME,
        name="live_region",
        about="The hooks of a part of a page that is drawn again as what it is drawn from commits.",
        rules="""
        The one writer of `data-fragment-live`, through `page_parts.html_attributes` as a part's
        `data_fragment_live` is; its set is one `derived_inputs` declares (`hand_drawn`'s live-region shape).
        `until` writes `data-fragment-until`, the seconds until the region reads otherwise with no change
        to hear, when the page asks for it again (an ask's `Standing.left`).
        """,
        function=live_region,
        example=Example('<div{% live_region "estate" at="" %}>An example line.</div>'),
    ),
    library=register,
)
slotted(
    Part(
        purpose=Purpose.CONTROLS,
        name="ask_button",
        about="The button of an ask: a posting `button` the page's script may answer in place.",
        rules="""
        An ask's button is drawn by `partials/_ask.html` alone, around its note. While its work is live it
        is `aria-disabled`, which keeps its focus, and its title says what the work said, where a cell
        shows only its word. Refused, it is `aria-disabled` too and described by the words that say why (`said_by`).
        """,
        function=ask_button,
        example=Example(
            "{% ask_button ask %}",
            lambda: {"ask": Ask("Read example", "/example/read/", title="Read the example again.")},
        ),
    ),
    library=register,
)
