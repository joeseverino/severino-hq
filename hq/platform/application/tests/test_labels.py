"""A line's parts joined by their dot, the case of its first letter, and its stop."""

from django.test import SimpleTestCase

from ..labels import dotted_html
from ..markup_testing import text, with_class


class DotTests(SimpleTestCase):
    def test_a_dot_after_a_painted_box_is_drawn_off_its_paint(self):
        from hq.platform.application.status_pill import status_pill

        drawn = dotted_html(status_pill("example", chip=True), "example two")
        (chip,) = with_class(drawn, "tag")
        self.assertNotIn("·", chip.text)
        self.assertIn("example · example two", text(drawn))


class CaseTests(SimpleTestCase):
    """A first letter's case follows the kind of value it opens, never a guess."""

    def test_a_value_keeps_its_own_case_and_words_are_raised(self):
        from django.template import Context, Template

        from ..display_words import Code
        from ..labels import capfirst, dotted, lower_first
        from ..markup_testing import text as said
        from ..quoted import Quoted
        from ..status_pill import status_pill

        drawn = Template("{{ value|capfirst }}")
        for value in (
            Code("example-pull on example-host"),
            Quoted("ghcr.io/example/app is private"),
            "iOS example",
        ):
            with self.subTest(value=value):
                self.assertEqual(capfirst(value), value)
                self.assertEqual(lower_first(value), value)
                self.assertEqual(drawn.render(Context({"value": value})), value)
                # A page's text is read as it is heard, a no-break space as a space.
                self.assertEqual(said(status_pill(value)), value.replace("\xa0", " "))
        # A run keeps the kind of the value it opens on.
        run = dotted(Code("example.com"), "Example CA")
        self.assertEqual(capfirst(run), str(run))
        self.assertEqual(drawn.render(Context({"value": run})), str(run))
        # Words are raised where they open.
        self.assertEqual(drawn.render(Context({"value": "exited"})), "Exited")
        self.assertEqual(said(status_pill("exited")), "Exited")


class SayTests(SimpleTestCase):
    """A sentence's case and stop are decided by the kind of each value it says."""

    def test_a_value_opening_a_sentence_keeps_its_own_case_and_words_are_raised(self):
        from ..display_words import Code
        from ..labels import say
        from ..quoted import Quoted
        from ..tone import Phrase

        name = "example-host"
        self.assertEqual(say(t"{Code(name)} is down."), "example-host is down.")
        self.assertEqual(say(t"{Quoted('ghcr.io/example')} is private."), "ghcr.io/example is private.")
        self.assertEqual(say(t"{Phrase('exited')} at noon"), "Exited at noon")
        self.assertEqual(say(t"Made by {Phrase('exited')}"), "Made by exited")
        # A sentence that opens on a value whose case is its own keeps that kind.
        self.assertTrue(say(t"{Code(name)} is down.").as_written)

    def test_a_stop_after_a_value_that_ends_on_one_is_said_once(self):
        from ..labels import say
        from ..quoted import Quoted

        self.assertEqual(say(t"Made by {Quoted('Example, Inc.')}."), "Made by Example, Inc.")
        self.assertEqual(say(t"Made by {Quoted('Example Co')}."), "Made by Example Co.")
        # A template among the values is part of the one sentence.
        self.assertEqual(say(t"It is {t'made by {Quoted("Example, Inc.")}'}."), "It is made by Example, Inc.")

    def test_a_value_that_is_no_words_is_refused(self):
        from ..labels import say

        with self.assertRaises(ValueError):
            say(t"Held by {None}.")


class StopTests(SimpleTestCase):
    def test_a_page_says_its_lede_as_its_view_gave_it(self):
        from django.template.loader import render_to_string

        from ..pages import Page

        for lede in ("Individual", "Example · Published", "An example sentence."):
            with self.subTest(lede=lede):
                drawn = render_to_string("partials/_page_head.html", {"page": Page(title="Example", lede=lede)})
                (shown,) = with_class(drawn, "page-lede")
                self.assertEqual(shown.words, lede)
