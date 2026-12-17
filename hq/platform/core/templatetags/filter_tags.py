"""The filter bar: every query a page asks of what it lists, in one bar.

``{% filter_bar search="Filter by name" query=q filtered=narrowed clear=every_url shown=3 total=12 %}{% choices %}{% select "kind" kinds every="kind" %}{% endfilter_bar %}``
draws ``partials/_filter_bar.html``. A list's table toolbar is the same bar
(``partials/_table_toolbar.html``), never a second one.
"""

import hashlib
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, override

from django import template
from django.utils.html import escape
from django.utils.safestring import SafeString, mark_safe

from hq.platform.application.page_parts import html_attributes
from hq.platform.core.part_examples import forms
from hq.platform.core.template_parts import Option, Part, Purpose, slotted

register = template.Library()

FILTER_BAR_PARTIAL = "partials/_filter_bar.html"


def filter_bar_frame(name: str, given: dict[str, Any]) -> dict[str, Any]:
    """What the partial draws from what a page gave: its classes, the verb
    that sends it (Filter unless told, and Apply where it stands with choices
    that fold, so it never stands beside the Filters control that opens
    them), the way back to everything when it
    narrows, its count and what it holds back, and its ``data-`` attributes."""

    filtered = bool(given.get("filtered"))
    if filtered and not given.get("clear"):
        raise template.TemplateSyntaxError(f"{name} filtered=True is given clear=, the page with nothing narrowed")
    shown, total = (given.get(option) for option in ("shown", "total"))
    counted = shown not in (None, "")
    if counted != (total not in (None, "")):
        raise template.TemplateSyntaxError(f"{name} takes shown= and total= together")
    held = tuple(given.get("held") or ())
    # An empty list says so in its own place, and a whole one is what its page
    # already counts, so only a count of part of the list, or of a list
    # something narrows, is said.
    counted = counted and bool(total) and (shown != total or filtered or bool(held))
    if held and not given.get("more"):
        raise template.TemplateSyntaxError(f"{name} held= is given more=, the page that shows what it holds back")
    return {
        "classes": " ".join(("filter-bar", given.get("css") or "")).strip(),
        "action": given.get("action") or "",
        "verb": given.get("verb") or "Filter",
        "applies": given.get("verb") or "Apply",
        "clear": given.get("clear") if filtered else "",
        "shown": f"{shown:,}" if counted else "",
        "total": f"{total:,}" if counted else "",
        "held": held,
        "more": given.get("more") if held else "",
        "named": given.get("id") or "",
        "search": given.get("search") or "",
        "query": given.get("query") or "",
        "autofocus": bool(given.get("autofocus")),
        "kept": tuple((field, value) for field, value in (given.get("keep") or {}).items() if value not in (None, "")),
        "data": html_attributes(
            {option.replace("_", "-"): value for option, value in given.items() if option.startswith("data_")}
        ),
    }


