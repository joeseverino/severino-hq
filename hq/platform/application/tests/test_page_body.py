"""What a page's sections say of how they sit, and what a record's page may name."""

import re
from dataclasses import replace

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase, tag
from django.urls import reverse

from hq.platform.core.testing import person, render

from .. import roles
from ..markup_testing import text, texts
from ..page_body import ROW_COLUMNS, Band, Readout, Section, arranged, listed
from ..record_pages import RecordPageMixin
from ..role_choices import Role
from ..short_lists import short_list
from ..tables import LONG_ROWS, Cell, Fact


def _table(*cells: str, **options) -> Section:
    return Section(
        "Example", listed([f"Column {at}" for at, _ in enumerate(cells)], (tuple(map(Cell, cells)),)), **options
    )


class ArrangementTests(SimpleTestCase):
    def test_short_sections_share_a_row_and_a_wide_one_or_a_fold_takes_its_own(self):
        facts = Section("Facts", (Fact("Host", "example-01"),))
        short, fold = _table("one", "two", "three"), _table("one", folded=True)
        wide = _table("one", "two", "three", "four")
        # A column no row says anything in is not drawn.
        blank = _table("one", "", "three", "four")
        readout = Section("Output", Readout("one line"))

        named = Section("Projects", short_list("Projects", ((Cell("One"),),)))
        told = Section("Projects", short_list("Projects", ((Cell("One").beside("Live, " * 10),),)))
        band = Section("Traffic", Band((*facts.body, Fact("Views"))))
        long = Section("Grants", listed(("Host",), ((Cell("example-01"),),) * LONG_ROWS))
        many = Section("Ways", (fold,) * ROW_COLUMNS)

        self.assertEqual(
            list(arranged((facts, short, wide, blank, facts, fold, readout, named, band, told, long, short, many))),
            [
                (facts, short),
                (wide,),
                (blank, facts),
                (fold,),
                (readout,),
                (named, band),
                (told,),
                (long,),
                (short,),
                (many,),
            ],
        )

    def test_a_pages_title_heads_only_the_facts_it_opens_on(self):
        band = Section("Traffic", Band((Fact("Views", "3"),)))

        for drawn, headings in (
            ((band,), []),
            ((replace(band, folded=True),), ["Traffic"]),
            ((listed(("Host",), ((Cell("example-01"),),)), band), ["Traffic"]),
        ):
            with self.subTest(drawn=drawn):
                page = render("{% page_sections sections %}", sections=drawn)
                self.assertEqual(texts(page, "h2"), headings)

    def test_a_section_with_nothing_to_say_is_left_out(self):
        empty = (Section("Facts", (Fact("Host"),)), Section("Output", Readout(" \n")), Section("Table", listed((), ())))

        self.assertEqual(list(arranged(empty)), [])

    @tag("source")
    def test_the_flow_takes_a_whole_row_from_the_columns_a_section_counts(self):
        from hq.platform.core.stylesheets import STATIC

        css = (STATIC / "css" / "app" / "layout.css").read_text(encoding="utf-8")
        counts = set(re.findall(r"table(?::not\([^)]*\))? > thead > tr > :nth-child\((\d+)\)", css))
        self.assertEqual(counts, {str(ROW_COLUMNS)})


class PageTests(SimpleTestCase):
    def test_a_page_names_no_template_beside_its_body_and_a_records_no_capability(self):
        page = {"resource": "example", "body": lambda self: ()}
        for named, refused in (
            ({"template_name": "example.html"}, "names no template"),
            ({"required_capability": "example.read"}, "names no capability"),
        ):
            with self.subTest(refused), self.assertRaisesRegex(ImproperlyConfigured, refused):
                type("ExamplePage", (RecordPageMixin,), page | named)


class FormTests(TestCase):
    def test_a_form_its_reader_may_not_send_says_so_where_its_verb_stands(self):
        roles.assign(person(self.client, "example-viewer"), Role.VIEWER)

        self.assertIn("Blocked", text(self.client.get(reverse("projects:create"))))
