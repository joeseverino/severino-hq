"""Probes of a table's rows as a reader opens them: a cut value read whole, a
folded row kept closed, an opened line in its place and its toggle on it, and
the tables drawn to probe them."""

import json
from dataclasses import replace

from hq.platform.application.machines import MachineState
from hq.platform.application.pages import PageAction
from hq.platform.application.tables import Below, Cell, DataTable, Row, TableColumn
from hq.platform.application.tone import Urgency
from hq.platform.core.tests.browser.selectors import SELECTORS
from tools.browser.probes import Check, Example, Plant, Role
from tools.browser.probes.describe import CUTS, DESCRIBE
from tools.browser.probes.shifts import PROBE_MOVES
from tools.browser.widths import PHONE_SCREEN, WIDE

# A value cut short that nothing shows whole: its row does not open at this
# width, and either the cut draws no ellipsis, so nothing tells a reader there
# is more to see, or nothing around it carries its whole text as a title or a
# tip (`data-tip`, app.js), or its box is narrow (`--whole`: 0, tables.css),
# where no pointer hovers. A chip (`data-chip`, table_layout) is read whole
# on the record's page its row links, and so is a row of work's latest word
# (`data-phrase`, queue_table) on the work's page, only where the row's title
# is that link. Cut is read as `CUTS` reads it, up to
# the cell.
CUT_AND_CLOSED = (
    "(unseen) => {"
    + DESCRIBE
    + CUTS
    + """
  const found = [];
  const plain = (text) => (text || '').replace(/[\\s\\u00ad\\u200b\\u2060]+/g, '');
  // Hover text over the cut run that holds the whole of what its innermost
  // cutting box holds.
  const titled = (node, inner, cell) => {
    const whole = plain(inner.textContent);
    for (let up = node.parentElement; up && up !== cell.parentElement; up = up.parentElement) {
      const said = up.getAttribute('title') ?? up.dataset.tip;
      if (said && plain(said).includes(whole)) return true;
    }
    return false;
  };
  const rows = 'main table > tbody > tr:not([data-row-detail], .row-detail, .is-expanded)';
  for (const row of document.querySelectorAll(rows)) {
    if (!row.checkVisibility() || row.closest('details:not([open])')) continue;
    if ([...row.querySelectorAll('[aria-expanded]')].some((toggle) => toggle.checkVisibility())) continue;
    const narrow = narrowBox(row.closest('table'));
    for (const cell of row.querySelectorAll(':scope > :is(td, th)')) {
      for (const {node, boxes, marked} of cutsIn(cell, unseen)) {
        const by = boxes.at(-1);
        if (marked && cell.matches('[data-chip]') && node.parentElement.closest('code')) continue;
        if (marked && node.parentElement.closest('[data-phrase]') && cell.querySelector('.row-line > a[href][data-attention-title]')) continue;
        const why = !marked ? 'with no ellipsis' : narrow ? 'in a narrow box' : titled(node, boxes[0], cell) ? '' : 'with no title';
        if (why) found.push(`${describe(by)} "${by.textContent.trim().slice(0, 40)}" is cut ${why}, in a row that does not open`);
      }
    }
  }
  return [...new Set(found)];
}"""
)


# A value cut short in a row that is open: the row and the line beneath it,
# which is how a narrow box shows a value whole, so nothing there may cut one.
CUT_WHEN_OPEN = (
    "(unseen) => {"
    + DESCRIBE
    + CUTS
    + """
  const found = [];
  // An open row keeps its cells as they were, a clamp included; the line
  // beneath it is where its values stand whole.
  const rows = 'main table > tbody > tr.is-expanded + tr.row-detail';
  for (const row of document.querySelectorAll(rows)) {
    if (!row.checkVisibility() || row.closest('details:not([open])')) continue;
    for (const cell of row.querySelectorAll(':scope > :is(td, th)')) {
      for (const {boxes} of cutsIn(cell, unseen)) {
        found.push(`${describe(boxes.at(-1))} "${boxes.at(-1).textContent.trim().slice(0, 40)}" is cut in a row that is open`);
      }
    }
  }
  return [...new Set(found)];
}"""
)


