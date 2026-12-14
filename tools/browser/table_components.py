"""Rules a table holds with a setup of their own: its rows opened, fitted and
sorted, a heading that sticks, a cut name drawn whole, and a toggle owed only
to what a reader cannot see."""

from hq.platform.application.tables import Cell, DataTable, Row, TableColumn
from hq.platform.core.tests.browser.selectors import SELECTORS
from hq.platform.core.tests.browser.serving import ORIGIN
from tools.browser.gate import with_script
from tools.browser.layout import LayoutBrowserTests
from tools.browser.probes.describe import DESCRIBE
from tools.browser.probes.settle import (
    PRESS_EVERY_SHOWN,
    SETTLE,
)
from tools.browser.probes.table_presses import (
    COLUMNS_SHOWN,
    ROW_TOGGLE_TABLES,
    ROW_TOGGLES,
    SORT_BY,
    row_toggle_values,
)
from tools.browser.probes.tables import TABLES_THAT_DO_NOT_FIT
from tools.browser.reading import probe
from tools.browser.widths import PHONE_SCREEN, WIDE

# How the queue's table stands: whether it is in its narrow box, and the
# width of every action cell shown as a column. A narrow box stacks the table,
# so it has no column to keep; there an open row shows its controls in place.
_QUEUE_COLUMNS = (
    "([queue, act]) => {"
    + DESCRIBE
    + """
  const table = document.querySelector(queue);
  const narrow = narrowBox(table);
  return {
    narrow,
    acts: narrow ? [] : [...table.querySelectorAll(act)].filter((cell) => cell.checkVisibility())
      .map((cell) => Math.round(cell.getBoundingClientRect().width)),
  };
}"""
)


# A change of content inside the queue's region, as a fragment or a probe
# makes: a part put in a row's cell and taken away.
_CHANGE_IN_THE_QUEUE = """(cell) => {
  const into = document.querySelector(cell);
  into.append(document.createElement('span'));
  into.lastChild.remove();
}"""


# Every row that offers to open, opened by a way other than its toggle: the
# classes one row gains when its toggle opens it (and loses as it closes)
# set on every such row directly. How many rows it opened.
_OPEN_BY_CLASS = """(toggles) => {
  const shown = [...document.querySelectorAll(toggles)].filter((toggle) => toggle.checkVisibility());
  const row = shown[0].closest('tr');
  const had = new Set(row.classList);
  shown[0].click();
  const gained = [...row.classList].filter((name) => !had.has(name));
  shown[0].click();
  shown.forEach((toggle) => toggle.closest('tr').classList.add(...gained));
  return gained.length ? shown.length : 0;
}"""


# The table a reader scrolls through: the first in a region whose heading
# sticks, with rows enough to scroll past.
_SCROLLED_TABLE = """const table = [...document.querySelectorAll(region)]
    .map((each) => [...each.children].find((child) => child instanceof HTMLTableElement))
    .find((each) => each?.tHead && each.tBodies[0]?.rows.length > 12);
  const rows = [...table.tBodies[0].rows].filter((row) => row.checkVisibility() && !row.hasAttribute('data-row-detail'));
  const heading = table.tHead.rows[0].cells[0];
  const clear = (box) => Math.round(box.getBoundingClientRect().top - heading.getBoundingClientRect().bottom);"""


# A row deep in the table landed on by a link to it, as the browser lands one:
# how far below the heading the row's top is.
_LAND_ON_A_ROW = (
    """async (region) => {
  """
    + _SCROLLED_TABLE
    + """
  const row = rows[12];
  row.id ||= 'example-landed-row';
  window.location.hash = row.id;
  await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
  return clear(row);
}"""
)


