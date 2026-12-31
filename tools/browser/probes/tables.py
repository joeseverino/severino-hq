"""Probes of tables: their cells, rows and columns."""

from hq.platform.core.tests.browser.selectors import SELECTORS
from tools.browser.probes import Check, Plant
from tools.browser.probes.describe import DESCRIBE

CELLS = (
    "() => {"
    + DESCRIBE
    + """
  // A cell's content stays in the cell. Inside a table that scrolls, running
  // past the edge is not caught by anything else: it lands under the next
  // column, readable in neither. What a box cuts (a line cut with an
  // ellipsis, the cell itself cut by its kind) shows only as far as that box,
  // which is held on its own. A popover or a modal dialog shown is drawn in
  // the top layer, over the page, so the cell it sits in does not hold it.
  // What reads across the cells after its own (a month's bar, `data-reach`
  // of them) stays in those.
  const found = [];
  const cut = (el, cell) => {
    for (let b = el.parentElement; b && b !== cell.parentElement; b = b.parentElement) {
      if (getComputedStyle(b).overflowX !== 'visible') return true;
    }
    return false;
  };
  for (const cell of document.querySelectorAll('main td, main th')) {
    const row = [...cell.parentElement.children];
    for (const el of cell.querySelectorAll('*')) {
      const r = box(el);
      if (r.width < 2 || r.height < 2 || !el.checkVisibility() || el.closest(':popover-open, :modal')) continue;
      const across = el.closest('[data-reach]');
      const reach = across && cell.contains(across) ? Number(across.dataset.reach) : 1;
      const edge = box(row[Math.min(row.indexOf(cell) + reach, row.length) - 1]).right;
      if (r.right > edge + 1 && !cut(el, cell)) {
        found.push(`${describe(el)} runs ${Math.round(r.right - edge)}px past its cell: ${el.textContent.trim().slice(0, 40)}`);
      }
    }
  }
  return [...new Set(found)];
}"""
)


TABLES = (
    "() => {"
    + DESCRIBE
    + """
  // Every cell a row shows stands under its column's heading (its span
  // covers the heading's), and the headings are drawn.
  const width = document.documentElement.clientWidth;
  const said = (el) => el.textContent.replace(/\\s+/g, ' ').trim();
  const columns = (row) => {
    const placed = [];
    let at = 0;
    for (const cell of row.cells) {
      placed.push([at, cell]);
      at += cell.colSpan;
    }
    return placed;
  };
  const unplaced = (table, headings) => {
    const over = new Map(columns(headings).filter(([, th]) => th.checkVisibility()).map(([at, th]) => [at, th]));
    const wrong = [];
    for (const row of table.querySelectorAll(':scope > tbody > tr:not(.row-detail, .row-group)')) {
      if (!row.checkVisibility()) continue;
      for (const [at, cell] of columns(row)) {
        if (!cell.checkVisibility()) continue;
        const heading = cell.colSpan === 1 && over.get(at);
        if (!heading) continue;
        const c = cell.getBoundingClientRect();
        const h = heading.getBoundingClientRect();
        if (c.left > h.left + 1 || c.right < h.right - 1) wrong.push(`${said(cell).slice(0, 16) || 'a cell'} stands outside its heading ${said(heading).slice(0, 16)}`);
      }
    }
    return wrong;
  };
  const found = [];
  for (const table of document.querySelectorAll('main table.data-table')) {
    const r = box(table);
    // A table in a closed disclosure is not drawn, so it has no box to fit
    // until it opens; the rules read with every disclosure open read it then.
    if (!r.width || !table.checkVisibility()) continue;
    const name = describe(table);
    const head = table.querySelector(':scope > thead > tr:last-child');
    const headings = head ? [...head.cells] : [];
    if (headings.length && !headings.some((heading) => heading.checkVisibility())) {
      found.push(`${name} hides its column headings`);
    }
    if (head) for (const wrong of new Set(unplaced(table, head))) found.push(`${name}: ${wrong}`);
    let scroller = table.parentElement;
    while (scroller && scroller !== document.body && !scrolls(scroller)) scroller = scroller.parentElement;
    if (!scroller || scroller === document.body) {
      const room = box(table.parentElement);
      if (r.right > room.right + 1) found.push(`${name} overflows with no scroll container of its own`);
      continue;
    }
    const s = box(scroller);
    if (s.right > width + 1 || s.left < -1) found.push(`${name} scrolls in a box wider than the page`);
  }
  return found;
}"""
)


