"""The component catalog: each shared part filled the way an extension's page
fills it, which no host page does, drawn through its own partial or tag on a
page of its own and held by the whole survey. Each part's examples are its
entries: its ``example`` and each of its ``states``, declared on its ``Part``.
A family module under ``families/`` holds what a part's examples do not, the
entries that draw several parts together, each named by its family's prefix
(``table/``, ``form/``); a new family is a new module there and one import
below."""

import functools
import re
from dataclasses import dataclass

from django.template import Context
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.html import escape
from django.utils.text import slugify

from hq.domains.control_plane import inbound_worker
from hq.platform.application.labels import capfirst
from hq.platform.application.printable import format_html
from hq.platform.application.short_lists import short_list
from hq.platform.application.tables import Cell
from hq.platform.application.ui import PageNavigation, PageSection, counted
from hq.platform.core.drawn_tables import drawn
from hq.platform.core.template_contract import parts
from hq.platform.core.template_parts import Example, Part, Purpose
from hq.platform.core.templatetags.stylesheet_tags import sheet_links
from hq.platform.core.templatetags.value_tags import code_spans
from hq.platform.core.tests.browser.catalog.common import alone, page as entry_page
from hq.platform.core.tests.browser.catalog.families import chart, form, graph, status, table
lazy from hq.platform.core.tests.browser.serving import NONCE


def default_name(each: Part) -> str:
    """The name of a part's default entry: ``part/`` and its tag, or its
    partial's name when it has none."""

    stem = each.name or each.partial.rpartition("/")[2].removesuffix(".html").lstrip("_")
    return f"part/{stem.replace('_', '-')}"


@functools.cache
def _defaults() -> dict[str, Part]:
    """Every part by the name of its default entry."""

    return {default_name(each): each for each in parts()}


def words_of(name) -> str:
    """An entry's name as a reader says it: ``part/allocation-legend`` is
    "Allocation legend"."""

    return capfirst(name.partition("/")[2].replace("-", " "))


@dataclass(frozen=True, slots=True)
class Shelf:
    """The entries one page of the Design page's draws, in the catalog's
    order: a part's default and each of its states, or a family's. ``part``
    is the part whose entries they are, None for a family."""

    title: str
    entries: tuple[str, ...]
    part: Part | None = None


def _assembled(*families) -> tuple[dict[str, Example], dict[str, Shelf]]:
    """Each part's default under its name and each of its states under the
    default's name and the state's, then every family's ``ENTRIES``, each in
    its module's own order, every name its family's prefix; and the shelf
    each is drawn on, under the address it has below the Design page. An
    entry of the frame holds to a page's edge, so no shelf draws one."""

    catalog: dict[str, Example] = {}
    shelves: dict[str, Shelf] = {}

    def shelved(address, title, entries, part=None):
        if drawn := tuple(name for name in entries if not catalog[name].frame):
            shelves[address] = Shelf(title, drawn, part)

    for name, each in sorted(_defaults().items()):
        states = {f"{name}-{state}": example for state, example in each.states.items()}
        catalog |= {name: each.default(), **states}
        shelved(name.removeprefix("part/"), words_of(name), (name, *states), each)
    for family in families:
        prefix = family.__name__.rpartition(".")[2]
        if strays := [name for name in family.ENTRIES if not name.startswith(f"{prefix}/")]:
            raise ImportError(f"families/{prefix}.py holds entries of another family: {strays}")
        catalog |= family.ENTRIES
        shelved(f"families/{prefix}", capfirst(prefix), family.ENTRIES)
    # Each example's context is built as it is drawn, on the clock its drawer holds.
    return catalog, shelves


CATALOG, SHELVES = _assembled(chart, form, graph, status, table)

# The events Worker's static pages, which HQ draws for no request
# (`inbound_worker.pages`), each held by the survey as an entry is.
WORKER = {f"worker/{file.removesuffix('.html')}": file for file in (inbound_worker.ROOT, inbound_worker.MISSING)}
# The pages the catalog draws.
PAGES = (*CATALOG, *WORKER)
# The axe rules the Design page and each page below it leave out, with why,
# held everywhere else.
DESIGN_LEAVES_OUT = {
    "landmark-unique": "each entry is held to it on its own page; a page of many parts repeats their landmarks by design",
}
# An entry's name over it, as a section heads itself.
NAME = "partials/_section_head.html"
# The map of the Design page's groups, as a page draws its own.
NAVIGATION = "partials/_page_navigation.html"
# The column an entry is drawn in on a page of its own.
COLUMN = '<div class="content">{}</div>'
# A control's autofocus, as a tag draws it. A part takes the focus of the page
# it stands on; on the Design page that page is many parts', which the first
# such part would scroll to on load, so it draws none.
AUTOFOCUS = re.compile(r"(<[a-zA-Z][^<>]*?)\s+autofocus(?:=(?:\"[^\"]*\"|'[^']*'|[^\s>]*))?(?=[\s/>])")
# A link of a part to an address of HQ's, as a tag draws it. An example's
# addresses are made up, so on the Design page each such link points at one
# fragment no element of the page holds, which keeps the reader where they
# are and costs a new entry nothing (a shadow root's ids are never looked up).
OWN_LINK = re.compile(r'(<a\b[^<>]*?\shref=")/(?!/)[^"]*(")')
NOWHERE = "#example"
# A start tag, and where its form would send a press. An example shows a
# part and never acts, and the page's scripts, which would answer a press,
# never reach a shadow root, so on the Design page each form loses its
# address and method and submits as `method="dialog"`, which outside a dialog
# does nothing and inside one closes it.
TAG = re.compile(r"<[a-zA-Z][^<>]*>")
SENDS = re.compile(r"\s(?:action|formaction|method|formmethod)=(?:\"[^\"]*\"|'[^']*'|[^\s>]*)")
FORM = re.compile(r"^<form\b", re.IGNORECASE)


