import re
from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime, timedelta
from numbers import Number
from typing import Annotated, Any, Literal, override
from urllib.parse import parse_qs, unquote, urlsplit
lazy from dataclasses import replace

from django import template
from django.http import HttpRequest
from django.template import Context
from django.template.base import FilterExpression, Parser, Token, token_kwargs
from django.template.loader import render_to_string
from django.utils import dateformat, timezone
from django.utils.html import conditional_escape
from django.utils.safestring import SafeData, SafeString, mark_safe
lazy from django.conf import settings

from hq.platform.application.absence import Absent, DoesNotApply
from hq.platform.application.describe import Describe
from hq.platform.application.display_words import Code
from hq.platform.application.doors import interface_label as _interface_label
from hq.platform.application.entity_links import (
    Addressed,
    EntityLink,
    connection_anchor as anchor,
    declared_link as declared,
    entity_link,
    kind_label as label,
    record_link,
    web_url as _web_url,
)
from hq.platform.application.labels import (
    DOT_MARKUP,
    Listed,
    capfirst as _capfirst,
    dotted_html,
    human_bytes,
    short_commit as _short_commit,
    short_run as _short_run,
)
from hq.platform.application.line_breaks import boxed_words, breakable, button_words, code_spans, held
from hq.platform.application.moments import (
    WHEN_FORMS as _WORDS_FORMS,
    Span,
    moment,
    span as said,
    stamp_day,
    when_exact as _when_exact,
)
from hq.platform.application.money import money as _money
from hq.platform.application.printable import admitted
from hq.platform.application.quoted import Quoted
from hq.platform.application.tone import Phrase, Tone
from hq.platform.application.ui import (
    agreed as _agreed,
    counted as _counted,
    counted_forms,
    ended as _ended,
    measured as _measured,
    no_value,
    urgencies,
)
from hq.platform.core.held_values import format_html
from hq.platform.core.part_examples import records, tags
from hq.platform.core.template_literals import Reads, one_of, reading
from hq.platform.core.template_parts import Option, Part, Purpose, SlotsNode, answers, slotted
from hq.platform.core.templatetags.facts_tags import FACT
from hq.platform.core.templatetags.status_tags import urgency_tone
lazy from hq.domains.control_plane.provider_spec import expiry_phrase
lazy from hq.platform.application import freshness, references, security
lazy from hq.platform.application.decisions import Doing, doing
lazy from hq.platform.application.findings.derived import rule_of
lazy from hq.platform.application.freshness import Age, Freshness, age_of
lazy from hq.platform.application.moments import this_year
lazy from hq.platform.application.problems import problems_about as _problems_about
lazy from hq.platform.application.references import reference_of
lazy from hq.platform.application.request import identity as request_identity
lazy from hq.platform.application.security import Principal
lazy from hq.platform.application.sequences import named
lazy from hq.platform.application.where_it_runs import named_links as _named_links
lazy from hq.platform.core.oidc import SIGNED_IN_SESSION_KEY

register = template.Library()
register.filter("breakable", breakable, is_safe=True)
register.filter("boxed_words", boxed_words, is_safe=True)
register.filter("button_words", button_words, is_safe=True)
register.filter("code_spans", code_spans, is_safe=True)
register.filter("urgencies", urgencies)

# The one form a link to a page outside HQ takes, whichever tag writes it.
OUTSIDE_LINK = "partials/_outside_link.html"


@register.filter
@reading
def counted(count: Any, phrases: Annotated[tuple[str, str], Reads(counted_phrases)]) -> str:
    """``{{ n|counted:"project needs output,projects need output" }}``.

    One word may stand alone (``{{ n|counted:"change" }}``); a phrase gives both
    forms, comma separated, so its verb agrees too. See ``application.ui.counted``.
    The figure and its first word share a line (``line_breaks.held``).
    """
    return held(_counted(int(count or 0), *phrases))


@register.filter(is_safe=True)
def ended(text: str | Listed[str]) -> str:
    """``{{ lede|ended }}``: a line as a sentence, its full stop added unless
    it has one (``application.ui.ended``); markup stays markup."""
    said = _ended(text)
    return mark_safe(said) if isinstance(text, SafeData) else said  # noqa: S308 - markup it was handed, a stop added


@register.filter
@reading
def agreed(count: Any, phrases: Annotated[tuple[str, str], Reads(counted_phrases)]) -> str:
    """``{{ names|length|agreed:"it,them" }}``: ``counted``'s words without the
    figure, for words that agree with a count said elsewhere."""
    return _agreed(int(count or 0), *phrases)