slotted(
    Part(
        purpose=Purpose.RECORDS,
        name="filter_bar",
        rules="""
        **One filter bar.** `{% filter_bar filtered=... clear=... shown=... total=... %}` draws the page's
        controls in one order: the search, then its selects, then its toggles. The search is the bar's
        own: `search=` the words it is named by and shows empty, `query=` what was asked, sent as `q`, and
        `autofocus=True` where it is the page's first act. Then come one Filter (or the bar's own `verb=`
        for a bar that asks a question rather than narrows a list), Clear filters back to `clear` when
        anything is set, and the summary at the row's end. A bar with a search puts what follows it after
        `{% choices %}`: those choices, with the button that sends them and Clear, stand on the search's
        row while it holds them all, and otherwise fold behind one Filters control, a popover panel under
        the bar that sends without a script. That button reads Apply unless the bar names its own verb, so
        Filter never stands beside Filters. The control counts the choices that narrow (a select off its
        "Any", a table's filter with a box ticked, a set of toggles with one off, a ticked toggle), so a
        folded bar never hides that its list is narrowed. The panel's id is drawn from the names its
        choices send, and from the bar's `id=` where a page draws two bars sending the same names, as a
        page of maps does.

        The fold is the layout's own measure, never a width written for one page: the bar's sizer, an
        inert copy of the row unfolded, takes the room the row needs, and the choices fold exactly when
        what is left is none, which is where the row would otherwise wrap. The bar asks beside its summary
        only the room of the search and the Filters control, so the summary shares the row where it fits,
        as the queue's count does at a phone. The panel is drawn as the header's sections are: inline
        while there is room, a popover once there is none (base.css). A bar with no search, or nothing
        after it, keeps its controls in a box of their own, and the button that sends them with Clear is
        one line: beside the controls' last line where the row holds both whole, else under them, so a
        control is never cut beside it and the two never part.

        The summary is the part's words: "`shown` of `total` shown.", unsaid where `total` is none or
        where nothing narrows or is held back and every one shows. Then
        comes what the page holds back without being asked (`held=`, each part counted, as the map's main
        lanes hold back its context), and the one link that shows it (`more=`). Last are the page's own facts about what shows (`{%
        summary %}`, "1 needs a look."), never a count of its own. A page passes counts and links, never
        the sentence. A list's table toolbar is the same bar, its count its pager's. A state no control
        holds is the bar's `keep=`, the query's other fields as the view hands them, each sent again while
        it has a value. The search takes the line's room; every other control is as wide as what it says,
        a select its longest option. A control the script shows only once it has something to act on is
        drawn `hidden` in the bar and stays so. *Gate:* the `filter-bar` shape refuses
        `.filter-bar`, a search field and a select written by hand, outside the parts that draw them.
        The `filter-bar-summary` and `filter-bar-count` file rules read every `{% filter_bar %}` in the
        templates. They refuse a count written in the summary and a narrowing bar with no count.
        """,
        classes=(
            *("filter-bar-choices", "filter-bar-controls", "filter-bar-fit", "filter-bar-query"),
            *("filter-bar-send", "filter-bar-sizer", "filter-bar-summary"),
        ),
        partial=FILTER_BAR_PARTIAL,
        parts=("content", "choices", "summary"),
        about=(
            "Every query a page asks of what it lists, in one bar: its search and any controls of its own, its "
            "`choices` part, the one button that sends them, then its `summary` part. A list's table toolbar is "
            "the same bar."
        ),
        options={
            "search": Option(about="The words the search is named by and shows empty; it is sent as `q`."),
            "query": Option(about="The search's value."),
            "autofocus": Option(about="The search takes focus."),
            "filtered": Option(about="Something narrows the list, so Clear filters shows."),
            "clear": Option(about="Where Clear filters leads: the page with nothing narrowed."),
            "verb": Option(about="The words of the button that sends it, Filter unless told."),
            "action": Option(about="The page it asks, when that is another."),
            "css": Option(about="The classes of where it stands."),
            "shown": Option(default=None, about="How many it shows, of `total`."),
            "total": Option(default=None, about="How many there are."),
            "held": Option(about="What the page holds back, each counted."),
            "more": Option(about="The page that shows what it holds back."),
            "id": Option(about="Its name, where a page draws two whose choices send the same names."),
            "keep": Option(about="The query's other fields, each sent again as it stands."),
        },
        data=True,
        public=True,
        example=forms.FILTER_BAR,
        shape=filter_bar_frame,
    ),
    library=register,
)


@dataclass(frozen=True)
class Fold:
    """What the Filters control that folds a bar's choices needs: the id of
    the panel it opens, and how many of the choices are set, so a folded bar
    never hides that its list is narrowed."""

    id: str
    set: int


@dataclass
class _Group:
    """A group of checkboxes counted as one choice: its element, whether a
    checked box narrows or an unchecked one, whether one does, and how deep
    the parse is inside it."""

    tag: str
    narrows_checked: bool
    narrowed: bool = False
    depth: int = 1


