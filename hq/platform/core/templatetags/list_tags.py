"""The list: every list a page writes its items into, each `<li>`, read the
way its kind says, from one part, and the run of short parts a table's cell
shows as many of as its line holds."""

import hashlib
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Annotated, Any, Literal, override

from django import template
from django.template import Context, Template
from django.template.base import FilterExpression, NodeList, token_kwargs
from django.utils.safestring import mark_safe

from hq.platform.application.describe import Describe
from hq.platform.application.entity_links import EntityLink, entity_link
from hq.platform.application.labels import Listed, unflattened
from hq.platform.application.line_breaks import breakable, held
from hq.platform.application.page_parts import html_attributes
from hq.platform.core.held_values import format_html
from hq.platform.core.link_words import items_as_words
from hq.platform.core.template_parts import Example, Option, Part, Purpose, enclosed, slotted
from hq.platform.core.templatetags.action_tags import button
from hq.platform.core.templatetags.frame_tags import MUTED
from hq.platform.core.templatetags.value_tags import entity
lazy from hq.domains.jobs.models import JobState
lazy from hq.platform.application import tables
lazy from hq.platform.application.machines import MachineState
lazy from hq.platform.application.pages import Page
lazy from hq.platform.application.status_pill import tone_class
lazy from hq.platform.application.tone import Phrase, Severity
lazy from hq.platform.application.ui import counted as ui_counted, counted_forms

register = template.Library()

LIST_PARTIAL = "partials/_list.html"


@dataclass(frozen=True)
class Kind:
    """One way a list reads, and the option only it takes."""

    about: str
    # The class its list is drawn with.
    css: str
    option: str = ""


KINDS = {
    "down": Kind(
        "read down, each item a line of its own: the notes under a row's name, a record's statuses",
        "stack-list",
        option="below",
    ),
    "dots": Kind(
        "a run on one line, a dot between each that no line opens on: a fact's links, a row's context line",
        "dot-list",
        option="muted",
    ),
    "prose": Kind("sentences, each marked as the browser marks it", "prose-list", option="numbered"),
    "chips": Kind("places to go, each item one link drawn as a chip of its own", "link-chips"),
    "codes": Kind("names in code, wrapping between them: policy names, ports, permissions", "code-list"),
    "labeled": Kind("each item a label then its value, the labels in one column: addresses", "address-list"),
}
# The options a kind takes as its own, each refused beside any other kind.
OWN = {kind.option: name for name, kind in KINDS.items() if kind.option}


def data_attributes(given: dict[str, Any]) -> str:
    """The ``data-`` attributes a page gave a list as ``data_*`` options."""

    return html_attributes(
        {option.replace("_", "-"): value for option, value in given.items() if option.startswith("data_")}
    )


def list_frame(_name: str, given: dict[str, Any]) -> dict[str, Any]:
    """What the partial draws from what a page gave, with its ``data-``
    attributes. An option of another kind is refused, since that kind draws
    nothing of it."""

    for option, owner in OWN.items():
        if given[option] and owner != given["kind"]:
            raise template.TemplateSyntaxError(f'list {option}= is for kind="{owner}"')
    return given | {"data": data_attributes(given)}


@register.filter
def list_items(content: str) -> str:
    """The items as the page wrote them, each an ``<li>``, one that sets a
    link among its words drawn as words: words between them would join a run
    with no dot, or stand outside every line."""

    if not (content.startswith("<li") and content.endswith("</li>")):
        raise template.TemplateSyntaxError("a list's items are <li> elements")
    return items_as_words(content)


def _title_line() -> dict[str, Any]:
    """A page head whose line under its title states its facts as a muted dots list."""

    return {
        "page": Page(title="example-host-01"),
        "online": MachineState.ONLINE,
        "page_aside": Template(
            '{% list kind="dots" muted=True data_example="example" %}'
            "<li>{% status online %} since Oct 3</li>"
            "<li>example role</li><li><code>192.0.2.10</code></li>"
            "<li>also known as <code>example-host-01.example.com</code></li>"
            '<li><strong>{% status "Out of date" tone="attention" %}</strong> since 9:29 AM</li>'
            '<li>{% status "An example sentence that says what the state means." tone="attention" %}</li>'
            "{% endlist %}"
        ),
    }


