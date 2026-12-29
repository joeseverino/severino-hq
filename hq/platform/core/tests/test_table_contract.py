"""A data table is declared (``tables.DataTable``), so its shape is in the HTML on first paint,
each thing drawn once within its budget of bytes."""

import re
from dataclasses import replace
from datetime import timedelta
from unittest import mock

from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.platform.application.display_words import Code
from hq.platform.application.entity_links import EntityLink
from hq.platform.application.figured import Figure
from hq.platform.application.labels import Listed
from hq.platform.application.machines import MachineState
from hq.platform.application.markup_testing import texts, with_class
from hq.platform.application.moments import when
from hq.platform.application.page_body import Section
from hq.platform.application.pages import PageAction
from hq.platform.application.quoted import Quoted
from hq.platform.application.run_evidence import RunEvidence
from hq.platform.application.tables import Below, Cell, DataTable, Fact, Field, Group, Row, links
from hq.platform.core.part_examples import table
from hq.platform.core.testing import SignedInTestCase, render

# The bytes a row of `test_a_rows_bytes_hold_to_their_budget`'s table
# may draw, its cells and their marks written once.
ROW_BYTES = 1_700
# The bytes a signed-in page of a list with no rows may draw: the page's
# chrome, every frame it carries for its scripts, and the list's empty state.
CHROME_BYTES = 16_700
# Assets by their plain names: an image's collected copies are named by their
# content, which lengthens every reference by its hash wherever it is served
# from one, so the markup is weighed alike in a checkout and in an image.
_PLAIN_ASSETS = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


def drawn(table: DataTable) -> str:
    return render("{% data_table table %}", table=table)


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
            drawn(runs)
        self.assertEqual(asked, [True])

    def test_a_run_names_its_machine_on_each_line_only_when_it_spans_several(self):
        for hosts in (("example-01",), ("example-01", "example-02")):
            evidence = RunEvidence(
                hosts=hosts,
                events=tuple({"host": host, "task": "Example task", "outcome": "ok"} for host in hosts),
                stated=tuple({"host": host, "kind": "example.reading", "records": [{}]} for host in hosts),
            )
            page = drawn(DataTable("Example runs", (Field("Example"),), (Row((Cell("Run"),), evidence=evidence),)))
            said = {each.attrs.get("data-label"): each.words for each in with_class(page, "row-below")}
            with self.subTest(hosts=hosts):
                self.assertIn("example-01", said["Machines"])
                for label in ("Tasks", "Readings"):
                    self.assertEqual([host in said[label] for host in hosts], [len(hosts) > 1] * len(hosts))


class RowsAlikeTests(SimpleTestCase):
    def test_a_row_drawn_with_those_like_it_is_drawn_as_it_would_be_alone(self):
        """Plain rows of one shape share their layout and their line, so a
        shape that missed something either reads would give one row another's
        marks: a long value's clamp, a figure's sort, a blank's mark."""

        said = (
            "",
            "-",
            "Short",
            "db.example.com/a/long/path",
            "An example line of words longer than a line of a table's cell holds",
            "example-host-with-a-name-past-the-short-ones.example.com",
            "a < b & c",
            Figure("4 mi", 4),
            Figure("12 mi", 12),
            Code("0a1b2c3"),
            Quoted("Example `words`"),
        )
        columns = (Field("Name"), Field("Address", kind="identifier"), Field("Words", kind="prose"))
        ways = ({}, {"header": True}, {"name": True}, {"role": "prose"})
        rows = tuple(
            Row((Cell(lead, **way), Cell(beside), Cell(last)))
            for way in ways
            for lead in said
            for beside, last in zip(said, reversed(said), strict=True)
        )
        for declared in (DataTable("Examples", columns, rows), DataTable("Examples", (), rows)):
            together = drawn(declared)
            with mock.patch.object(Row, "plain", new=False):
                self.assertEqual(together, drawn(declared))


