"""A view model refuses, as it is built, a value a machine wrote."""

import pickle
from copy import copy

from django.test import SimpleTestCase, override_settings

from hq.platform.core.testing import render

from ..card_items import Answer
from ..display_words import Code, in_words
from ..findings.model import Finding, Level
from ..labels import as_later, capfirst, dotted, lower_first, prose, say
from ..markup_testing import text
from ..payload_words import changed_words, value_words
from ..quoted import Quoted
from ..service_context import Cell
from ..status_pill import status_pill
from ..tone import Phrase, Tone
from ..ui import ended, unended

DIGEST = "example/app:1.2@sha256:" + "0f" * 32
# What a host or a registry hands HQ, in shapes a page refuses.
ARRIVED = ("The host did not apply it: {'apps': [{'health': 'healthy'}]}", f"Moved {DIGEST}")


class InWordsTests(SimpleTestCase):
    def test_a_label_is_never_a_fields_name(self):
        with self.assertRaises(ValueError):
            in_words("confirm_prune", "Example", label=True)

    def test_a_quoted_name_is_exempt_in_a_sentence_and_the_words_around_it_are_not(self):
        """Through each step that rebuilds a sentence on its way to the check."""

        markup = 'title="example"'
        steps = (
            lambda said: said,
            ended,
            unended,
            capfirst,
            lower_first,
            as_later,
            lambda said: say(t"Beside {said}"),
            lambda said: prose(said, "and more"),
            lambda said: str(dotted(said, "more")),
            lambda said: pickle.loads(pickle.dumps(said)),
            copy,
        )
        for number, step in enumerate(steps):
            with self.subTest(step=number):
                in_words(step(say(t"an update of {Quoted(markup)} waits.")), "Example")
                for ours in (say(t"an update of {Phrase(markup)} waits."), f"an update of {Quoted(markup)} waits."):
                    with self.assertRaises(ValueError):
                        in_words(step(ours), "Example")
                with self.assertRaises(ValueError):
                    in_words(step(say(t'its title="ours" of {Quoted(markup)}')), "Example")


class ConstructionTests(SimpleTestCase):
    @override_settings(SEVERINO_STRICT_PRINT=False)
    def test_on_a_served_page_what_hq_did_not_write_is_shown_and_logged_by_where_never_what(self):
        for arrived in ARRIVED:
            with self.subTest(arrived), self.assertLogs("severino.print", "ERROR") as logged:
                cell = Cell(arrived)
                finding = Finding(
                    "example", "", "Example", Level(Tone.SERIOUS), arrived, evidence=(("Example", arrived),)
                )
            self.assertEqual({cell.text, finding.gist, finding.evidence[0][1]}, {arrived})
            self.assertNotIn(arrived, "".join(logged.output))
        with self.subTest("not text"), self.assertLogs("severino.print", "ERROR"):
            Cell(None, readout=True)

    def test_a_readout_is_shown_as_it_arrived(self):
        """A header, an address or an identifier is a record's own text, whatever it holds."""

        value = '"Chromium";v="159", "Not)A;Brand";v="24"'
        self.assertEqual(Cell(value, readout=True).text, value)
        with self.assertRaises(ValueError):
            Cell(value)
        with self.assertRaises(ValueError):
            Cell(None, readout=True)


class ValueWordsTests(SimpleTestCase):
    """A value read the way a person reads it, in a held request, an audit entry and a result."""

    def test_each_shape_reads_as_words(self):
        for value, schema, words in (
            (True, None, "yes"),
            (None, None, ""),
            (["a.example", "b.example"], None, "a.example, b.example"),
            (frozenset({"a.example"}), None, "a.example"),
            ([{"enabled": True}, {"enabled": False}], None, "2 entries"),
            ({"created": 3, "dns_name": "a.example"}, None, "created 3, DNS name a.example"),
            ({"spec": {"a": 1}}, None, "1 field"),
            ([{}, {}], {"items": {"title": "Runbook"}}, "2 runbooks"),
            (({},), {"anyOf": [{"type": "null"}, {"items": {"title": "Zone"}}]}, "1 zone"),
            # A title of several words names the list rather than one item of it.
            ([{}, {}], {"items": {"title": "Runbook list"}}, "2 entries"),
        ):
            with self.subTest(value=value, schema=schema):
                self.assertEqual(value_words(value, schema) if schema else value_words(value), words)

    def test_a_name_that_holds_markup_is_shown_as_it_was_written(self):
        name = "Switch <attic> two"
        for held in (name, ["Router", name], {"name": name, "slug": "switch"}, [{"name": name}], {name: "switch"}):
            with self.subTest(held=held):
                rows = changed_words({"item": None}, {"item": held})
                self.assertIn(name, " ".join(f"{row.label} {row.after}" for row in rows))


class AnswerTests(SimpleTestCase):
    def test_an_answer_is_a_short_phrase_led_by_what_asks_something(self):
        for made in (lambda: Answer("Can't check: no package list"), lambda: Answer(Phrase("2 mounts", "attention"))):
            with self.subTest(), self.assertRaises(ValueError):
                made()
        running, update = Phrase("3 of 3 running", "good"), Phrase("1 has an update", "attention")

        said = Answer.of(running, update, Phrase("1 stopped", "serious"))
        calm = Answer.of(running, Phrase("All up to date", "neutral"))

        self.assertEqual((said.short, said.tone), ("1 stopped", "serious"))
        self.assertEqual((calm.short, calm.tone), ("3 of 3 running", "good"))


class CaseTests(SimpleTestCase):
    """A first letter's case follows the kind of value it opens, never a guess."""

    def test_a_value_keeps_its_own_case_and_words_are_raised(self):
        def drawn(value):
            return render("{{ value|capfirst }}", value=value)

        for value in (
            Code("example-pull on example-host"),
            Quoted("ghcr.io/example/app is private"),
            "iOS example",
            "MagicDNS example",
            "example.com",
        ):
            with self.subTest(value=value):
                self.assertEqual({capfirst(value), lower_first(value), drawn(value)}, {value})
                # A page's text is read as it is heard, a no-break space as a space.
                self.assertEqual(text(status_pill(value)), value.replace("\xa0", " "))
        # A run keeps the kind of the value it opens on.
        run = dotted(Code("example.com"), "Example CA")
        self.assertEqual({capfirst(run), drawn(run)}, {str(run)})
        self.assertEqual({drawn("exited"), text(status_pill("exited"))}, {"Exited"})

    def test_a_sentences_case_and_stop_follow_the_kind_of_each_value_it_says(self):
        for sentence, said in (
            (t"{Code('example-host')} is down.", "example-host is down."),
            (t"{Quoted('ghcr.io/example')} is private.", "ghcr.io/example is private."),
            (t"{Phrase('exited')} at noon", "Exited at noon"),
            (t"Made by {Phrase('exited')}", "Made by exited"),
            # A stop after a value that ends on one is said once.
            (t"Made by {Quoted('Example, Inc.')}.", "Made by Example, Inc."),
            (t"Made by {Quoted('Example Co')}.", "Made by Example Co."),
            # A template among the values is part of the one sentence.
            (t"It is {t'made by {Quoted("Example, Inc.")}'}.", "It is made by Example, Inc."),
        ):
            with self.subTest(said):
                self.assertEqual(say(sentence), said)
        # A sentence that opens on a value whose case is its own keeps that kind.
        self.assertTrue(say(t"{Code('example-host')} is down.").as_written)
        with self.assertRaises(ValueError):
            say(t"Held by {None}.")