def _checks() -> tables.DataTable:
    """A check's row: its notes under its name, and a list its open row shows under its label."""

    affected = tuple(
        tables.Cell(name, name=True, parts=Listed(tables.Cell(host)))
        for name, host in (("example-proxy", "example.com"), ("example-mail", "mail.example.com"))
    )
    reading = tables.Cell(
        "Example reading",
        lines=tuple(
            tables.Cell(said, muted=True) for said in ("An example reason it is not read.", "Another example reason.")
        ),
    )
    result = replace(
        tables.Cell.state(JobState.FAILED),
        lines=(tables.Cell("2 example names differ", name=True),),
        below=(tables.Below("Example affected", affected),),
    )
    columns = (tables.TableColumn("Check"), tables.TableColumn("Result"))
    return tables.DataTable("Example checks", columns, (tables.Row((reading, result)),))


def _runs(
    label: str, headings: tuple[str, str], rows: dict[str, tuple[str, ...]], part: Callable[[str], tables.Cell]
) -> tables.DataTable:
    """A table whose second column runs each row's parts as far as its line holds."""

    columns = (tables.TableColumn(headings[0], kind="identifier"), tables.TableColumn(headings[1]))
    drawn = tuple(
        tables.Row((tables.Cell(name), tables.Cell(fit=True, parts=Listed(*map(part, parts)))))
        for name, parts in rows.items()
    )
    return tables.DataTable(label, columns, drawn)