# A row offers its toggle only where opening it shows something: an open row
# whose toggle stands over a line with nothing drawn is a chevron that does
# nothing, unless in a narrow box it holds a clamp, which opening releases in
# place (cuts.css), and whose toggle tables.css shows whether or not the
# value overran. A group's toggle opens
# the rows folded under it, so its line may hold nothing.
OPENS_NOTHING = (
    "() => {"
    + DESCRIBE
    + """
  const found = [];
  for (const row of document.querySelectorAll('main table > tbody > tr.is-expanded:not(:has([data-fold-toggle]))')) {
    const line = row.nextElementSibling;
    if (!row.querySelector('[data-row-toggle]')?.checkVisibility() || row.closest('details:not([open])') || !line?.matches('.row-detail')) continue;
    if (row.querySelector('.cell-clamp') && narrowBox(row.closest('table'))) continue;
    const drawn = [...line.querySelectorAll(':scope > td *')]
      .some((part) => part.checkVisibility() && part.getClientRects().length && box(part).height > 0);
    if (!drawn) found.push(`${describe(row)} opens a line with nothing drawn`);
  }
  return found;
}"""
)


# In every table on the page with a row toggle, opens its first row and reads
# each part of that row's cells that showed whole before it opened, a box
# holding text that neither it nor anything up to its cell cuts: each that
# moved or changed width once the row opened, as text. Opening a row only
# lifts cuts, so a part that was whole keeps its box. The row is closed again,
# and the time it stood open kept as the check's own move (`PROBE_MOVES`), on
# the document's timeline, the clock a layout shift's start is read on: the
# gates' fixed clock moves performance.now() off it.
WHOLE_PARTS_MOVED_BY_OPENING = (
    "async (scroll) => {"
    + f"const moves = {json.dumps(PROBE_MOVES)};"
    + """
  const frame = () => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
  const cuts = (el) => el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1;
  const whole = (part, cell) => {
    for (let el = part; el; el = el.parentElement) {
      if (getComputedStyle(el).overflow !== 'visible' && cuts(el)) return false;
      if (el === cell) return true;
    }
    return true;
  };
  // Where its words are drawn: a part with no box of its own (`display: contents`) still draws them.
  const words = document.createRange();
  const edges = (part) => {
    words.selectNodeContents(part);
    const drawn = words.getBoundingClientRect();
    return [drawn.left, drawn.width].map(Math.round).join(' ');
  };
  const moved = [];
  for (const table of document.querySelectorAll('main ' + scroll + ' > table')) {
    const toggle = [...table.querySelectorAll('tbody button[aria-expanded="false"]:not([data-fold-toggle])')].find((el) => el.checkVisibility());
    if (!toggle) continue;
    const row = toggle.closest('tr');
    const parts = [...row.children].filter((cell) => cell.checkVisibility()).flatMap((cell) =>
      [...cell.querySelectorAll('*')].filter((part) => part.checkVisibility()
        && [...part.childNodes].some((node) => node.nodeType === 3 && node.textContent.trim())
        && whole(part, cell)));
    const before = parts.map(edges);
    const began = document.timeline.currentTime;
    toggle.click();
    await frame();
    parts.forEach((part, at) => {
      const after = edges(part);
      if (after !== before[at]) moved.push(`${part.tagName.toLowerCase()} "${part.textContent.trim().slice(0, 24)}": ${before[at]} became ${after}`);
    });
    toggle.click();
    await frame();
    await frame();
    (window[moves] ??= []).push([began, document.timeline.currentTime]);
  }
  return moved;
}"""
)


# A row folded under its family (`data-folded`) is drawn only once its family
# is opened (`data-open`), at every width: a rule that sets a row's look (a row
# stacked in a narrow box) must leave a folded row hidden. With no script
# every row shows, so it holds once script runs.
FOLDED_ROWS_SHOWN = (
    "() => {"
    + DESCRIBE
    + """
  if (!matchMedia('(scripting: enabled)').matches) return [];
  return [...document.querySelectorAll('.data-table tr[data-folded]:not([data-open])')]
    .filter((row) => row.checkVisibility({visibilityProperty: true}))
    .map((row) => `${describe(row)} is drawn while its family is folded: ${row.textContent.trim().replace(/\\s+/g, ' ').slice(0, 40)}`);
}"""
)