# Every table that is wider than the box it scrolls in, named by its region,
# which only one that scrolls names, else by its first heading with words (a
# tick-box's says none).
TABLES_THAT_DO_NOT_FIT = """(scroll) => {
  const tableName = (region, table) => (region.getAttribute('aria-label')
    || [...table.querySelectorAll('th')].map((th) => th.textContent.replace(/\\s+/g, ' ').trim()).find(Boolean)
    || 'a table with no headings').slice(0, 24);
  const read = [...document.querySelectorAll('main ' + scroll)]
    .filter((box) => box.checkVisibility() && !box.closest('details:not([open])'))
    .map((box) => [box, box.querySelector(':scope > table')])
    .filter(([, table]) => table && table.querySelector('tbody td'));
  const found = read
    .filter(([box, table]) => table.getBoundingClientRect().width > box.clientWidth + 1)
    .map(([box, table]) => `${tableName(box, table)} +${Math.round(table.getBoundingClientRect().width - box.clientWidth)}`);
  return {read: read.length, found};
}"""


# A table region's layout at this width, as a value that changes only where the
# layout around it changes shape as the window grows: which viewport queries
# hold, whether the page scrolls, around each region how many tracks each grid
# has and how many lines each wrapping flex box makes, and how far each
# region's table has given way (tables.css: which of its columns show, and
# whether it stands in its narrow box). Each of those moves one way as the
# window grows, so a sweep that finds it changed between two widths knows a
# change of shape lies between them. It is read, with each region's width, a
# frame after the resize (two, so WebKit has laid the page out again). Opening
# a row changes no table's shape, since a region is read by its width alone.
TABLE_LAYOUT = """async ([scroll, queries]) => {
  await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
  const lines = (el) => {
    const shown = [...el.children].filter((child) => child.getClientRects().length);
    return 1 + shown.filter((child, at) => at && child.offsetLeft <= shown[at - 1].offsetLeft).length;
  };
  const shape = (el) => {
    const style = getComputedStyle(el);
    if (style.display.endsWith('grid')) return `g${style.gridTemplateColumns.split(' ').length}`;
    if (style.display.endsWith('flex') && style.flexWrap !== 'nowrap') return `f${lines(el)}`;
    return '';
  };
  // Which of its headings show, and whether its narrow-box marks have left.
  const gave = (table) => {
    if (!table) return '';
    const showing = [...table.querySelectorAll(':scope > thead > tr:last-child > th')]
      .map((heading) => getComputedStyle(heading).display === 'none' ? 0 : 1).join('');
    return showing + (table.querySelector('[data-narrow]:not(.row-detail *)')?.checkVisibility() === false ? 'n' : '');
  };
  const regions = [...document.querySelectorAll('main ' + scroll)];
  const around = regions.map((region) => {
    let said = gave(region.querySelector(':scope > table')) + ':';
    for (let el = region.parentElement; el && el !== document.body; el = el.parentElement) said += shape(el);
    return said;
  });
  const layout = [
    queries.map((query) => matchMedia(query).matches ? 1 : 0).join(''),
    window.innerWidth - document.documentElement.clientWidth,
    ...around,
  ].join(' ');
  return [layout, regions.map((region) => region.clientWidth).join(' ')];
}"""


# Every toggle ``selector`` finds showing and closed, pressed, as a list of
# those it pressed, so `UNPRESS` can close them again in reverse.
PRESS = """(selector) => [...document.querySelectorAll(selector)]
  .filter((toggle) => toggle.checkVisibility({visibilityProperty: true}) && toggle.getAttribute('aria-expanded') !== 'true')
  .map((toggle) => { toggle.click(); return toggle; })"""


UNPRESS = "(pressed) => [...pressed].reverse().forEach((toggle) => toggle.click())"