LIST = Part(
    purpose=Purpose.VALUES,
    name="list",
    rules="""
    Each item is an `<li>` and nothing stands between them. A list with no class, or a kind's class
    written by hand, is refused by the `list` shape. A list with no item draws nothing, so a page
    writes each `<li>` under its own test.

    A plain list read down (a row's notes, a record's statuses, a section's records) is `{% list %}`.
    Its `<li>`s each run their parts inline a small gap apart. An item of any kind that sets a link
    among its words ("on example-host-01") is drawn as words, its link underlined as one of them, so a
    page never marks it; a link alone in its item stays the whole of it, in a notice too. In a table's cell its items
    are the cell's own lines: a status and the line under it, links one to a line, a name's notes. They sit at the row's rhythm with no gap, and a line that
    holds a link is a target tall. `below="Label"` makes a `down` list a block the open row shows
    under that label.

    A run of whole parts read across one line (a fact's links, a row's context line, a band's
    details) is `{% list kind="dots" %}`, each part an `<li>`, with `muted=True` for one said quietly.
    The stylesheet draws the dot in the gap before each part, so no template writes a separator and no
    line opens on one. The facts a page states under its title (a record's state, a machine's
    addresses) are `{% list kind="dots" muted=True %}`, written by the template its view names as
    `page_aside`, where the stylesheet sets it small.

    A row of places to go (the dashboard's links, a saved copy's own pages) is `{% list kind="chips"
    %}`, each item an `<li>` holding one link, `{% entity url|outside label=... %}` for a page outside
    HQ. Each link is a chip, a target by its frame and never underlined at rest, and an outside one's
    arrow sits quieter than its name. A run of names inside a line stays a `dots` list.
    """,
    example=Example(
        "{% list %}<li>{% status high %}</li><li>An example advisory</li>{% endlist %}"
        '{% list kind="dots" %}<li><a href="/example/">example-host</a></li><li>2 days ago</li>'
        '<li>on <a href="/example/">example-host-01</a></li>{% endlist %}'
        '{% list kind="prose" %}<li>An example sentence.</li><li>Another example sentence.</li>{% endlist %}'
        '{% list kind="chips" %}<li><a href="/example/">Example page</a></li>'
        '<li><a href="/example/2/">Another example page</a></li>{% endlist %}'
        '{% list kind="codes" %}<li><code>example:read</code></li><li><code>example:write</code></li>{% endlist %}'
        '{% list kind="labeled" %}<li><span>Example network</span> <code>192.0.2.10</code></li>'
        "<li><span>Example tailnet</span> <code>192.0.2.20</code></li>{% endlist %}",
        context=lambda: {"high": Severity.HIGH},
    ),
    states={
        # Read down: a link among words beside a status, one alone beside a status, and a note.
        "down": Example(
            '{% section "Example advisories" %}{% list data_example="example" %}'
            '<li>{% status high %} <a href="/example/advisory/">EXAMPLE-2026-0001</a> '
            "An example advisory long enough to wrap onto a second line on a phone.</li>"
            '<li>{% status low %} <a href="/example/advisory/2/">EXAMPLE-2026-0002</a></li>'
            '<li class="muted">and 2 more on its page</li>'
            "{% endlist %}{% endsection %}",
            lambda: {"high": Severity.HIGH, "low": Severity.LOW},
        ),
        # Sentences in a notice: one whole a link, then one with a link among its words.
        "in-a-notice": Example(
            '{% notice tone="warning" %}{% list kind="prose" %}'
            '<li><a href="/example/held/">example-agent wants to run “Upgrade packages” on example-host-01</a></li>'
            '<li>Adopting ends the run on <a href="/example/host/">example-host-02</a>.</li>'
            "{% endlist %}{% title %}Example held requests{% endnotice %}"
        ),
        # In a table: a row's notes under its name, and a list the open row shows under its label.
        "in-a-row": Example(
            '{% section "Example checks" %}{% data_table table %}{% endsection %}',
            lambda: {"table": _checks()},
        ),
        # Places to go: one of HQ's own pages, outside ones with their arrow, and a name long
        # enough to wrap on a phone.
        "chips": Example(
            '{% section "Example links" %}{% list kind="chips" %}'
            '<li><a href="/example/" title="An example page of HQ">Example page</a></li>'
            '<li>{% entity "https://example.com/"|outside label="Example site" %}</li>'
            '<li>{% entity "https://docs.example.com/"|outside label="Example documentation" %}</li>'
            '<li>{% entity "https://example.org/"|outside '
            'label="An example tool whose name runs long enough to wrap" %}</li>{% endlist %}{% endsection %}'
        ),
        # The facts under a title: long enough to wrap under the title on a phone, each
        # part wrapping whole, a state as a pill and as words among them.
        "title-line": Example(
            '{% include "partials/_page_head.html" %}{% section "Example section 3" %}<p>An example line.</p>'
            "{% endsection %}",
            _title_line,
            heads_the_page=True,
        ),
    },
    classes=tuple(kind.css for kind in KINDS.values()),
    draws=(MUTED,),
    partial=LIST_PARTIAL,
    about="A list, each `<li>` an item, read as its kind says.",
    options={
        "kind": Option(
            default="down",
            choices=tuple(KINDS),
            about="; ".join(f"`{name}`, {kind.about}" for name, kind in KINDS.items()) + ".",
        ),
        "below": Option(about="The open row's label, for a `down` list the open row shows under it."),
        "muted": Option(default=False, choices=(False, True), about="A `dots` run said quietly."),
        "numbered": Option(default=False, choices=(False, True), about="`prose` items read in order, each numbered."),
    },
    data=True,
    public=True,
    shape=list_frame,
)
slotted(LIST, library=register)

# What a run of items reads as, each drawn by ``listed`` as its kind says.
type Run = Literal["dots", "codes", "words"]

# How many of a run's items show where it stands: a line list's on its row,
# wrapping with its column as any value's words do, the whole run on the row's
# open line; a counted sentence's before the count that opens the rest.
LINE_LEAD = 3