@register.filter
@reading
def measured(value: Any, unit: Annotated[tuple[str, int | None], Reads(measured_unit)]) -> str:
    """``{{ miles|measured:"mi,2" }}``: a figure and its unit, or a word the
    count leaves alone (``measured:"more"``), as one value, so the word never
    opens a line alone below its number. A count of decimals after a comma
    rounds the figure as ``floatformat`` would (``"%,-1"``, only when not
    whole). For a measure no other value tag says (``bytes``, ``seconds``,
    ``money``) and a word ``counted`` would make plural. ``ui.measured``
    writes it; a missing figure is the missing mark, with no word."""

    if no_value(value):
        return empty_value()
    return held(_measured(value, *unit))


def measured_unit(argument: object) -> tuple[str, int | None]:
    """The filter argument as ``(unit, places)``; ``places`` is None when it is left out."""

    unit, comma, places = str(argument).rpartition(",")
    if not comma:
        return places, None
    try:
        return unit, int(places)
    except ValueError:
        raise template.TemplateSyntaxError(
            f"measured takes a unit and a count of decimals; got {argument!r}."
        ) from None


def counted_phrases(phrases: object) -> tuple[str, str]:
    """The filter argument as ``(one, many)``, the plural of a word left out
    spelled for it (``application.ui.counted_forms``)."""
    one, _, many = str(phrases).partition(",")
    return counted_forms(one.strip(), many.strip() or None)


def absence(value: Absent) -> SafeString:
    """An absent value as every page draws one: its words muted, its kind
    named for a probe (``absence.Absent``). The one drawing of absence, which
    ``empty_value``, ``or_empty`` and a table's cell all reach."""
    said = dotted_html(breakable(value.head), breakable(value.detail) if value.detail else "")
    return format_html('<span class="empty-value" data-absent="{}">{}</span>', value.kind, said)


def empty_value() -> SafeString:
    """The mark for a value that is not there, where there is no value to test:
    a value that does not apply (``absence``)."""
    return absence(DoesNotApply())


def dot() -> SafeString:
    """The middle dot between two parts of one line of text, after the first
    part. A no-break space holds it to that part, the drawn template moves it
    into the box that part ends on (``held_values.dots_held``), and the line
    may break only after it, so no line starts with a dot or holds one alone; a reader hears
    the two parts. A run of whole parts that is a list of its own is
    ``{% list kind="dots" %}``; Python joins text as ``labels.dotted`` does."""
    return mark_safe(DOT_MARKUP)  # noqa: S308 - HQ's own literal markup


def arrow() -> SafeString:
    """The arrow that ends a link onward, after its last word, held to it by
    a no-break space and never read: the link's words say where it goes."""
    return mark_safe('<span aria-hidden="true">&nbsp;&rarr;</span>')


@register.filter(name="bytes")
def bytes_(value: int | float) -> str:
    """``{{ n|bytes }}``: a byte count as ``human_bytes`` says it, the format the
    controller's readings already use. Never ``filesizeformat``, which says the
    same count differently."""

    return held(human_bytes(value))


@register.filter(is_safe=True)
def capfirst(value: object) -> str:
    """``{{ line|capfirst }}``: ``labels.capfirst`` in place of Django's filter
    of the name, so a template raises a first letter the one way, leaving a
    ``Code`` or ``Quoted`` value and an acronym as written."""

    return _capfirst(value)


@register.filter
def short_commit(sha: object) -> Code:
    """``{{ release.commit|short_commit }}``: a commit as every page names it
    (``labels.short_commit``)."""

    return _short_commit(sha)


@register.filter
def short_run(run_id: object) -> str:
    """``{{ run.id|short_run }}``: a run as every page names it in short (``labels.short_run``)."""

    return _short_run(run_id)


@register.filter
def money(value: Any) -> str:
    """``{{ amount|money }}``: "$1,234.50", the one way a page writes an amount.

    A negative amount takes a true minus sign and a missing one the mark for a
    missing value. Never ``floatformat`` and ``intcomma`` behind a dollar sign,
    which say a negative amount as "$-5.00".
    """

    return empty_value() if no_value(value) else _money(value)


@register.filter
def money_whole(value: Any) -> str:
    """``{{ amount|money_whole }}``: ``money`` without the cents, for a figure
    that is scanned, never reconciled."""

    return empty_value() if no_value(value) else _money(value, cents=False)