def tables_read(trip):
    """One width's read of the tables in one trip: ``trip`` run on the page
    as it stands (said to be in the state ``state`` names) and, if ``rows``,
    again with every row a reader can open opened, the rows closed again
    last, so the next width is the page as a reader resized it. A page with
    no row to open has no second state to read."""

    return f"""async ([state, rows, args]) => {{
  const frame = () => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
  await frame();
  const states = [[state, await ({trip})(args)]];
  if (!rows) return states;
  const opened = ({PRESS})(rows);
  if (!opened.length) return states;
  await frame();
  states.push(['its rows open', await ({trip})(args)]);
  ({UNPRESS})(opened);
  await frame();
  return states;
}}"""


UNSEEN_COLUMNS = (
    "(scroll) => {"
    + DESCRIBE
    + """
  // A table's width belongs to the columns that are showing. A cell left
  // spanning columns that were dropped keeps them in the table, and a table
  // held to its box then shares its width with columns nobody sees. A
  // stacked table has no columns to share it.
  const found = [];
  for (const table of document.querySelectorAll('main ' + scroll + ' > table')) {
    if (!table.checkVisibility()) continue;
    if (getComputedStyle(table).display !== 'table') continue;
    const shown = [...table.querySelectorAll(':scope > thead > tr:last-child > th')]
      .filter((heading) => getComputedStyle(heading).display !== 'none');
    if (!shown.length) continue;
    const used = shown.reduce((sum, heading) => sum + box(heading).width, 0);
    const width = box(table).width;
    if (used < width - 2) {
      found.push(`${describe(table)} shows ${shown.length} columns in ${Math.round(used)}px of ${Math.round(width)}px`);
    }
  }
  return found;
}"""
)


# The survey checks these probes answer (`probes/__init__.py`); the table
# checks (`table=True`) are read again by the sweep of every width
# (`BrowserGate.table_defects_at_every_width`) at the first width of each shape
# of the layout and of its tables (`TABLE_LAYOUT`), in each state a reader can
# draw the rows in: as drawn, with their folds open, and opened.
CHECKS = {
    "cells": Check(
        CELLS,
        table=True,
        reader_sees="a cell's content running out of its cell",
        # A shown popover is drawn in the top layer, over the page, wherever
        # its markup sits; a box drawn in the cell still runs past it.
        plants=(
            Plant(
                '<table style="width: 200px; table-layout: fixed"><tr><td>'
                '<div class="example-popover" popover="manual" style="inline-size: 600px">example-popover</div>'
                '<div class="example-box" style="inline-size: 600px">example-box</div></td></tr></table>',
                setup="() => document.querySelector('main [popover]').showPopover()",
                finds=("div.example-box",),
            ),
        ),
    ),
    "tables": Check(
        TABLES,
        table=True,
        reader_sees="a table running out of a box that cannot scroll it, a cell away from its heading or columns with none",
        plants=(
            Plant(
                '<table class="data-table example-over" style="inline-size: 3000px"><thead><tr><th>Name</th></tr></thead>'
                "<tbody><tr><td>Example</td></tr></tbody></table>"
                '<table class="data-table example-apart"><thead><tr><th>Name</th></tr></thead>'
                '<tbody><tr><td style="position: relative; inset-inline-start: 5rem">Example</td></tr></tbody></table>'
                '<table class="data-table example-headless"><thead style="display: none"><tr><th>Name</th></tr></thead>'
                "<tbody><tr><td>Example</td></tr></tbody></table>"
                '<div style="overflow-x: auto; inline-size: 3000px"><table class="data-table example-region">'
                "<tbody><tr><td>Example</td></tr></tbody></table></div>",
                finds=(
                    "example-over overflows",
                    "example-apart: Example stands outside its heading Name",
                    "example-headless hides its column headings",
                    "example-region scrolls in a box wider than the page",
                ),
            ),
        ),
    ),
    "unseen columns": Check(
        (UNSEEN_COLUMNS, SELECTORS["table_scroll"]),
        table=True,
        reader_sees="a blank band in a table where columns were dropped",
        plants=(
            Plant(
                '<div class="table-scroll"><table class="example-banded" style="inline-size: 40rem">'
                '<thead><tr><th>Name</th><th style="display: none">Dropped</th></tr></thead>'
                '<tbody><tr><td>Example</td></tr><tr><td colspan="3">Every column</td></tr></tbody></table></div>',
                finds=("table.example-banded shows 1 columns",),
            ),
        ),
    ),
}