class ValueOnItsLineTests(SimpleTestCase):
    def test_a_moment_opens_its_line_with_a_capital_and_follows_words_without_one(self):
        due = timezone.now() + timedelta(hours=11, minutes=30)
        cells = Cell(moment=due), Cell(when(due)), Cell("Runs", parts=Listed(Cell(moment=due), join="spaced"))
        said = ["In 11 hours", "In 11 hours", "Runs in 11 hours"]
        shown = DataTable("Example runs", tuple(map(Field, "ABCD")), (Row((Cell("Example"), *cells)),))
        self.assertEqual(texts(drawn(shown), "td")[:3], said)
        facts = tuple(Fact("Due", cell) for cell in cells)
        self.assertEqual(texts(render("{% facts items=facts %}", facts=facts), "dd"), said)

    def test_a_value_and_the_words_beside_a_heading_open_on_a_capital_and_a_name_as_written(self):
        joined = str(Listed(Quoted("example"), "on the web", join="spaced"))
        said = "at the commit", Listed("at", Code("a1b2c3")), Code("example"), joined, "example-01", "web/run.yml"
        opens = "At the commit", "At · a1b2c3", "example", "example on the web", "example-01", "web/run.yml"
        facts = tuple(Fact("Example", each) for each in said)
        drawn_as = texts(render("{% facts items=facts %}", facts=facts), "dd")
        self.assertEqual([" ".join(each.split()) for each in drawn_as], list(opens))
        parts = tuple(Section("Example", Cell("Body"), aside=each) for each in said)
        beside = with_class(render("{% page_sections parts %}", parts=parts), "section-aside")
        self.assertEqual([" ".join(each.words.split()) for each in beside], list(opens))

    def test_a_dot_stands_between_the_things_a_cell_names(self):
        things = links(EntityLink(name, f"/example/{name}/") for name in ("example-one", "example-two"))
        shown = DataTable("Examples", (Field("A"),), (Row((things,)),))
        self.assertEqual(" ".join(texts(drawn(shown), "td")[0].split()), "example-one · example-two")


class RowBytesTests(SimpleTestCase):
    def test_a_rows_bytes_hold_to_their_budget(self):
        """Bytes per row of a table like the connections list, whose rows hold
        a ranked column, a list's rest and a block beneath: a number load does
        not move, so it holds the cut of writing each cell once."""

        reads = ("DNS client", "DNS lookups", "DNS server", "Internal DNS record")

        def row(n: int) -> Row:
            return Row(
                (
                    Cell(
                        f"example-{n}",
                        url=f"/example/{n}/",
                        name=True,
                        lines=(
                            Cell(f"192.0.2.{n}:8080", role="data"),
                            Cell("Reached at example-host", muted=True, shows="narrow-more"),
                        ),
                        below=(Below("Changes", (Cell("A record"),)),),
                    ),
                    Cell(
                        fit=True,
                        parts=Listed(*(Cell(read) for read in reads)),
                    ),
                    Cell("example-host", url="/example/host/"),
                    replace(Cell.state(MachineState.ONLINE), lines=(Cell("Full access", muted=True, shows="more"),)),
                ),
                id=f"row-{n}",
                actions=(PageAction("Edit", f"/example/{n}/edit/"),),
            )

        rows = 20
        columns = (
            Field("Connection", kind="identifier"),
            Field("Reads", drop=2),
            Field("Reaches", drop=1),
            Field("State", kind="status"),
        )
        html = drawn(DataTable("Things", columns, tuple(row(n) for n in range(rows))))
        body = re.search(r"<tbody>.*</tbody>", html, re.DOTALL).group(0)

        self.assertLessEqual(len(body.encode()) / rows, ROW_BYTES)


@override_settings(STORAGES=_PLAIN_ASSETS)
class EmptyListBytesTests(SignedInTestCase):
    def test_a_page_with_no_rows_holds_to_its_chrome_budget(self):
        """What every page carries, read where no row adds to it: a number load
        does not move, so a frame or a part added to every page is weighed."""

        page = self.client.get(reverse("expenses:list"))
        # The sections' list grows with what is composed, so it is left out.
        chrome = re.sub(r'<nav class="primary-nav".*?</nav>', "", page.content.decode(), flags=re.DOTALL)

        self.assertEqual(with_class(page, "data-table"), [])
        self.assertLessEqual(len(chrome.encode()), CHROME_BYTES)


class LoneGroupTests(SimpleTestCase):
    def test_a_lone_groups_heading_stands_only_where_it_says_more_than_its_rows(self):
        rows = (Row((Cell("example-01"),)), Row((Cell("example-02"),)))
        columns = (Field("Name"),)
        headings = {
            name: len(with_class(drawn(DataTable("Things", columns, groups=groups)), "row-group"))
            for name, groups in {
                "counted": (Group("Example", rows, counted=True),),
                "linked": (Group("Example", rows, counted=True, href="/example/"),),
                "named": (Group("Example", rows),),
                "two": (Group("Example", rows, counted=True), Group("Other", rows, counted=True)),
            }.items()
        }

        self.assertEqual(headings, {"counted": 0, "linked": 1, "named": 1, "two": 2})