@register.filter
def or_empty(value: object) -> SafeString | Number:
    """The value, or the one muted mark for a value that is not there.

    Built in, so every HQ and extension template has it without a load. What
    is missing is ``ui.no_value``'s: zero is a value and is shown. A number
    passes as it is; anything else is what ``breakable`` makes of it. Markup
    around the value is ``{% present %}``'s.
    """
    if isinstance(value, Absent):
        return absence(value)
    if no_value(value):
        return empty_value()
    if not isinstance(value, bool) and isinstance(value, Number):
        return value
    return breakable(value)


def present(content: Callable[[], str], value: Annotated[Any, Describe("The value whose markup it holds.")]) -> str:
    """``{% present repo.release %}{% entity repo.release.link %}{% endpresent %}``:
    what the tag encloses, drawn only when ``value`` is there, and otherwise
    the mark ``or_empty`` draws, for a value shown in markup (a ``<code>``, a
    link, a status, an include) that the filter cannot hold. An absence is
    drawn with its reason."""

    if isinstance(value, Absent):
        return absence(value)
    return empty_value() if no_value(value) else content()


class PresentNode(template.Node):
    child_nodelists = ("nodelist",)

    def __init__(self, value: FilterExpression, nodelist: template.NodeList) -> None:
        self.value = value
        self.nodelist = nodelist

    @override
    def render(self, context: Context) -> str:
        return present(lambda: self.nodelist.render(context), self.value.resolve(context))


@register.tag("present")
def present_tag(parser: Parser, token: Token) -> PresentNode:
    bits = token.split_contents()
    if len(bits) != 2:
        raise template.TemplateSyntaxError("present takes one value: {% present value %}...{% endpresent %}")
    nodelist = parser.parse(("endpresent",))
    parser.delete_first_token()
    return PresentNode(parser.compile_filter(bits[1]), nodelist)


def _instant(value: object) -> date | datetime | None:
    """A datetime, a date, or either as an ISO stamp; None when it names neither."""

    if isinstance(value, date):  # a datetime is one too
        return value
    text = str(value or "").strip()
    found = moment(text) if "T" in text or " " in text else None
    return found if found is not None else stamp_day(text)


def _dated_mark(value: date) -> SafeString:
    """A day as a mark beside a dated row: its month over its day, and its year
    under them only when it is not this one. A horizon can run years out (a
    passport, a license), and month-and-day alone makes a correctly sorted list
    read as a sorting bug; the current year on every row would be noise on the
    rows that are actually soon."""

    if isinstance(value, datetime):
        value = timezone.localtime(value) if timezone.is_aware(value) else value
    year = (
        "" if value.year == this_year() else format_html('<span class="timeline-year">{}</span>', breakable(value.year))
    )
    return format_html(
        '<span class="eyebrow">{}</span><span class="timeline-day">{}</span>{}',
        breakable(dateformat.format(value, "M")),
        breakable(value.day),
        year,
    )


# What ``when`` can be asked for: the words ``application.moments`` declares,
# and the one form that is markup, a dated row's mark.
_WHEN_FORMS = {**_WORDS_FORMS, "mark": _dated_mark}


@register.filter
@reading
def when(value: object, form: Annotated[str, Reads(one_of(tuple(_WHEN_FORMS)))] = "") -> str:
    """``{{ moment|when }}``: the one way a page shows a moment, a date or an age.

    A ``<time>`` whose ``datetime`` is the instant as a machine reads it (what a
    table sorts on) and whose ``title`` is the exact moment, around the words
    ``application.ui`` writes in the form asked (``_WHEN_FORMS``, docs/Design.md).
    Takes a datetime, a date or an ISO stamp. Nothing shows the mark for a
    missing value; text that names no instant is shown as it came, its names held.
    """

    if no_value(value):
        return empty_value()
    found = _instant(value)
    if found is None:
        return breakable(value)
    return format_html(
        '<time datetime="{}" title="{}">{}</time>',
        found.isoformat(),
        _when_exact(found),
        _WHEN_FORMS[form](found),
    )


@register.filter
def last_read(value: object) -> SafeString:
    """``{{ moment|last_read }}``: when a reading was taken (``freshness.last_read``), its moment a ``when``."""

    return format_html("{} {}", freshness.LAST_READ, when(value))