# What a row's open line holds starts where the row's words do, never left of
# them under its toggle: a row set in (in a group, under its family) keeps its
# open line in its own column.
OPEN_LINES_OUTDENTED = (
    "() => {"
    + DESCRIBE
    + """
  const found = new Set();
  for (const line of document.querySelectorAll('main table.data-table > tbody > tr.row-detail')) {
    const row = line.previousElementSibling;
    const words = row?.querySelector(':scope > td:has(> [data-row-toggle])');
    if (!words || !line.checkVisibility()) continue;
    const column = words.getBoundingClientRect().left + parseFloat(getComputedStyle(words).paddingInlineStart);
    for (const part of line.querySelectorAll(':scope > td > *')) {
      const left = part.getBoundingClientRect().left;
      if (part.checkVisibility() && left < column - 1) {
        found.add(`${describe(part)} starts ${Math.round(column - left)}px left of its row's words: ${row.innerText.trim().replace(/\\s+/g, ' ').slice(0, 40)}`);
      }
    }
  }
  return [...found];
}"""
)


# A row's toggle stands centered on the first line of the words it heads: the
# first line of text its cell shows after it, however that line is set (a
# taller mark beside it, the cell's padding moved by a control's rise).
TOGGLES_OFF_THEIR_LINE = (
    "() => {"
    + DESCRIBE
    + """
  // The first line box is read from the box that sets the words (their
  // nearest block): it starts at that box's content edge and is one of its
  // lines tall. A glyph's own box is no measure of it, as a face's ascent
  // and descent differ.
  const found = new Set();
  const range = document.createRange();
  for (const toggle of document.querySelectorAll('main tr > :is(td, th) > [data-row-toggle]')) {
    const cell = toggle.parentElement;
    const at = toggle.getBoundingClientRect();
    if (!toggle.checkVisibility() || at.height < 2) continue;
    // Words are shown where the box that sets them is: a box of words kept
    // for a screen reader is a pixel, and an element drawn as its contents
    // has no box of its own to be visible by. A box that stands in a line as
    // one piece (an inline-flex, an inline-block), and what it holds, sit in
    // the line of the box around it, which is the line read.
    const flows = (el) => /^(inline|contents)$|^inline-/.test(getComputedStyle(el).display);
    const walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
    let block = null;
    for (let node = walker.nextNode(); node && !block; node = walker.nextNode()) {
      if (!node.data.trim() || toggle.contains(node)) continue;
      let up = node.parentElement;
      while (up !== cell && (flows(up) || /^inline-/.test(getComputedStyle(up.parentElement).display))) up = up.parentElement;
      const r = up.getBoundingClientRect();
      range.selectNodeContents(node);
      if (up.checkVisibility({visibilityProperty: true}) && r.width >= 2 && r.height >= 2 && [...range.getClientRects()].some((each) => each.width >= 2)) block = up;
    }
    if (!block) continue;
    const style = getComputedStyle(block);
    const top = block.getBoundingClientRect().top + parseFloat(style.borderTopWidth) + parseFloat(style.paddingTop);
    // A line `normal` tall is as tall as its face says, which the block's
    // own height is while it holds the one line.
    const line = parseFloat(style.lineHeight) || block.getBoundingClientRect().height - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
    const middle = top + line / 2;
    const off = (at.top + at.height / 2) - middle;
    if (Math.abs(off) > 1) {
      found.add(`${describe(toggle)} stands ${Math.abs(off).toFixed(1)}px ${off > 0 ? 'below' : 'above'} the middle of its row's first line: ${cell.innerText.trim().replace(/\\s+/g, ' ').slice(0, 40)}`);
    }
  }
  return [...found];
}"""
)


