"""A figure says which way it went and where its line leads, through the one band that draws it."""

from django.test import SimpleTestCase


class KpiLinkTests(SimpleTestCase):
    def test_a_line_with_a_link_needs_its_words(self):
        from ..card_items import Kpi
        from ..labels import dotted

        for detail in ("", dotted("12 example expenses", "3 example refunds")):
            with self.subTest(detail=detail), self.assertRaises(ValueError):
                Kpi("Expenses", "$120.00", detail, detail_url="/example/expenses/")


class AnswerTests(SimpleTestCase):
    """A domain object's value reaches a fact as its short answer over its reasons."""

    def test_a_sentence_as_the_answer_and_a_tone_without_its_reason_are_refused(self):
        from ..card_items import Answer
        from ..tone import Phrase

        for made in (lambda: Answer("Can't check: no package list"), lambda: Answer(Phrase("2 mounts", "attention"))):
            with self.subTest(), self.assertRaises(ValueError):
                made()

    def test_the_words_that_ask_something_lead_in_their_tone(self):
        from ..card_items import Answer
        from ..tone import Phrase

        said = Answer.of(
            Phrase("3 of 3 running", "good"), Phrase("1 has an update", "attention"), Phrase("1 stopped", "serious")
        )
        calm = Answer.of(Phrase("3 of 3 running", "good"), Phrase("All up to date", "neutral"))

        self.assertEqual((said.short, said.tone), ("1 stopped", "serious"))
        self.assertEqual((calm.short, calm.tone), ("3 of 3 running", "good"))