@answers(register)
def reading_age_of(
    reading: Freshness | None = None,
    at: datetime | None = None,
    unread: Absent | None = None,
    tried: datetime | None = None,
) -> Age:
    """``{% reading_age_of reading at unread tried as age %}``: a reading's
    age in the one wording every page uses (``freshness.age_of``)."""

    return age_of(reading or None, at=at or None, unread=unread or None, tried=tried or None)


@register.filter
@reading
def when_text(value: object, form: Annotated[str, Reads(one_of(tuple(_WORDS_FORMS)))] = "") -> str:
    """``{{ moment|when_text }}``: the words ``when`` writes in a form,
    as plain text, where a ``<time>`` cannot stand: an attribute, or a line
    in a table cell, which sorts on the first ``<time>`` it holds. Nothing for
    a missing moment or text that names none."""

    found = _instant(value)
    return _WORDS_FORMS[form](found) if found is not None else ""


@register.filter
def signed_in(request: HttpRequest) -> str:
    """``{{ request|signed_in }}``: how long ago this session's sign-in was, in hours or days.

    Never minutes: a menu that counts them is a clock nobody asked for. The
    session says when its sign-in was; one that does not (a password sign-in)
    falls back on the account's last login.
    """

    session = getattr(request, "session", None)
    when = moment(str(session.get(SIGNED_IN_SESSION_KEY) or "")) if session is not None else None
    when = when or getattr(request_identity.signed_in(request), "last_login", None)
    if when is None:
        return ""
    age = timezone.now() - when
    if age < timedelta(hours=1):
        return "Signed in within the hour"
    return held(f"Signed in {Span(age)} ago")


@register.filter
@reading
def span(count: Any, unit: Literal["seconds", "minutes", "hours", "days", "weeks"] = "days") -> str:
    """``{{ days_left|span }}``, ``{{ run.seconds|span:"seconds" }}``: a count
    of a unit as a length of time, the one way a page says one (``moments.Span``);
    days below nothing are that long overdue."""

    try:
        return said(int(count)) if unit == "days" else Span(timedelta(**{unit: float(count)}))
    except TypeError, ValueError:
        return empty_value()


@register.filter
def expiry(value: object) -> str:
    """``{{ not_after|expiry }}``: "Expires in 87 days · Dec 22", the one phrasing HQ uses for an end date."""

    return held(expiry_phrase(str(value or "")))


@register.filter
def readable(value: object) -> str:
    """A value that may be an ISO 8601 timestamp: ``when`` if it is, its names held if not."""

    if not isinstance(value, str) or "T" not in value:
        return breakable(value)
    return when(value)


@register.filter
def then(value: object, marks: object) -> str:
    """``marks`` split at ``|``: the first when ``value`` holds, the second
    (or none) when it does not. The mark a value takes depends on what the
    sentence says after it (``{% with mark=relay|then:"," %}``), and
    ``yesno`` cannot say a comma."""

    yes, _, no = str(marks).partition("|")
    return yes if value else no


def _request(context: Context) -> HttpRequest | None:
    """The request being drawn: the one a context carries, which an ``{% include ...
    only %}`` keeps, or else the variable a plain ``Context`` was given."""

    request: HttpRequest | None = getattr(context, "request", None) or context.get("request")
    return request


def _is_this_page(context: Context, url: str) -> bool:
    """Whether ``url`` is the page being rendered, not a fragment of it."""

    request = _request(context)
    if request is None or not url or "#" in url:
        return False
    parts = urlsplit(url)
    return not parts.netloc and unquote(parts.path) == request.path


@answers(register, takes_context=True)
def is_this_page(context: Context, url: object) -> bool:
    """``{% is_this_page url as here %}``: whether ``url`` is the view being
    drawn, its path and its query: a control that would only lead there is
    the view's own state, never a way to it."""

    address, request = str(url or ""), _request(context)
    return (
        request is not None
        and _is_this_page(context, address)
        and parse_qs(urlsplit(address).query) == parse_qs(request.META.get("QUERY_STRING", ""))
    )