# A table with no headings whose rows open and hold controls, as the
# dashboard's queue draws them: its first row's words are moved down by the
# controls' rise, which the toggle follows.
def _toggles_beside_controls() -> DataTable:
    rows = tuple(
        Row(
            (Cell(f"Example finding {at}", below=(Below("", (Cell("Example note under the finding."),)),)),),
            actions=(PageAction("Open example", f"/example/{at}/"), PageAction("Restart", f"/example/{at}/restart/")),
        )
        for at in (1, 2)
    )
    return DataTable("Example findings", (TableColumn("Finding"),), rows, headed=False, controls_per_row=True)


_TOGGLES_BESIDE_CONTROLS = Example("{% data_table findings %}", values={"findings": _toggles_beside_controls()})


# Every toggle moved off its line.
_LIFT_THE_TOGGLES = "() => document.querySelectorAll('main [data-row-toggle]').forEach((toggle) => { toggle.style.translate = '0 -80%'; })"


# A row whose words hold a block for its open line.
def _open_lines() -> DataTable:
    item = Cell("Example item", below=(Below("", (Cell("Example note under the item."),)),))
    columns = (TableColumn("Item"), TableColumn("State", kind="status"))
    return DataTable("Open lines", columns, (Row((item, Cell.state(MachineState.ONLINE))),))


# The row's words set in further than its open line.
_INSET_THE_WORDS = "() => { document.querySelector('main tbody td.row-gutter').style.paddingInlineStart = '60px'; }"


# A table of cut values, their column kept on the row as a key, each the
# word its row is probed by then more: one with no title, one carrying its
# whole text as a title, two past the line a clamp ends with an ellipsis (a
# block and a link set in its line, as a cell's name is), one cut where no
# ellipsis can land, and a name's chip in the muted line under a row's name,
# as a unit's page drew one, which draws its own. The first table's columns
# all stay, so its rows hold nothing back and cannot open; the second's row
# opens for its long value, offering its toggle. A note wider than a phone
# puts each table in a narrow box there, where a row that cannot open breaks
# the chip whole; a wide box shows each titled value whole on hover, and a
# cut with no ellipsis tells no one to hover. Each cut is the style
# ``_CUT_THEM`` gives the value its name marks.
_CHIP = "chip-" + "-".join(["example-unit-name-long-enough-to-be-cut"] * 4) + ".timer"


_CUT_TABLE = "{% data_table cuts %}{% data_table opening %}"


def _cut_values() -> dict[str, DataTable]:
    def cut(name: str, **options) -> Cell:
        return Cell(f"{name} value far too long to fit", data={"cut": name}, **options)

    note = Cell("A note wider than a phone", data={"note": "wide"})
    columns = (TableColumn("Name"), TableColumn("Value", css="key-col"), TableColumn("Note", css="key-col"))
    rows = (
        ("Untitled", cut("untitled")),
        ("Titled", cut("titled", title="titled value far too long to fit")),
        ("Clamped", cut("clamped")),
        ("Inline", cut("inline", url="#")),
        ("Unmarked", cut("unmarked")),
        (Cell("Linked", url="#"), Cell(_CHIP, readout=True)),
        (Cell("Chip", lines=(Cell(_CHIP, readout=True, muted=True),)), Cell("Short")),
    )
    opening = (TableColumn("Name"), TableColumn("Value", css="key-col"), TableColumn("Note"))
    return {
        "cuts": DataTable(
            "Cuts",
            columns,
            tuple(Row((name if isinstance(name, Cell) else Cell(name), value, note)) for name, value in rows),
        ),
        "opening": DataTable(
            "Opening",
            opening,
            (Row((Cell("Opens"), Cell("opens value far too long to show whole on one line of its column"), note)),),
        ),
    }


_CUT_THEM = """() => {
  const ellipsis = 'max-width: 40px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap';
  const clamp = '-webkit-box-orient: vertical; -webkit-line-clamp: 1; overflow: hidden; max-width: 80px';
  const styles = {
    untitled: `display: block; ${ellipsis}`,
    titled: `display: block; ${ellipsis}`,
    clamped: `display: -webkit-box; ${clamp}`,
    inline: `display: -webkit-inline-box; ${clamp}`,
    unmarked: `display: block; ${ellipsis}`,
  };
  for (const value of document.querySelectorAll('main [data-cut]')) {
    value.style.cssText = styles[value.dataset.cut];
    if (value.dataset.cut !== 'unmarked') continue;
    const words = document.createElement('span');
    words.style.display = 'inline-block';
    words.append(...value.childNodes);
    value.append(words);
  }
  for (const note of document.querySelectorAll('main [data-note]')) note.style.cssText = 'display: inline-block; inline-size: 30rem';
}"""


