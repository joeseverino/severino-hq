"""The widths the gates read a page at, and the table regions the stylesheet draws at them."""

import re
from dataclasses import dataclass

from hq.platform.core.stylesheets import stylesheet

# The widths the gates read a page at, declared once. A set that reads more
# says why beside it; a test with a width of its own (a dashboard's pairs, a
# wide table on a desktop) names it where it is read.
#
# The phone HQ is read on: its viewport in CSS pixels.
PHONE_SCREEN = (402, 874)

# Where a frame across most of the page has the room to be judged empty.
WIDE = 1360

# A phone, a tablet held upright, a laptop: the screens every sweep reads.
WIDTHS = (PHONE_SCREEN[0], 820, WIDE)

# A palette is a color per token, the same at every width, so the narrowest
# and widest of WIDTHS read every part either palette draws.
PALETTE_AT = (WIDTHS[0], WIDTHS[-1])

# The narrowest phone a page must still fit.
NARROWEST = 320

# The widest window a sweep reads, far past where any page stops changing
# shape: past the last viewport query a region only grows.
LARGEST = 3840

# The sparse estate is read across the stylesheet's media queries as well: at
# the narrowest phone, a tablet's short side, and the widest window the
# `max-width: 1280px` rules hold, which WIDE is past.
SPARSE_WIDTHS = (NARROWEST, PHONE_SCREEN[0], 768, 1280)

# The least a control is hit through, either way, in CSS pixels (WCAG 2.5.8),
# which the stylesheet's `--target-min` is held to.
TARGET_MIN = 24


def _found(pattern, css, what):
    match = re.search(pattern, css)
    if not match:
        raise AssertionError(f"The stylesheet no longer says {what} the way the browser gate reads it ({pattern})")
    return match


def wide_tables(css, region):
    """The narrowest viewports whose table region is ``region`` wide."""

    page, card = first_viewports(css, region)
    # Two viewports this close stretch the same columns, so the wider holds both.
    return region, (card,) if card - page <= 50 else (page, card)


def first_viewports(css, region):
    """The narrowest viewports whose table region is ``region`` wide: the
    page's own region, inside the content's padding
    (`--content-pad: clamp(a, b vw, c)`) and the border of the surface that
    scrolls it, and one in a card, which adds its border and inline padding."""

    low, share, high = map(
        float, _found(r"--content-pad: clamp\((\d+)px, ([\d.]+)vw, (\d+)px\)", css, "the content's padding").groups()
    )
    space = _found(
        r"\.card \{ padding: var\(--surface-inset, var\(--space-\d+\) var\((--space-\d+)\)\)", css, "a card's padding"
    ).group(1)
    padding = float(_found(rf"{space}: (\d+)px;", css, "a card's inline padding").group(1))
    border = float(_found(r"border: var\(--surface-border, (\d+)px solid", css, "a surface's border").group(1))

    def first(inset):
        width = region
        while width - 2 * (min(max(low, share * width / 100), high) + inset) < region:
            width += 1
        return width

    return first(border), first(padding + border)


# The laptop windows where a table region has only just become 1000px wide,
# where a wide table has the least room, are read besides WIDTHS on a page
# that draws a table.
_, WIDE_TABLES = wide_tables(stylesheet(), 1000)


def _with_wide_tables(widths, draws_a_table):
    """Each of ``widths`` and WIDE_TABLES, narrowest first, a WIDE_TABLES
    width only where ``draws_a_table()``, asked of the page the last width
    left loaded, says so: a table is in a page at every width, so the phone
    it is first read at knows."""

    for width in sorted({*widths, *WIDE_TABLES}):
        if width in WIDE_TABLES and not draws_a_table():
            continue
        yield width


@dataclass(frozen=True)
class Judged:
    """How the gates judge one kind of page, which `dev:look --rule survey`
    reads too, so a survey that passes is a sweep that passes: at
    ``widths``, with WIDE_TABLES added on a page that draws a table when
    ``wide_tables``, judged again with every fold open when ``opened`` (with
    script, every row a reader can open opened too, by its own toggle), with
    each popover hung from an anchor shown among the open folds at each of
    ``popovers_at``, and when ``every_width``, its tables read at every
    window width from its first load (`table_defects_at_every_width`)."""

    widths: tuple[int, ...]
    wide_tables: bool = False
    opened: bool = False
    popovers_at: tuple[int, ...] = ()
    every_width: bool = False

    def at(self, draws_a_table=lambda: False):
        """Each width a page of this kind is judged at, narrowest first:
        ``draws_a_table()`` asks the page the last width left loaded."""

        if self.wide_tables:
            return _with_wide_tables(self.widths, draws_a_table)
        return iter(sorted(self.widths))


# A page once its script has run.
SCRIPTED = Judged(WIDTHS, wide_tables=True)

# A dense page once its script has run, where tables hold the most rows: its
# tables read at every width too.
DENSE = Judged(WIDTHS, wide_tables=True, every_width=True)

# A page as the server drew it: nothing reads the width it loaded at, and a
# popover is read at the phone, where one has the least room.
UNSCRIPTED = Judged(WIDTHS, opened=True, popovers_at=(WIDTHS[0],))

# A catalog entry, drawn without script across the stylesheet's media queries.
ENTRY = Judged(SPARSE_WIDTHS, opened=True, popovers_at=SPARSE_WIDTHS)

# A catalog entry once its script has run, at the same widths and the laptop
# window where a wide table has the least room: again with every fold and row
# open, and its tables read at every width. Its popovers are the unscripted
# entry's, which shows each.
SCRIPTED_ENTRY = Judged(SPARSE_WIDTHS, wide_tables=True, opened=True, every_width=True)

# A list filled with the longest values its model holds, its rows opened.
LIST = Judged((NARROWEST, *WIDTHS, *WIDE_TABLES), opened=True)


def viewport_queries(css):
    """Each viewport width query the stylesheet asks, as `matchMedia` takes it."""

    css = re.sub(r"/\*.*?\*/", " ", css, flags=re.DOTALL)
    return sorted({query.strip() for query in re.findall(r"@media([^{]*\bwidth\b[^{]*)\{", css)})


def query_edges(queries):
    """The first width at which each of the viewport ``queries`` starts or
    stops holding, from the narrowest phone to the widest sweep: between two
    of them every query holds as it did."""

    edges = set()
    for query in queries:
        bounds = re.findall(r"\((min|max)-width:\s*(\d+)px\)", query)
        if not bounds:
            raise AssertionError(f"The stylesheet asks a viewport query the sweep cannot read the edge of: {query}")
        edges |= {int(width) + (bound == "max") for bound, width in bounds}
    return sorted(edge for edge in edges if NARROWEST < edge <= LARGEST)


def region_steps(css):
    """Each width of a table's region the stylesheet names, in pixels."""

    region = " ".join(re.findall(r"@container table-region([^{]*)\{", css))
    return {int(rem) * 16 for rem in re.findall(r"\bwidth [<>]=? (\d+)rem", region)}


def steps_crossed(steps, low, high):
    """The windows either side of where a region crosses each of ``steps``,
    were it to widen evenly from ``low`` to ``high``, each a window's width
    and its regions'."""

    (start, narrow), (end, wide) = low, high
    first = {
        end - (after - step) * (end - start) // (after - before)
        for before, after in zip(narrow, wide, strict=True)
        for step in steps
        if before < step <= after
    }
    return sorted(first | {width - 1 for width in first})


# The stylesheet's phone breakpoint: `@media (max-width: 640px)`.
PHONE = 640


def viewport(width):
    return {"width": width, "height": PHONE_SCREEN[1] if width <= PHONE else 900}