def _inert(tag: re.Match) -> str:
    kept = SENDS.sub("", tag.group(0))
    return FORM.sub('<form method="dialog"', kept)


def _specimen(name, heading, *, lede="", aside="") -> str:
    """The entry ``name`` in a region named for it, under ``heading``.

    Its part is drawn in a shadow root of its own, written in the markup
    (`<template shadowrootmode>`), in the column it stands in on its own page.
    Its ids, and what points at them (a label, a popover, a dialog, a
    button's form), are the part's alone there, so no example meets another
    or the page around it, and the page's scripts, which read the document,
    never act on one. Focus does cross a shadow root, so no part keeps its
    autofocus (``AUTOFOCUS``), a link does leave the page, so each of HQ's
    addresses points nowhere on it (``OWN_LINK``), and a form would send a
    press, so none does (``SENDS``).

    Every root adopts the one copy of HQ's sheets the page builds as it is
    first drawn (js/specimens.js); without script, each links the sheets."""

    head = render_to_string(NAME, {"heading": heading, "lede": lede, "aside": aside})
    markup = TAG.sub(_inert, OWN_LINK.sub(rf"\g<1>{NOWHERE}\g<2>", alone(CATALOG[name], name)))
    part = COLUMN.format(AUTOFOCUS.sub(r"\1", markup))
    return (
        f'<div role="region" aria-label="{escape(name)}">'
        f"{head}"
        f'<div class="specimen"><template shadowrootmode="open"><noscript>{sheet_links()}</noscript>{part}'
        "</template></div></div>"
    )


def shelf_body(address) -> str:
    """The page of the shelf at ``address``: each of its entries under its
    name, in the catalog's order."""

    return _drawn(
        _specimen(name, escape(words_of(name)), aside=format_html("<code>{}</code>", name))
        for name in SHELVES[address].entries
    )


def index_body() -> str:
    """The Design page: the parts grouped by what each does for a reader
    (``Part.purpose``), a map of the groups over them; each part's default
    entry under the part's name, which opens the page of its states, and what
    the part is; then each family, which draws several parts together, as a
    place to go."""

    def at(address):
        return reverse("design", args=[address])

    # A group heads its parts at their own level: a part an entry draws may
    # head a page (h1), and the next part's heading follows it one level on.
    def group(heading, count, body):
        anchor = f"design-{slugify(heading)}"
        sections.append(PageSection(anchor, heading))
        return render_to_string(NAME, {"heading": heading, "id": anchor, "count": count}) + "".join(body)

    sections: list[PageSection] = []
    groups = []
    for purpose in Purpose:
        shelves = {address: shelf for address, shelf in SHELVES.items() if shelf.part and shelf.part.purpose == purpose}
        groups.append(
            group(
                purpose,
                len(shelves),
                (
                    _specimen(
                        shelf.entries[0],
                        format_html('<a href="{}">{}</a>', at(address), shelf.title),
                        lede=code_spans(shelf.part.about),
                        aside=format_html('<a href="{}">{}</a>', at(address), counted(states, "state"))
                        if (states := len(shelf.entries) - 1)
                        else "",
                    )
                    for address, shelf in shelves.items()
                    if shelf.part
                ),
            )
        )
    families = short_list(
        "Families",
        (
            (Cell(shelf.title, at(address)), counted(len(shelf.entries), "entry"))
            for address, shelf in SHELVES.items()
            if shelf.part is None
        ),
    )
    groups.append(
        group(
            "Families", len(families.rows), [render_to_string("partials/_data_table.html", drawn(families, Context()))]
        )
    )
    navigation = render_to_string(NAVIGATION, {"navigation": PageNavigation(tuple(sections), label="Groups")})
    return _drawn([navigation, *(f"<div>{each}</div>" for each in groups)])


def _drawn(regions) -> str:
    return f'<div class="design-gallery">{"".join(regions)}</div>'


def page(name) -> str:
    """The page ``name`` of ``PAGES`` is drawn on."""

    if name in WORKER:
        return _worker_pages()[WORKER[name]]
    return entry_page(CATALOG[name], name)


@functools.cache
def _worker_pages() -> dict[str, str]:
    """The Worker's pages, with the nonce a page a test puts together carries."""

    return inbound_worker.pages(csp_nonce=NONCE)


def part_of(name):
    """The shared part the page ``name`` of ``PAGES`` is the default entry
    of, drawn from its ``Part.example``, or None."""

    return _defaults().get(name)


def premise_of(name):
    """The probe of what the page ``name`` of ``PAGES`` must draw to stand
    for its state (`Entry.premise`), or None."""

    return CATALOG[name].premise if name in CATALOG else None
