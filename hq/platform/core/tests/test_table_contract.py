"""A data table is declared (``tables.DataTable``), so its shape is in the HTML on first paint."""

import re
from datetime import timedelta
from pathlib import Path

from django.template import Context, Template
from django.test import SimpleTestCase, tag
from django.utils import timezone

from hq.platform.application.entity_links import EntityLink
from hq.platform.application.labels import Listed
from hq.platform.application.markup_testing import texts
from hq.platform.application.moments import when
from hq.platform.application.tables import Cell, DataTable, Fact, Field, Row
from hq.platform.core.part_examples import table
from hq.platform.core.stylesheets import stylesheet as whole_stylesheet
from hq.platform.core.testing import render

TEMPLATES = Path(__file__).resolve().parents[4] / "templates"


@tag("source")
class TableContractTests(SimpleTestCase):
    def test_the_gutter_reads_nothing_a_script_marks(self):
        """The gutter moves every name in its column, so whether it is kept
        follows from the server's markup and the box's width, never from what
        tables.js marks after paint."""

        root = TEMPLATES.parent
        script = (root / "static" / "js" / "tables.js").read_text(encoding="utf-8")
        marked = {
            re.sub(r"[A-Z]", lambda upper: "-" + upper.group().lower(), key)
            for key in re.findall(r"dataset\.(\w+)\s*=", script)
        }
        marked |= set(re.findall(r'toggleAttribute\("data-([\w-]+)"', script))
        self.assertIn("row-opened", marked)
        stylesheet = re.sub(r"/\*.*?\*/", " ", whole_stylesheet(), flags=re.DOTALL)
        gutters = [
            selector
            for selector, block in re.findall(r"([^{}]+)\{([^{}]*)\}", stylesheet)
            if "var(--row-gutter)" in block
        ]
        self.assertTrue(gutters)
        read = {(name, selector.strip()) for selector in gutters for name in marked if f"data-{name}" in selector}
        self.assertEqual(read, set())


class TableTagTests(SimpleTestCase):
    def test_what_would_fill_a_table_is_asked_only_when_it_is_empty(self):
        """A remedy may read the database (`page.remedy`), so a table with
        rows, which never shows one, never asks for it."""

        asked = []

        def remedy():
            asked.append(True)
            return {"label": "Add a run", "url": "/runs/new/"}

        for rows in (("a",), ()):
            runs = table("Runs", ("Name",), *rows, region={"remedy": remedy})
            Template("{% data_table runs %}").render(Context({"runs": runs}))
        self.assertEqual(asked, [True])


class ValueOnItsLineTests(SimpleTestCase):
    def test_a_moment_opens_its_line_with_a_capital_and_follows_words_without_one(self):
        due = timezone.now() + timedelta(hours=11, minutes=30)
        cells = Cell(moment=due), Cell(when(due)), Cell("Runs", parts=Listed(Cell(moment=due), join="spaced"))
        said = ["In 11 hours", "In 11 hours", "Runs in 11 hours"]
        shown = DataTable("Example runs", tuple(map(Field, "ABC")), (Row(cells),))
        self.assertEqual(texts(render("{% data_table shown %}", shown=shown), "td")[:3], said)
        facts = tuple(Fact("Due", cell) for cell in cells)
        self.assertEqual(texts(render("{% facts items=facts %}", facts=facts), "dd"), said)

    def test_a_dot_stands_between_the_things_a_cell_names(self):
        from hq.platform.application.tables import links

        things = links(EntityLink(name, f"/example/{name}/") for name in ("example-one", "example-two"))
        shown = DataTable("Examples", (Field("A"),), (Row((things,)),))
        drawn = " ".join(texts(render("{% data_table shown %}", shown=shown), "td")[0].split())
        self.assertEqual(drawn, "example-one · example-two")
