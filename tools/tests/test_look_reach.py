"""A changed rule reaches the catalog entries it can match, and none it cannot: an entry is spared only when
its markup lacks a word every way of the rule requires, so fast's look never skips a page the change styles."""

from unittest import mock

from django.test import SimpleTestCase

SHEET = """.example-table .example-panel { gap: 0; }
:where(.example-button, button:not([class])) { margin: 0; }
.example-list:is(.example-wide, .example-flat) .example-item:not(.example-gone) { padding: 0; }
.example-fold[data-open] > .example-body { display: block; }
.example-row:hover > [data-open] { color: red; }
"""


class ReachTests(SimpleTestCase):
    def ways(self, line: int) -> set[frozenset[str]]:
        from tools.look import reach

        with mock.patch.object(reach, "_scripted", return_value=frozenset({"data-open"}), create=True):
            return {way for _, ways in reach._reached(SHEET, [line]) for way in ways}

    def test_a_rule_requires_every_word_of_one_of_its_ways(self):
        self.assertEqual(self.ways(1), {frozenset({"example-table", "example-panel"})})
        self.assertEqual(
            self.ways(3),
            {
                frozenset({"example-list", "example-wide", "example-item"}),
                frozenset({"example-list", "example-flat", "example-item"}),
            },
        )

    def test_a_way_that_names_only_an_element_or_a_scripted_state_reaches_every_page(self):
        self.assertIn(frozenset(), self.ways(2))
        self.assertEqual(self.ways(4), {frozenset({"example-fold", "example-body"})})
        self.assertEqual(self.ways(5), {frozenset({"example-row"})})