def entity(
    context: Context,
    link: Annotated[
        Any, Describe("The thing's link, as the link builder answered for it or a record's read writes it.")
    ],
    code: Annotated[bool, Describe("Its name drawn as code.")] = False,
    label: Annotated[Any, Describe("The words it is named by, in place of its own.")] = "",
    mark: Annotated[Any, Describe("The punctuation after the name, held to it.")] = "",
    lead: Annotated[Any, Describe('Words said quietly before the name ("at", "by"), held to it.')] = "",
) -> SafeString:
    """One entity name, as the link builder answered for it.

    ``link`` is an ``application.entity_links.EntityLink``, or a record's mapping of one. Every mention of an
    entity on a page renders here, marked ``data-entity``. An external link
    opens in a new tab without a way back to this page. A link to the page it
    is on renders as plain text. ``mark`` is the punctuation after the name,
    held to it as ``breakable`` holds it. ``lead``
    is the muted words before it, which a line never leaves at its end alone.
    """
    named = _named(context, link, code=code, label=label, mark=mark)
    if not lead:
        return named
    return format_html('<span class="led"><span class="muted">{}</span> {}</span>', lead, named)


def _named(
    context: Context, given: EntityLink | Mapping[str, Any] | None, *, code: bool, label: object, mark: str
) -> SafeString:
    """The name ``entity`` draws, before any words it leads with."""

    link = EntityLink(**given) if isinstance(given, Mapping) else given
    if link is None:
        return empty_value() + conditional_escape(mark)
    # A count of nothing is still a name to show.
    # Words that carry a tone (a ``Phrase``) are drawn in it, as ``{% status %}`` draws them.
    tone = label.tone if isinstance(label, Phrase) else ""
    toned = format_html(' class="toned tone-{}"', tone) if tone else ""
    if label is not None and label != "":
        link = replace(link, label=str(label))
    name = format_html("<code>{}</code>", breakable(link.label, mark)) if code else breakable(link.label, mark)
    if link.url and not link.external and _is_this_page(context, link.url):
        return format_html('<span{} data-entity="{}">{}</span>', toned, link.kind_label, name)
    if link.url and link.external:
        return mark_safe(  # noqa: S308 - the template's own escaped output
            render_to_string(
                OUTSIDE_LINK,
                {
                    "url": link.url,
                    "arrow": True,
                    "entity": link.kind_label,
                    "content": name,
                    "css": "toned" if tone else "",
                    "tone": tone,
                },
            ).strip()
        )
    if link.url:
        return format_html(
            '<a href="{}"{} data-entity="{}"{}>{}</a>',
            link.url,
            toned,
            link.kind_label,
            format_html(' title="{}"', link.title) if link.title else "",
            name,
        )
    return format_html('<span{} data-entity="{}">{}</span>', toned, link.kind_label, name)


def cell_line(text: object, url: str = "", *, lines: Literal[1, 2] = 2) -> SafeString:
    """One fact in a table cell written as a line (``.cell-line``), a link when
    ``url`` is given: its names held as ``breakable`` holds them, its words cut
    by the line's own box, and a cut one reads whole as any cut value does
    (tables.js, ``markCut``). It takes two lines at most, or one (``lines=1``)
    for a fact that keeps its row as tall as its neighbors.
    ``{% cell_line text=... %}`` draws it."""

    inside = breakable(text)
    one = format_html(' data-lines="{}"', lines) if lines == 1 else ""
    if url:
        return format_html('<a class="cell-line"{} href="{}">{}</a>', one, url, inside)
    return format_html('<span class="cell-line"{}>{}</span>', one, inside)


def _cell_line_frame(_name: str, given: dict[str, Any]) -> dict[str, Any]:
    """The partial's variables: the first line drawn from ``text`` when the
    tag stands alone (the markup it encloses otherwise), and the second line's
    words held as ``breakable`` holds them unless they are markup already."""

    text, detail = given["text"], given["detail"]
    line = cell_line(text, given["url"], lines=given["lines"]) if text not in ("", None) else ""
    below = detail if isinstance(detail, SafeData) else breakable(detail) if detail not in ("", None) else ""
    return {"line": line, "lines": given["lines"], "detail": below}


CELL_LINE = Part(
    purpose=Purpose.VALUES,
    name="cell_line",
    rules="""
    A fact in a cell with a quiet line under it (a name over its kind, a change over its risk) is `{%
    cell_line %}`. Its words alone are `{% cell_line text=... url=... %}`. Markup is its block, its
    second line after `{% detail %}`: `{% cell_line %}{% entity link %}{% detail %}Docker host{%
    endcell_line %}`. The part draws that line on its own, so no page writes a break or styles a line
    of its own. No template writes a `<br>`: the `line-break` shape refuses one, in an extension too.
    """,
    classes=("cell-line", "cell-detail"),
    partial="partials/_cell_line.html",
    parts=("content", "detail"),
    about=(
        "A fact in a table cell as a line of its own, and the words said quietly on the line under it: "
        "given `text=` it encloses nothing, its words a link to `url=`; a line of markup is its block, "
        "its second line after `{% detail %}`. A second line that is a status, code or a link is a "
        "`{% list %}` item."
    ),
    options={
        "text": Option(about="Its words, which make it one tag with no end."),
        "url": Option(about="The page its words link to."),
        "detail": Option(about="The words of the line under it, said quietly."),
        "lines": Option(
            default=2, choices=(1, 2), about="The lines its first line may take: one keeps its row as tall as the rest."
        ),
    },
    bare_with="text",
    shape=_cell_line_frame,
    public=True,
    example='{% cell_line %}{% entity "machine"|entity_of:"example-host-01" %}{% detail %}Docker host{% endcell_line %}',
)