def listed(
    context: Context,
    items: Annotated[
        Any,
        Describe(
            "The items: each a thing's link, or a name; or a `Listed` run (`dotted`), a spaced run in it one item."
        ),
    ],
    kind: Annotated[
        Run,
        Describe(
            "`dots`, a run on one line, a dot between each; `codes`, names in code; "
            '`words`, names in a sentence, as "a, b and c".'
        ),
    ] = "dots",
    of: Annotated[str, Describe("What each name is, so each links to its page (`entity_of`).")] = "",
    code: Annotated[bool, Describe("Each name drawn as code, as `codes` draws every one.")] = False,
    muted: Annotated[bool, Describe("A `dots` run said quietly.")] = False,
    last: Annotated[Literal["and", "or"], Describe("The word before a sentence's last name.")] = "and",
    mark: Annotated[str, Describe("The sentence's mark after its last name, held to it.")] = "",
    counted: Annotated[
        str,
        Describe(
            "What the items are, as `counted` words them: past the first few, a sentence says the rest "
            "as their count, which opens them."
        ),
    ] = "",
) -> str:
    """A run of items, each a thing's link or a name, drawn as ``kind``
    says, the part owning what stands between them."""

    _own(kind=kind, muted=muted, last=last, mark=mark, counted=counted)
    if isinstance(items, Listed):
        # Each item of a dotted run, a spaced run in it one phrase.
        runs = items.items if items.join == "dots" else (items,)
        items = [Phrase(" ".join(map(str, run))) if isinstance(run, Listed) else run for run in runs]
    if isinstance(items, str):
        items = [items]
    links = [entity_link(of, str(item)) if of else unflattened(item) for item in items or () if item not in (None, "")]
    if not links:
        return ""
    code = code or kind == "codes"
    if kind == "words":
        rest = links[LINE_LEAD:] if counted and len(links) > LINE_LEAD else []
        shown = links[: len(links) - len(rest)]
        more = _rest(context, rest, counted, code=code) if rest else ""
        return _sentence(context, shown, code=code, last=last, mark=mark, more=more)
    run = "".join(format_html("<li>{}</li>", _item(context, link, code=code)) for link in links)
    return enclosed(LIST, run, kind=kind, muted=muted)


def _own(*, kind: str, muted: bool, last: str, mark: str, counted: str) -> None:
    """Refuse an option of another kind, which that kind draws nothing of."""

    if (muted and kind != "dots") or ((mark or last != "and" or counted) and kind != "words"):
        raise ValueError('listed muted= is for kind="dots", and last=, mark= and counted= for kind="words".')
    if counted:
        counted_forms(counted)


def _sentence(context: Context, links: list[Any], *, code: bool, last: str, mark: str, more: str = "") -> str:
    """Items said as get_text_list says them, each comma held to its name,
    with ``more``, drawn already, said as the last."""

    count = len(links) + bool(more)
    marks = [","] * (count - 2) + ["", mark] if count > 1 else [mark]
    drawn = [_item(context, link, code=code, mark=stop) for link, stop in zip(links, marks, strict=False)]
    if more:
        drawn.append(format_html('<span class="whole">{}{}</span>', more, mark))
    said = mark_safe(" ".join(drawn[:-1]))  # noqa: S308 - each item escaped as it is drawn
    sentence = format_html("{} {} {}", said, last, drawn[-1]) if said else drawn[-1]
    # Links among words read as words of a sentence, underlined wherever the run stands.
    linked = bool(said) and any(isinstance(link, (EntityLink, Mapping)) for link in links)
    return format_html('<span class="prose names">{}</span>', sentence) if linked else sentence


def _rest(context: Context, rest: list[Any], counted: str, *, code: bool) -> str:
    """The items past a sentence's first few, said as their count: a menu's
    button whose panel says them, so a long run keeps its place on the line."""

    one, many = counted_forms(counted)
    # One panel per run of names: the same names on one page open the same words.
    panel = "names-" + hashlib.sha1("\x1f".join(map(str, rest)).encode(), usedforsecurity=False).hexdigest()[:10]
    opens = button(
        context,
        held(ui_counted(len(rest), f"more {one}", f"more {many}")),
        css="names-more",
        hit=True,
        popovertarget=panel,
    )
    names = _sentence(context, rest, code=code, last="and", mark="")
    return format_html(
        '<span class="names-rest" data-menu>{}<span class="names-panel" id="{}" popover>{}</span></span>',
        opens,
        panel,
        names,
    )