# Two rows whose open line draws nothing (their state has not left): one the
# table clamps, which opening releases in place, and one with a short value.
# The ranked column is empty in both, so the state stays a state, which
# leaves only below every rank's width.
_CLAMP_TABLE = "{% data_table clamps %}"


def _clamp_values() -> dict[str, DataTable]:
    # The rows' states differ, so their column stays (a state every row
    # shares is said above the table) and holds a cell back for the line.
    up, away = Cell.state(MachineState.ONLINE), Cell.state(MachineState.AWAY)
    columns = (
        TableColumn("Name"),
        TableColumn("Value", css="key-col"),
        TableColumn("Note", drop=1),
        TableColumn("State", kind="status"),
    )
    clamped = " ".join(["a value that runs well past the three lines its clamp holds"] * 6)
    rows = (
        Row((Cell("Clamped"), Cell(clamped), Cell(""), up)),
        Row((Cell("Plain"), Cell("Short"), Cell(""), away), data={"probe": "plain"}),
    )
    return {"clamps": DataTable("Clamps", columns, rows)}


# A panel shown from a cell, as an item's origin is: a key and a source too
# long for the cell, which the panel has the room to show whole.
_POPOVER_IN_A_CELL = """{% load value_tags %}{% data_table origins %}
<div class="modal origin-panel" id="example-origin" popover><div class="modal-panel">{% facts %}
{% fact "From" value=source %}{% fact "Key" %}<code>{{ key|breakable }}</code>{% endfact %}{% endfacts %}</div></div>"""


def _popover_values() -> dict[str, object]:
    columns = (TableColumn("Item"), TableColumn("Urgency"))
    row = Row(
        (
            Cell("Example item"),
            replace(Cell.toned(Urgency.URGENT, "attention"), data={"origin": "example-origin"}),
        )
    )
    return {
        "origins": DataTable("Origins", columns, (row,)),
        "key": "example.approvals:approval:d7f2b3ed-186d-402a-9c5e-1f0b2a3c4d5e",
        "source": "an-example-source-with-a-deliberately-long-name",
    }


# The panel moved into the cell it is shown from, then shown, as a reader shows one.
_SHOW_POPOVER = """() => {
  const panel = document.getElementById('example-origin');
  document.querySelector('main [data-origin]').closest('td').append(panel);
  panel.showPopover();
}"""


# Every row's toggle pressed.
_OPEN_EVERY_ROW = "() => document.querySelectorAll('main [data-row-toggle]').forEach((toggle) => toggle.click())"


# Every row's toggle pressed, and then the plain row saying it holds a part below.
_OPEN_EVERY_ROW_AND_SAY_BELOW = """() => {
  document.querySelectorAll('main [data-row-toggle]').forEach((toggle) => toggle.click());
  document.querySelector('main tr[data-probe="plain"]').setAttribute('data-below', '');
}"""


# How many rows stand open, against how many should.
_EXPANDED = """(open) => {
  const opened = document.querySelectorAll('main tr.is-expanded').length;
  return opened === open ? [] : [`${opened} rows open, not ${open}`];
}"""


# The check of what opening a row moves, which the sweep of every width
# (`BrowserGate.table_defects_at_every_width`) finds as well, of every row.
MOVED_BY_OPENING = "whole parts moved by opening"