class _SetChoices(HTMLParser):
    """Counts the choices that narrow what the page sends for: a select whose
    empty choice ("Any ...", from ``every=``) is not the one chosen, a menu
    of checkboxes (a table's filter) with any checked, a set of toggles
    (``_toggle_set.html``, each a thing to show) with any off, and a lone
    checkbox that is checked. A select with no empty choice picks a view or
    an order; an unnamed checkbox narrows only what the page's script holds."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.set = 0
        self.names: list[str] = []
        self._options: list[tuple[str, bool]] | None = None
        self._group: _Group | None = None

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        named = dict(attrs)
        if named.get("name"):
            self.names.append(str(named["name"]))
        classes = (named.get("class") or "").split()
        if self._group is not None and tag == self._group.tag:
            self._group.depth += 1
        if tag == "select":
            self._options = []
        elif tag == "option" and self._options is not None:
            self._options.append((named.get("value") or "", "selected" in named))
        elif self._group is None and ("table-filter-menu" in classes or "toggle-set" in classes):
            self._group = _Group(tag, narrows_checked="toggle-set" not in classes)
        elif tag == "input" and named.get("type") == "checkbox" and named.get("name"):
            checked = "checked" in named
            if self._group is None:
                self.set += checked
            elif checked == self._group.narrows_checked:
                self._group.narrowed = True

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "select" and self._options is not None:
            chosen = next((value for value, selected in self._options if selected), "")
            if chosen and any(not value for value, _ in self._options):
                self.set += 1
            self._options = None
        elif self._group is not None and tag == self._group.tag:
            self._group.depth -= 1
            if not self._group.depth:
                self.set += self._group.narrowed
                self._group = None


@register.filter
def folded(choices: str, named: str = "") -> Fold:
    """The fold of a bar's ``{% choices %}``: its panel's id, drawn from the
    bar's ``id=`` where a page draws two bars sending the same names, else from
    the names they send, so the panel a reader opened is the same one in the
    answer to a choice (fragment.js raises it again by its id), and how many
    of them are set."""

    counted = _SetChoices()
    counted.feed(str(choices))
    counted.close()
    digest = hashlib.blake2b(" ".join(dict.fromkeys(counted.names)).encode(), digest_size=4).hexdigest()
    return Fold(f"filter-bar-choices-{named or digest}", counted.set)


# What makes a control one of the page's: what a form sends it as, what a
# label, a script or a link finds it by, and what it does when pressed.
_HOOKS = frozenset(("id", "name", "for", "href", "popovertarget", "autofocus", "form"))


class _Unnamed(HTMLParser):
    """Markup again, each tag without the attributes that make it a working
    control of the page: ``_HOOKS`` and every ``data-`` hook. A popover is
    copied empty: closed, the browser gives it no box (``display: none``), and
    in the copy nothing can open it, so its contents would hold no room."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        # The popover being copied empty, by its tag, and how deep in its own
        # tag the parser is inside it.
        self.emptied: tuple[str, int] | None = None

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.emptied is not None:
            if tag == self.emptied[0]:
                self.emptied = (tag, self.emptied[1] + 1)
            return
        kept = "".join(
            f" {name}" if value is None else f' {name}="{escape(value)}"'
            for name, value in attrs
            if name not in _HOOKS and not name.startswith("data-")
        )
        self.parts.append(f"<{tag}{kept}>")
        if any(name == "popover" for name, _value in attrs):
            self.emptied = (tag, 0)

    @override
    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    @override
    def handle_endtag(self, tag: str) -> None:
        if self.emptied is not None:
            if tag != self.emptied[0]:
                return
            if self.emptied[1]:
                self.emptied = (tag, self.emptied[1] - 1)
                return
            self.emptied = None
        self.parts.append(f"</{tag}>")

    @override
    def handle_data(self, data: str) -> None:
        if self.emptied is None:
            self.parts.append(data)

    @override
    def handle_entityref(self, name: str) -> None:
        if self.emptied is None:
            self.parts.append(f"&{name};")

    @override
    def handle_charref(self, name: str) -> None:
        if self.emptied is None:
            self.parts.append(f"&#{name};")


@register.filter
def unnamed(markup: str) -> SafeString:
    """``markup`` copied as no working control: what a bar's sizer draws to
    hold the room its choices take unfolded, which nothing sends, labels,
    finds or presses."""

    copied = _Unnamed()
    copied.feed(str(markup))
    copied.close()
    return mark_safe("".join(copied.parts))  # noqa: S308 - the bar's own escaped markup, each value escaped again as it is written