def _item(context: Context, link: Any, *, code: bool, mark: str = "") -> str:
    """One item: a thing's link as ``entity`` names it, or a name as
    ``breakable`` draws it, in its tone where it is a ``Phrase`` that carries
    one, its case as written since it stands among the run's parts."""

    if isinstance(link, (EntityLink, Mapping)):
        return entity(context, link, code=code, mark=mark)
    drawn = breakable(link, mark)
    if code:
        drawn = format_html("<code>{}</code>", drawn)
    if isinstance(link, Phrase) and link.tone:
        return format_html('<span class="toned {}">{}</span>', tone_class(link.tone), drawn)
    return drawn


LISTED = Part(
    purpose=Purpose.VALUES,
    name="listed",
    about="A run of items given as values, each a thing's link or a name, drawn as its kind says.",
    function=listed,
    public=True,
    refuses=(_own,),
    rules="""
    A run of things or names a view hands over whole (a container's hostnames, a node's tags, the names
    a credential lacks) is `{% listed items kind=... %}`, never a loop that writes what stands between
    them: `dots` runs them on one line, `codes` sets names in code, `words` says them in a sentence as
    "a, b and c" (`last="or"` for "a, b or c", `mark="."` for the sentence's mark, held to the last
    name). `of="service"` makes each name a link to its page. A name that is a `Phrase` is drawn in
    its tone, as written. Items each drawn with markup of their
    own are a `{% list %}`'s `<li>`s. The template loaders refuse a loop's `forloop.last` and a
    `|join` (`hand_drawn`'s `hand-join`), so no page chooses its own separator.

    A sentence of names that grows with what HQ reads (connections it could not read, records left
    unchanged) takes `counted="connection"`: its first three names stand in the sentence and the rest
    are said as their count, "a, b, c and 4 more connections", a button whose panel says them. The
    panel opens over the page, so nothing on the line moves. Each link in a sentence is held whole on
    its line, so one never wraps over another's press.
    """,
    classes=("names", "names-more", "names-panel", "names-rest"),
    marked_in=sys.modules[__name__],
    # Links on one line by what each name is, one long enough to wrap on a
    # phone; names in code; and names in code in a sentence.
    example=Example(
        '{% listed hosts of="service" %}{% listed tags kind="codes" %}'
        '<p>Built on {% listed tags kind="words" code=True %}</p>',
        {
            "hosts": ("example.com", "an-example-service-with-a-long-name.example.com"),
            "tags": ("debian:12-slim", "python:3.15", "example/base:1"),
        },
    ),
    states={
        # A counted sentence: three names, which say themselves, and seven, the rest of
        # which a count opens, in a muted line as a page's note says it.
        "counted": Example(
            '{% section "Example reads" %}<p>Read with {% listed few kind="words" counted="connection" %}</p>'
            '{% muted element="p" %}Could not be read: {% listed many kind="words" counted="connection" mark="." %}'
            "{% endmuted %}{% endsection %}",
            {
                "few": ("example-github", "example-cloudflare", "example-tailscale"),
                "many": tuple(f"example-connection-{at}" for at in range(1, 8)),
            },
        ),
    },
)
slotted(LISTED, library=register)


class LineListNode(template.Node):
    def __init__(self, nodelist: NodeList, values: FilterExpression, name: str, kind: FilterExpression | None) -> None:
        LINE_LIST.compiled({"kind": kind} if kind else {})
        self.nodelist = nodelist
        self.values = values
        self.name = name
        self.kind = kind

    def _part(self, context: Context, value: object) -> str:
        with context.push(**{self.name: value}):
            return self.nodelist.render(context)

    @override
    def render(self, context: Context) -> str:
        values = [value for value in self.values.resolve(context) or () if value not in (None, "")]
        kind = self.kind.resolve(context) if self.kind and values else ""
        return line_run([self._part(context, value) for value in values], kind)


