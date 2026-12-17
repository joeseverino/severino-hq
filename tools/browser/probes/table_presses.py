"""What the table components tests draw and press: tables whose rows open,
and probes of what a press on a row's toggle or a sorting heading leaves."""

from hq.platform.application.labels import Listed
from hq.platform.application.pieces import Partial
from hq.platform.application.tables import Cell, DataTable, Piece, Row, TableColumn

SORT_BY = """([scroll, column]) => {
  const table = document.querySelector('main ' + scroll + ' > table');
  const heading = table.querySelectorAll('thead th')[column];
  const control = heading.querySelector('button');
  if (!control) return null;
  control.click();
  return {
    sort: heading.getAttribute('aria-sort'),
    values: [...table.querySelectorAll('tbody')].map((body) =>
      [...body.querySelectorAll(':scope > tr')]
        .filter((row) => row.children.length > column && !row.querySelector('[colspan]'))
        .map((row) => row.children[column].textContent.trim().replace(/\\s+/g, ' '))),
  };
}"""


COLUMNS_SHOWN = """() => [...document.querySelectorAll('thead th')]
  .filter((th) => getComputedStyle(th).display !== 'none').map((th) => th.textContent.replace(/[^A-Za-z ]/g, '').trim())"""


# Three tables whose every row the server made openable, each keeping its
# value's column on the row as a key (a narrow box sends any other column to
# the open line), so a row holds back only what the probe plants. In the
# first a narrow box drops a column: one row has something in it, one has a
# dash there. One row's only clipped text is for screen readers, beside a
# decoration hidden from them, and one row's value is longer than a line of
# its column (`data-long`). In the second a row folds part of a list, and a
# row's value is that long too. In the third a run of parts (`Cell(fit=True)`)
# holds only the parts that size its column, and another holds a rest past
# them.
ROW_TOGGLE_TABLES = "{% data_table dropping %}{% data_table folding %}{% data_table lining %}"


_LONG = "a value far too long to show whole on one line of its column"


def _probed(probe: str, *cells: Cell | str) -> Row:
    return Row(tuple(each if isinstance(each, Cell) else Cell(each) for each in cells), data={"probe": probe})


def row_toggle_values() -> dict[str, DataTable]:
    """The three tables ``ROW_TOGGLE_TABLES`` draws."""

    said = {"hit": True, "count": 1, "said": "One session in the week of Aug 10, said in full"}
    mark = Cell(piece=Piece(Partial.CADENCE_MARK, {"week": said}, words=""))
    kept = TableColumn("Value", css="key-col")
    return {
        "dropping": DataTable(
            "Dropping",
            (TableColumn("Name"), kept, TableColumn("Note", drop=1)),
            (
                _probed("dropped", "Dropped", "Short", "Something too wide for a phone to keep"),
                _probed("dropped-blank", "Blank", "Short", "–"),
                _probed("screen-reader", "Chest", mark, "–"),
                _probed("cut", "Name", _LONG, "–"),
            ),
        ),
        "folding": DataTable(
            "Folding",
            (TableColumn("Name"), kept),
            (
                _probed("folded", "Folded", Cell("One", parts=Listed(Cell("Two", shows="more"), join="spaced"))),
                _probed("cut-in-a-kept-gutter", "Name", _LONG),
            ),
        ),
        "lining": DataTable(
            "Lining",
            (TableColumn("Name"), TableColumn("Parts", css="key-col")),
            (
                _probed(
                    "line-fits", "Fits", Cell(fit=True, parts=Listed(*(Cell(part) for part in ("One", "Two", "Three"))))
                ),
                _probed(
                    "line-cut",
                    "Cut",
                    Cell(
                        fit=True,
                        parts=Listed(
                            *(Cell(part) for part in ("One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight"))
                        ),
                    ),
                ),
            ),
        ),
    }


ROW_TOGGLES = """() => [...document.querySelectorAll('tbody tr:not([data-row-detail])')].map((row) => ({
  probe: row.dataset.probe,
  toggles: row.querySelectorAll('button[aria-expanded]').length,
  shown: [...row.querySelectorAll('button[aria-expanded]')].some((toggle) => toggle.checkVisibility()),
  beside_name: row.querySelector('button[aria-expanded]')?.parentElement === row.cells[0],
}))"""
