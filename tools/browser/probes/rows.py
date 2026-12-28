"""Probes of a table's rows as a reader opens them: a cut value read whole, a
folded row kept closed and a toggle that opens something, and the tables drawn
to probe them."""

from dataclasses import replace

from hq.platform.application.display_words import Code
from hq.platform.application.machines import MachineState
from hq.platform.application.quoted import Quoted
from hq.platform.application.tables import Cell, DataTable, Fact, Field, Row
from hq.platform.application.tone import Urgency
from hq.platform.core.tests.browser.selectors import SELECTORS
from tools.browser.probes import Check, Example, Plant
from tools.browser.probes.describe import CUTS, DESCRIBE
from tools.browser.widths import PHONE_SCREEN, WIDE

# A value cut short that nothing shows whole: its row does not open at this
# width, and either the cut draws no ellipsis, so nothing tells a reader there
# is more to see, or nothing around it carries its whole text as a title or a
# tip (`data-tip`, app.js), or its box is narrow (`--whole`: 0, tables.css),
# where no pointer hovers. A chip (`data-chip`, table_layout) is read whole
# on the record's page its row links, and so is a row of work's latest word
# (`data-phrase`, notification_table) on the work's page, only where the row's title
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
        if (marked && node.parentElement.closest('[data-phrase]') && cell.querySelector('.row-line > a[href][data-notification-title]')) continue;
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
    columns = (Field("Name"), Field("Value", css="key-col"), Field("Note", css="key-col"))
    rows = (
        ("Untitled", cut("untitled")),
        ("Titled", cut("titled", title="titled value far too long to fit")),
        ("Clamped", cut("clamped")),
        ("Inline", cut("inline", url="#")),
        ("Unmarked", cut("unmarked")),
        (Cell("Linked", url="#"), Cell(_CHIP, readout=True)),
        (Cell("Chip", lines=(Cell(_CHIP, readout=True, muted=True),)), Cell("Short")),
    )
    opening = (Field("Name"), Field("Value", css="key-col"), Field("Note"))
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
        Field("Name"),
        Field("Value", css="key-col"),
        Field("Note", drop=1),
        Field("State", kind="status"),
    )
    clamped = " ".join(["a value that runs well past the three lines its clamp holds"] * 6)
    rows = (
        Row((Cell("Clamped"), Cell(clamped), Cell(""), up)),
        Row((Cell("Plain"), Cell("Short"), Cell(""), away), data={"probe": "plain"}),
    )
    return {"clamps": DataTable("Clamps", columns, rows)}


# A panel shown from a cell, as an item's origin is: a key and a source too
# long for the cell, which the panel has the room to show whole.
_POPOVER_IN_A_CELL = """{% data_table origins %}
<div class="modal origin-panel" id="example-origin" popover><div class="modal-panel">{% facts items=facts %}
</div></div>"""


def _popover_values() -> dict[str, object]:
    columns = (Field("Item"), Field("Urgency"))
    row = Row(
        (
            Cell("Example item"),
            replace(Cell.toned(Urgency.URGENT, "attention"), data={"origin": "example-origin"}),
        )
    )
    return {
        "origins": DataTable("Origins", columns, (row,)),
        "facts": (
            Fact("From", Quoted("an-example-source-with-a-deliberately-long-name")),
            Fact("Key", Code("example.approvals:approval:d7f2b3ed-186d-402a-9c5e-1f0b2a3c4d5e")),
        ),
    }


# The panel moved into the cell it is shown from, then shown, as a reader shows one.
_SHOW_POPOVER = """() => {
  const panel = document.getElementById('example-origin');
  document.querySelector('main [data-origin]').closest('td').append(panel);
  panel.showPopover();
}"""


# Every row's toggle pressed.
_OPEN_EVERY_ROW = "() => document.querySelectorAll('main [data-row-toggle]').forEach((toggle) => toggle.click())"


# Every row's toggle pressed, and each value in the lines beneath cut.
_CUT_WHAT_OPENS = """() => {
  document.querySelectorAll('main [data-row-toggle]').forEach((toggle) => toggle.click());
  for (const value of document.querySelectorAll('main .row-detail dd')) {
    value.style.cssText = 'inline-size: 3rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap';
  }
}"""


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


# The survey checks these probes answer (`probes/__init__.py`), each a table
# check (`table=True`) the sweep of every width reads again, as `tables` says.
CHECKS = {
    "cut and closed": Check(
        (CUT_AND_CLOSED, SELECTORS["unseen"]),
        table=True,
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
        reader_sees="a value still cut in its opened row",
        plants=(
            Plant(
                "{% data_table opening %}",
                width=PHONE_SCREEN[0],
                scripted=True,
                values=_cut_values(),
                setup=_CUT_WHAT_OPENS,
                finds=("is cut in a row that is open",),
            ),
        ),
    ),
    "opens nothing": Check(
        OPENS_NOTHING,
        table=True,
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
    "folded rows stay folded": Check(
        FOLDED_ROWS_SHOWN,
        table=True,
        scripted=True,
        reader_sees="a folded row drawn while its group is closed",
        plants=(
            Plant(
                '<table class="data-table"><tbody><tr data-folded style="visibility: visible"><td>Example</td></tr>'
                "</tbody></table>",
                scripted=True,
                finds=("is drawn while its family is folded: Example",),
            ),
        ),
    ),
}