def line_run(drawn: list[str], kind: str = "") -> str:
    """Parts drawn already, each escaped by what drew it, as a line list:
    the first few on the row's line, the rest only on its open line
    (table_layout.HELD)."""

    if not drawn:
        return ""
    LINE_LIST.held({"kind": kind})
    parts = mark_safe("".join(drawn[:LINE_LEAD]))  # noqa: S308 - escaped by what drew each
    tail = mark_safe("".join(drawn[LINE_LEAD:]))  # noqa: S308 - escaped by what drew each
    rest = len(drawn) > LINE_LEAD
    if kind:
        parts, tail = items_as_words(parts), items_as_words(tail)
        css = KINDS[kind].css
        more = format_html('<li class="line-rest"><ul class="{} line-run">{}</ul></li>', css, tail) if rest else ""
        return format_html('<ul class="{} line-list">{}{}</ul>', css, parts, more)
    more = format_html('<span class="line-rest"><span class="line-run">{}</span></span>', tail) if rest else ""
    return format_html('<span class="line-list">{}{}</span>', parts, more)


@register.tag("line_list")
def line_list(parser: Any, token: Any) -> LineListNode:
    bits = token.split_contents()
    options = token_kwargs(bits[4:], parser)
    if len(bits) not in (4, 5) or bits[2] != "as" or len(options) != len(bits[4:]) or set(options) - {"kind"}:
        raise template.TemplateSyntaxError('line_list takes values "as" name, then optionally kind=')
    nodelist = parser.parse(("endline_list",))
    parser.delete_first_token()
    return LineListNode(nodelist, parser.compile_filter(bits[1]), bits[3], options.get("kind"))


# The template contract reads a tag's declaration from what it wraps.
LINE_LIST = line_list.__wrapped__ = Part(  # type: ignore[attr-defined]  # a function's attribute, which typeshed does not declare
    purpose=Purpose.VALUES,
    name="line_list",
    about="A run of short parts in a table's cell, each drawn by its body, as many on the row as its line holds.",
    rules="""
    A run of short parts in a cell (a project's technologies, what a connection reads or reaches) is
    `{% line_list values as value %}…{% endline_list %}`, with `kind=` one of the list's kinds where
    the body draws each `li`. No count decides how many show. Its first three size the column and
    wrap with it. The rest ask the column for nothing and show as many as the line they end has room
    for, each whole, and the row opens only when one is cut. No list is folded at a fixed number
    behind `row-more`.
    """,
    ordered={"values": Option(required=True, about="The parts, each drawn by the body as the name after `as`.")},
    options={
        "kind": Option(
            choices=("", *KINDS),
            about="The list kind whose `<li>`s the body draws; left out, a run of parts that is no list.",
        )
    },
    # Four parts, the first three leading and the fourth the rest. With script
    # the rest show as far as their line has room; without it, they wrap.
    example=Example(
        '{% line_list reads as read kind="dots" %}<li>{{ read }}</li>{% endline_list %}',
        {"reads": ("example.read", "example.write", "example.admin", "example.audit")},
    ),
    states={
        # A body that sets a link among each part's words, as a connection's reads name their
        # newest record, on the row's line and on its open line.
        "words": Example(
            '{% section "Example reads" %}{% line_list reads as read kind="dots" %}'
            '<li>{{ read }} 2 <a href="/example/">example-record</a></li>{% endline_list %}{% endsection %}',
            {"reads": ("Example read", "Example write", "Example admin", "Example audit")},
        ),
        # In a table's cells (``Cell(fit=True)``): four parts that all show, two, and nine.
        "stacks": Example(
            '{% section "Example stacks" %}{% data_table table %}{% endsection %}',
            lambda: {
                "table": _runs(
                    "Example stacks",
                    ("Name", "Parts"),
                    {
                        "example-01": ("Debian", "systemd", "Caddy", "Tailscale"),
                        "example-02": ("Django", "SQLite"),
                        "example-03": tuple(f"example-part-{at:02}" for at in range(1, 10)),
                    },
                    tables.Cell.chip,
                )
            },
        ),
        # A run its body draws as a list's items, a dot between each.
        "dots": Example(
            '{% section "Example reads" %}{% data_table table %}{% endsection %}',
            lambda: {
                "table": _runs(
                    "Example reads",
                    ("Connection", "Reads"),
                    {
                        "example-main": ("example.read", "example.list"),
                        "example-admin": ("example.read", "example.write", "example.admin", "example.audit"),
                    },
                    lambda read: tables.Cell(read, readout=True),
                )
            },
        ),
    },
)