# The first control of the row above, which the window has scrolled past,
# given the focus as the keyboard gives it: how far below the heading it is.
_FOCUS_THE_ROW_ABOVE = (
    """async ([region, target]) => {
  """
    + _SCROLLED_TABLE
    + """
  const control = [...rows[11].querySelectorAll(target)].find((each) => each.checkVisibility());
  control.focus({ focusVisible: true });
  await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
  return clear(control);
}"""
)


# Where a heading that sticks stands in the window, once its table's
# twentieth row is scrolled to the top.
_STUCK_HEADING_TOP = """(region) => {
  const table = [...document.querySelector(region).children].find((child) => child instanceof HTMLTableElement);
  const heading = table.tHead.rows[0].cells[0];
  table.tBodies[0].rows[20].scrollIntoView({ block: 'start' });
  return Math.round(heading.getBoundingClientRect().top);
}"""


class TableComponentTests(LayoutBrowserTests):
    """Rules a table holds with a setup of their own: one table or row each."""

    @with_script
    def test_a_row_toggle_is_owed_only_to_what_a_reader_cannot_see(self):
        """Every row the server made openable has its toggle in the HTML, in
        the cell that names it, and shows it only while the row holds
        something back: a column that left a table wider than its box, with
        something in it, a part of a list it folds, a run of parts with a rest
        past the ones that size its column, or in a narrow box a value longer
        than a line of its column, as the server marks it, which a wide box
        holds whole, unclamped (cuts.css). A dash in a dropped column says
        nothing, screen-reader text is clipped to a pixel by design and a
        decoration is hidden from assistive technology: none is content a row
        withholds. Nothing is measured: the server and the region decide.
        """

        self.pages = {**self.pages, "row-toggle-probe": probe(ROW_TOGGLE_TABLES, **row_toggle_values())}
        shown_at = {
            PHONE_SCREEN[0]: {"dropped", "cut", "folded", "cut-in-a-kept-gutter", "line-cut"},
            1280: {"folded", "line-cut"},
        }
        for width, expected in shown_at.items():
            with self.subTest(width=width):
                self.open("row-toggle-probe", width)
                self.page.evaluate(SETTLE)
                rows = self.page.evaluate(ROW_TOGGLES)
                self.assertEqual({(row["toggles"], row["beside_name"]) for row in rows}, {(1, True)})
                self.assertEqual({row["probe"] for row in rows if row["shown"]}, expected)

    @with_script
    def test_a_fragment_that_is_not_percent_encoding_breaks_no_table(self):
        """`#%` is a legal fragment and no encoding of a row's id: it names no
        row, and everything the table script sets up after landing still runs."""

        self.page.goto(f"{ORIGIN}/projects/#%", wait_until="load")
        table = self.css(SELECTORS["selectable_table"])
        rows = self.page.locator(table).get_by_role("checkbox", name="Select row")
        row = rows.first
        row.check()
        clear = self.page.get_by_role("button", name="Clear selection")
        self.assertTrue(clear.is_visible())
        # A live read replaces only the table, leaving the toolbar in place.
        self.page.evaluate("selector => hqFragment.swap(selector, {url: location.pathname})", table)
        self.assertTrue(row.is_checked())
        clear.click()
        self.assertFalse(row.is_checked())
        self.assertFalse(clear.is_visible())
        self.page.get_by_role("checkbox", name="Select all rows").check()
        self.assertTrue(clear.is_visible())
        self.assertTrue(rows.evaluate_all("rows => rows.every(row => row.checked)"))
        row.uncheck()
        self.assertFalse(self.page.get_by_role("checkbox", name="Select all rows").is_checked())
        self.kept_the_policy()

    @with_script
    def test_a_table_with_rows_open_is_fitted_as_it_stands_with_them_closed(self):
        """A table without headings, its rows opened by their toggles or by
        any other way, keeps the columns it had closed when content inside
        its region changes: it stays in its narrow box, and no action cell
        widens around what an open row shows whole."""

        toggles = SELECTORS["row_toggle"] + ":not([data-fold-toggle])"
        for width in (PHONE_SCREEN[0], 820):
            for how in ("toggle", "class"):
                with self.subTest(width=width, opened_by=how):
                    self.open("action-items", width)
                    self.page.locator(self.css(SELECTORS["decision_family"])).evaluate_all(PRESS_EVERY_SHOWN)
                    self.page.evaluate(SETTLE)
                    columns = self.css([SELECTORS["queue_table"], SELECTORS["queue_act"]])
                    closed = self.page.evaluate(_QUEUE_COLUMNS, columns)
                    # In a narrow box the buttons stand beneath the words and their column leaves.
                    self.assertTrue(closed["acts"] or closed["narrow"])
                    if how == "toggle":
                        self.page.locator(self.css(toggles)).evaluate_all(PRESS_EVERY_SHOWN)
                        self.assertTrue(self.page.locator(self.css(toggles + '[aria-expanded="true"]')).count())
                    else:
                        self.assertTrue(self.page.evaluate(_OPEN_BY_CLASS, self.css(toggles)))
                    self.page.evaluate(_CHANGE_IN_THE_QUEUE, self.css(SELECTORS["queue_what"]))
                    self.page.evaluate(SETTLE)
                    self.assertEqual(self.page.evaluate(_QUEUE_COLUMNS, columns), closed)

    @with_script
    def test_a_row_scrolled_to_the_top_stands_below_the_heading_that_sticks(self):
        """A row a link lands on, and a control in the row above it given the
        focus, are scrolled to below the table's heading, which sticks under
        the header: neither is drawn beneath it."""

        for width in (PHONE_SCREEN[0], WIDE):
            with self.subTest(width=width):
                self.open("containers", width)
                self.assertGreaterEqual(self.page.evaluate(_LAND_ON_A_ROW, self.css(SELECTORS["table_scroll"])), 0)
                above = self.page.evaluate(
                    _FOCUS_THE_ROW_ABOVE, self.css([SELECTORS["table_scroll"], SELECTORS["target"]])
                )
                self.assertGreaterEqual(above, 0)

    @with_script
    def test_a_heading_sticks_at_the_top_of_a_page_with_no_header(self):
        """The inset a heading sticks under is the chrome the page draws, so
        on a page without the header a stuck heading is at the window's top,
        over no row that a header would have hidden."""

        rows = tuple(Row((Cell(f"Example {index}"),)) for index in range(60))
        self.pages = {
            **self.pages,
            "headerless-probe": probe(
                "{% data_table table %}", table=DataTable("Things", (TableColumn("Name"),), rows)
            ),
        }
        self.open("headerless-probe", WIDE)
        self.assertEqual(self.page.evaluate(_STUCK_HEADING_TOP, self.css(SELECTORS["table_scroll"])), 0)

    @with_script
    def test_any_table_sorts_by_a_heading(self):
        """A table whose server does not sort it sorts on the page: ascending,
        then descending, then as it came, each section keeping its own rows.
        """

        self.open("services", 1440)
        came = self.page.evaluate(
            "(scroll) => [...document.querySelector('main ' + scroll + ' > table').tBodies]"
            ".map((body) => [...body.querySelectorAll(':scope > tr')]"
            ".filter((row) => !row.querySelector('[colspan]'))"
            ".map((row) => row.children[0].textContent.trim().replace(/\\s+/g, ' ')))",
            self.css(SELECTORS["table_scroll"]),
        )
        up = self.page.evaluate(SORT_BY, self.css([SELECTORS["table_scroll"], 0]))
        self.assertEqual(up["sort"], "ascending")
        self.assertEqual(up["values"], [sorted(group, key=str.lower) for group in came])
        down = self.page.evaluate(SORT_BY, self.css([SELECTORS["table_scroll"], 0]))
        self.assertEqual(down["sort"], "descending")
        self.assertEqual(down["values"], [sorted(group, key=str.lower, reverse=True) for group in came])
        back = self.page.evaluate(SORT_BY, self.css([SELECTORS["table_scroll"], 0]))
        self.assertEqual(back["sort"], "none")
        self.assertEqual(back["values"], came)

    @with_script
    def test_a_name_a_cell_cuts_is_drawn_whole_on_its_line_where_its_cell_has_room(self):
        """A one-token name in a box of its own (a bare name, a cell's line,
        a link), in a cell with room to spare, draws
        every part on its one line uncut, in a box at least as wide as what it
        draws, read in every engine at each density a screen has."""

        shapes = ("example-connect", "example2-proxy", "example2-proxy-web", "example-id", "example-hq", "example-a1")
        names = [f"/opt/apps/{name}" for name in shapes]
        cells = [
            *(Cell(name) for name in [*names, "2024.12.1-ubu2404-ls48"]),
            *(Cell(name, cut=True) for name in names),
            *(Cell(name, url="/example/") for name in names),
        ]
        columns = (TableColumn("Directory", kind="identifier"), TableColumn("State", kind="status"))
        rows = tuple(Row((cell, Cell("Example"))) for cell in cells)
        self.pages = {
            **self.pages,
            "name-room-probe": probe("{% data_table table %}", table=DataTable("Directories", columns, rows)),
        }
        short = """([boxes, whole]) => {
          const found = [];
          const range = document.createRange();
          let read = 0;
          for (const box of document.querySelectorAll(boxes)) {
            if (!box.checkVisibility()) continue;
            read += 1;
            const top = box.getClientRects()[0].top;
            const parts = [...box.querySelectorAll(whole)];
            const pad = getComputedStyle(box);
            range.selectNodeContents(box);
            const inside = box.getBoundingClientRect().width - parseFloat(pad.paddingLeft) - parseFloat(pad.paddingRight);
            const spare = inside - range.getBoundingClientRect().width;
            // A part is text of its box, set within the box's line: on the
            // next line it stands a line lower, never a fraction of one.
            const off = parts.filter((part) => {
              const drawn = part.getBoundingClientRect();
              return drawn.top > top + drawn.height / 2 || part.scrollWidth > part.clientWidth;
            });
            if (off.length || spare < 0)
              found.push(`${box.textContent} spares ${spare.toFixed(2)}px, ${off.length} of its parts off its line or cut`);
          }
          return {read, found};
        }"""
        for scale in (1, 1.5, 2):
            with self.subTest(scale=scale):
                self.start(java_script_enabled=True, device_scale_factor=scale)
                self.open("name-room-probe", WIDE)
                self.page.evaluate(SETTLE)
                drawn = self.page.evaluate(short, self.css([SELECTORS["name_box"], SELECTORS["part"]]))
                self.assertGreater(drawn["read"], 0)
                self.assertEqual(drawn["found"], [])

    @with_script
    def test_a_table_whose_content_widens_after_it_is_drawn_still_fits_and_moves_no_column(self):
        """A table whose own content grows once it is drawn (a face settling,
        a style arriving) with its region unchanged keeps the columns it drew
        and still fits its box: a column leaves by the region's width alone,
        and what grows is cut in its cell."""

        from hq.platform.core.tests.browser.catalog import page

        name = "table/identifiers"
        self.pages = {**self.pages, name: page(name)}
        self.open(name, 820)
        self.page.evaluate(SETTLE)
        shown = self.page.evaluate(COLUMNS_SHOWN)
        # A style's change, which no script hears as a change to the tree:
        # every sentence now asks for its whole line.
        self.page.evaluate("() => { document.querySelector('main table').style.whiteSpace = 'nowrap'; }")
        self.page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
        self.assertEqual(self.page.evaluate(TABLES_THAT_DO_NOT_FIT, self.css(SELECTORS["table_scroll"]))["found"], [])
        self.assertEqual(self.page.evaluate(COLUMNS_SHOWN), shown)