@register.tag(name="cell_line")
def compile_cell_line(parser: Parser, token: Token) -> SlotsNode:
    bits = token.split_contents()[1:]
    given = token_kwargs(list(bits), parser)
    if len(given) != len(bits) or not CELL_LINE.admits(set(given)):
        raise template.TemplateSyntaxError(CELL_LINE.refused())
    if CELL_LINE.bare_with in given:
        return SlotsNode(CELL_LINE, {}, given)
    if "url" in given:
        raise template.TemplateSyntaxError("cell_line url= links its text=; a line of markup holds its own link")
    content = parser.parse(("detail", "endcell_line"))
    parts = {"content": content, "detail": template.NodeList()}
    if parser.next_token().contents == "detail":
        parts["detail"] = parser.parse(("endcell_line",))
        parser.delete_first_token()
    return SlotsNode(CELL_LINE, parts, given)


# The template contract reads a tag's parameters from what it wraps.
compile_cell_line.__wrapped__ = CELL_LINE  # type: ignore[attr-defined]  # a function's attribute, which typeshed does not declare


def _viewer(context: Context) -> Principal:
    """Who the page is rendered for, as the application asks about them."""

    return security.web_principal(context["request"].user)


def reference(
    context: Context,
    row: Annotated[Any, Describe("The record that holds the reference.")],
    field: Annotated[str, Describe("The field it is held in.")],
) -> EntityLink | None:
    """``{% reference expense "paid_from" as account %}``: the link for the
    reference a row holds, for ``{% entity %}``. None when it holds none, or
    one this viewer may not be told about."""

    return reference_of(row, field, principal=_viewer(context))


def referenced_by(
    context: Context,
    thing: Annotated[Any, Describe("A record, or the kind of thing it is.")],
    identity: Annotated[Any, Describe("Given a kind, what its page is addressed by.")] = "",
) -> dict[str, Any]:
    """Everything that names a thing, for that thing's page: a card per kind
    of reference, as every related list is drawn (``partials/_related.html``).

    ``{% referenced_by vehicle %}`` for a row of a model that can be referred
    to; ``{% referenced_by "machine" machine.name %}`` for a kind and what its
    page is addressed by. One statement, whatever names it.
    """

    principal = _viewer(context)
    if isinstance(thing, str):
        found = references.referenced_by(thing, str(identity), principal=principal)
    else:
        found = references.referenced_by_row(thing, principal=principal)
    return {"groups": found, "request": context.get("request")}


@register.filter
def interface_label(value: str | Iterable[str] | None) -> str:
    """An interface, or a list of them joined, as the audit log names it: ``mcp`` reads "MCP"."""

    if isinstance(value, str):
        return _interface_label(value)
    return ", ".join(_interface_label(interface) for interface in value or ())


@register.filter
def kind_label(kind: object) -> str:
    """What a registry kind is called in a sentence: ``tailscale.device`` reads "Tailnet device"."""

    return label(str(kind or ""))


@register.filter
def entity_of(kind: object, identity: object) -> EntityLink:
    """``{% entity "machine"|entity_of:name %}``: the link builder's answer for one thing."""

    return entity_link(str(kind), str(identity or ""))


@register.filter
def declared_link(link: Any) -> EntityLink:
    """A link an emitter declared (a label and a url), as an entity mention."""

    return declared(link.label, link.url)


@register.filter
def outside(url: object) -> EntityLink:
    """``{% entity url|outside label=name %}``: a page outside HQ, named.

    A url that is not a web address leaves the name unlinked, so a page builds
    no href from data HQ did not write (``web_url``)."""

    return declared("", _web_url(url), kind="dependency")