# The survey checks these probes answer (`probes/__init__.py`), each a table
# check (`table=True`) the sweep of every width reads again, as `tables` says.
CHECKS = {
    "cut and closed": Check(
        (CUT_AND_CLOSED, SELECTORS["unseen"]),
        table=True,
        role=Role.GATE,
        reader_sees="a cut value with no way to read it whole",
        # Touch has no hover, so in a narrow box only an opening row shows a
        # cut value whole, where a wide box also shows a titled one on hover;
        # a cut that draws no ellipsis is found at any width. A chip is read
        # whole on the record's page its row links, as a row of work's latest
        # word is on the work's page its title links.
        plants=(
            Plant(
                _CUT_TABLE,
                width=PHONE_SCREEN[0],
                scripted=True,
                values=_cut_values(),
                setup=_CUT_THEM,
                finds=('"untitled', '"titled', '"clamped', '"inline', '"unmarked'),
            ),
            Plant(
                _CUT_TABLE,
                width=1280,
                scripted=True,
                values=_cut_values(),
                setup=_CUT_THEM,
                finds=('"untitled', '"clamped', '"inline', '"unmarked'),
            ),
        ),
        # A panel shown from a cell is no part of the column, so what it
        # holds reads whole however narrow the cell.
        clear=tuple(
            Example(_POPOVER_IN_A_CELL, width=width, scripted=True, values=_popover_values(), setup=_SHOW_POPOVER)
            for width in (PHONE_SCREEN[0], WIDE)
        ),
    ),
    "cut when open": Check(
        (CUT_WHEN_OPEN, SELECTORS["unseen"]),
        table=True,
        role=Role.GATE,
        reader_sees="a value still cut in its opened row",
    ),
    "opens nothing": Check(
        OPENS_NOTHING,
        table=True,
        role=Role.GATE,
        reader_sees="a row's toggle that opens nothing",
        # In a narrow box an open row that holds a clamp shows its value whole
        # in place, so its toggle opens something though its line draws
        # nothing; a row that says it holds a part below shows its toggle at
        # any width, and over an empty line it opens nothing.
        plants=(
            Plant(
                _CLAMP_TABLE,
                width=PHONE_SCREEN[0],
                scripted=True,
                values=_clamp_values(),
                setup=_OPEN_EVERY_ROW_AND_SAY_BELOW,
                premise=(_EXPANDED, 2),
                finds=("opens a line with nothing drawn",),
            ),
        ),
        clear=(
            Example(
                _CLAMP_TABLE,
                width=PHONE_SCREEN[0],
                scripted=True,
                values=_clamp_values(),
                setup=_OPEN_EVERY_ROW,
                premise=(_EXPANDED, 2),
            ),
        ),
    ),
    MOVED_BY_OPENING: Check(
        (WHOLE_PARTS_MOVED_BY_OPENING, SELECTORS["table_scroll"]),
        scripted=True,
        role=Role.REPORT,
        reader_sees="a row's words, its table's columns or the rows left closed moving when a row is opened",
    ),
    "folded rows stay folded": Check(
        FOLDED_ROWS_SHOWN,
        table=True,
        scripted=True,
        role=Role.GATE,
        reader_sees="a folded row drawn while its group is closed",
    ),
    "open lines outdented": Check(
        OPEN_LINES_OUTDENTED,
        table=True,
        role=Role.REPORT,
        reader_sees="what an opened row holds starting left of the row's own words",
        plants=(
            Plant(
                "{% data_table lines %}",
                scripted=True,
                values={"lines": _open_lines()},
                setup=f"() => {{ ({_INSET_THE_WORDS})(); ({_OPEN_EVERY_ROW})(); }}",
                finds=("left of its row's words",),
            ),
        ),
        clear=(
            Example("{% data_table lines %}", scripted=True, values={"lines": _open_lines()}, setup=_OPEN_EVERY_ROW),
        ),
    ),
    "toggles off their line": Check(
        TOGGLES_OFF_THEIR_LINE,
        table=True,
        role=Role.REPORT,
        reader_sees="a row's toggle above or below the line it opens",
        plants=(
            Plant(
                _TOGGLES_BESIDE_CONTROLS.markup,
                values=_TOGGLES_BESIDE_CONTROLS.values,
                setup=_LIFT_THE_TOGGLES,
                finds=("Example finding 1", "Example finding 2"),
            ),
        ),
        clear=(_TOGGLES_BESIDE_CONTROLS,),
    ),
}