@register.filter
def record(row: Addressed | None, section: object = "") -> EntityLink | None:
    """``{% entity row|record label=row.name %}``: a record named by its own
    page, which its model declares (``get_absolute_url``), never a route and
    key a template spells; ``row|record:"updates"`` opens it at ``#updates``.
    No record names nothing, drawn as the missing mark."""

    return None if row is None else record_link(row, str(section or ""))


@register.filter
def connection_anchor(ref: object) -> str:
    """The id of a connection's row, the target of its entity link."""

    return anchor(str(ref or ""))


# An identifier: a key, a hostname, an address, a path, a port spec. Anything
# with a character plain prose does not use.
_IDENTIFIER = re.compile(r"[-_./:@=#]")


def reads_as_code(text: str) -> bool:
    """Whether a readout shows ``text`` as an identifier in code: a ``Code``
    value always, a ``Quoted`` one never, by its kind."""

    if isinstance(text, Code | Quoted):
        return isinstance(text, Code)
    return " " not in text.strip() and bool(_IDENTIFIER.search(text))


@register.filter
def readout(value: object) -> SafeString:
    """A value as a readout shows it: an identifier in code, anything a person
    would write in a sentence (a count, a word, a phrase) as text.

    Every value in code made "11", "On" and "Need approval" look like keys to
    copy, and put a gray chip around each number in a list of three numbers.
    """

    shown = admitted(value)
    text = shown if isinstance(shown, str) else str(shown)
    if reads_as_code(text):
        return format_html("<code>{}</code>", breakable(text))
    # A phrase can still name something ("restart example-web"): its names
    # are held as tokens, its words stay text.
    return breakable(text)


@register.filter
def host(url: object) -> str:
    """The host a web address names: what an outside link says it opens."""

    return urlsplit(str(url or "")).hostname or ""


@register.filter
def web_url(value: object) -> str:
    """An href from data someone else wrote: http(s) or nothing."""

    return _web_url(value)


@register.filter
def named_links(text: str) -> tuple[EntityLink | str, ...]:
    """Free text as plain stretches and the links of the names HQ knows in
    it, for ``partials/_linked_text.html``."""
    return _named_links(text)


def open_problems(
    context: Context,
    *,
    otherwise: Annotated[Any, Describe("The queue's rows it draws where nothing is open about the page.")] = (),
) -> dict[str, Any]:
    """The open problems about the thing this page shows, found by the page's
    own address, as ``partials/_problems.html`` draws them. One read of a
    stored answer, made only by a page that asks."""

    request = context.get("request")
    found = _problems_about(request.path, _viewer(context)) if request is not None else ()
    return {"problems": found or tuple(otherwise or ())}


@register.filter
def urgent(problems: Iterable[object] | None) -> list[object]:
    """The urgent ones of ``problems``: the only ones framed above a page."""
    return [item for item in problems or () if urgency_tone(item) == Tone.SERIOUS]


@register.filter
def not_urgent(problems: Iterable[object] | None) -> list[object]:
    """The rest of ``problems``, each drawn as a line."""
    return [item for item in problems or () if urgency_tone(item) != Tone.SERIOUS]


def _moving(row: Mapping[str, Any]) -> bool:
    """Whether ``row`` is no problem of its reader's: it waits on work
    moving on its own (``decisions.doing``), or it is a workflow instance's
    own row whose step has not failed (work a person set going)."""

    if doing(row) is Doing.WAITING:
        return True
    return named(rule_of(row["key"])) is not None and row.get("status") != Tone.SERIOUS


@register.filter
def under_way(rows: Iterable[Mapping[str, Any]] | None) -> list[Mapping[str, Any]]:
    """The rows of ``rows`` of work under way or just ended (``_moving``)."""
    return [row for row in rows or () if _moving(row)]


@register.filter
def not_under_way(rows: Iterable[Mapping[str, Any]] | None) -> list[Mapping[str, Any]]:
    """The rest of ``rows``: what is open for someone to do."""
    return [row for row in rows or () if not _moving(row)]


@answers(register)
def rendered_copy() -> datetime | None:
    """When this saved copy of HQ was saved (``SEVERINO_RENDERED_COPY``), which
    is the moment it was rendered; None for a running HQ."""

    return timezone.now() if settings.SEVERINO_RENDERED_COPY else None


slotted(
    library=register,
    part=Part(
        purpose=Purpose.VALUES,
        name="outside_link",
        classes=("external-link",),
        draws=(FACT,),
        partial=OUTSIDE_LINK,
        about=(
            "A link to a page outside HQ around markup of the page's own (a chip, an icon, a card); "
            "a name is `{% entity url|outside label=name %}`."
        ),
        options={
            "url": Option(about="Where it leads; anything but a web address draws what it holds, unlinked."),
            "css": Option(about="The classes of where it stands."),
            "tone": Option(about="A status tone its words are drawn in."),
            "tip": Option(about="What a press or a hover shows, in place of the page it opens."),
            "title": Option(about="Its `title`, which otherwise names the page it opens."),
            "label": Option(about="The name a reader hears, for a link whose markup says none."),
            "modal": Option(about="The dialog it opens where script runs, the page being its fallback."),
            "entity": Option(about="The kind of thing it names, as `data-entity`."),
        },
        public=True,
        example='{% outside_link url="https://example.com/docs/" %}<span class="tag">Docs</span>{% endoutside_link %}',
    ),
)
slotted(
    library=register,
    part=Part(
        purpose=Purpose.VALUES,
        name="empty_value",
        about="The mark for a value that is not there, where there is no value to test; `|or_empty` tests one.",
        function=empty_value,
        public=True,
        example="{% empty_value %}",
    ),
)
slotted(
    library=register,
    part=Part(
        purpose=Purpose.VALUES,
        name="dot",
        rules="""
        A dot between two parts of a line is `{% dot %}` and a link's onward arrow `{% arrow %}`, each
        written after its part. A no-break space joins the mark to that part, the loader takes out any
        space written before the tag and the drawn template moves a dot into the box its part ends on
        (`held_values`), and a reader never hears it, so no line starts with a mark or holds one alone. A run of whole parts is `{% list kind="dots" %}`; any other mark is
        the text of an `aria-hidden` element. Text built in Python joins its parts with `dotted(...)`
        (`hq_sdk.ui`), which holds each dot to the part before it, and `breakable` draws that dot as this
        tag does; markup built in Python joins with `dotted_html(...)`.
        """,
        about="The middle dot between two parts of one line, written after the first.",
        function=dot,
        public=True,
        example=tags.DOT,
        states=tags.DOT_STATES,
    ),
)
slotted(
    library=register,
    part=Part(
        purpose=Purpose.VALUES,
        name="arrow",
        about="The arrow that ends a link onward, written after its last word.",
        function=arrow,
        public=True,
        example='<a href="/example/">All of them{% arrow %}</a>',
        states=tags.ARROW_STATES,
    ),
)
slotted(
    library=register,
    part=Part(
        purpose=Purpose.VALUES,
        name="entity",
        about="One thing named, as the link builder answered for it: a link to its page, or its name.",
        function=entity,
        public=True,
        example=tags.ENTITY,
        states=tags.ENTITY_STATES,
    ),
)
slotted(
    library=register,
    part=Part(
        purpose=Purpose.VALUES,
        name="reference",
        about="The link for the reference a record holds, for `{% entity %}`, or none the viewer may not see.",
        function=reference,
        public=True,
        example=tags.REFERENCE,
    ),
)
slotted(
    library=register,
    part=Part(
        purpose=Purpose.PROBLEMS,
        name="open_problems",
        about="The open problems about the thing a page shows, found by the page's own address.",
        rules="""
        A thing's page, a host record's or an extension's, draws what is open about it with
        `{% open_problems %}`: each queue item whose subject is the page's own address, read for its
        viewer, as `partials/_problems.html` draws them. A finding about a record (`Finding.about`)
        has that record's page as its subject, so the record's page draws it.
        """,
        partial="partials/_open_problems.html",
        function=open_problems,
        public=True,
        example=records.OPEN_PROBLEMS,
    ),
)
slotted(
    library=register,
    part=Part(
        purpose=Purpose.RECORDS,
        name="referenced_by",
        about="Everything that names a thing, for that thing's page, a card per kind of reference.",
        partial="partials/_related.html",
        function=referenced_by,
        public=True,
        example=tags.REFERENCED_BY,
    ),
)
# The template contract reads a tag's declaration from what it wraps.
present_tag.__wrapped__ = Part(  # type: ignore[attr-defined]  # a function's attribute, which typeshed does not declare
    purpose=Purpose.VALUES,
    name="present",
    about="What it encloses, drawn only when the value is there, else the mark for a missing value.",
    function=present,
    public=True,
    example=tags.PRESENT,
    states=tags.PRESENT_STATES,
)
