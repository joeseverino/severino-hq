"""What the value filters promise that no drawn example can show: words a
page gives are drawn as text, and a figure is rounded where it is written,
the same in a template as in Python."""

from decimal import Decimal
from html import unescape

from django.template import Context, Template
from django.test import SimpleTestCase
from django.utils.html import strip_tags

from hq.platform.application.markup_testing import select, texts
from hq.platform.application.ui import measured
from hq.platform.core.templatetags.value_tags import cell_line, code_spans, readout

# Words a page gives, drawn as markup only where a filter fails to escape them.
HOSTILE = "<i data-hostile></i>"


def drawn(source: str, **context) -> str:
    return Template("{% load value_tags %}" + source).render(Context(context))


class WordsGivenAreTextTests(SimpleTestCase):
    """EveryPartTests holds this for each part's options; these filters draw
    words outside any part."""

    def test_markup_given_to_a_value_filter_is_drawn_as_text(self):
        for written in (
            readout(f"{HOSTILE}.example.com:443"),
            cell_line(f"{HOSTILE} · example-web", "/example/"),
            code_spans(f"{HOSTILE} and `{HOSTILE}` then `x`{HOSTILE}"),
        ):
            with self.subTest(written):
                self.assertEqual(select(str(written), "data-hostile"), [])


class CodeInASentenceTests(SimpleTestCase):
    def test_a_code_name_holds_the_name_alone_and_the_sentence_its_punctuation_once(self):
        for written, said in (
            ("A titled part is a `{% section %}`.", "A titled part is a {% section %}."),
            ("A titled part is a `{% section %}`", "A titled part is a {% section %}."),
            (
                "From `hq_sdk.ui.line_chart`, or a spatial `ui.PathChart`.",
                "From hq_sdk.ui.line_chart, or a spatial ui.PathChart.",
            ),
        ):
            with self.subTest(written):
                line = drawn("{{ line|ended }}", line=code_spans(written))
                self.assertEqual(unescape(strip_tags(line)), said)
                self.assertEqual(
                    texts(line, "code"),
                    [piece for index, piece in enumerate(written.split("`")) if index % 2],
                )


class MeasuredTests(SimpleTestCase):
    def test_a_figure_is_rounded_half_away_from_zero_the_same_in_python_and_a_template(self):
        for value, unit, places, written in (
            (3.5712, "mi", 2, "3.57 mi"),
            # Half away from zero, as floatformat rounds, never to the even digit.
            (2.675, "mi", 2, "2.68 mi"),
            (1234.5, "lb", 0, "1,235 lb"),
            (Decimal("1234.50"), "ft", None, "1,234.50 ft"),
            # A negative count gives decimals only to a figure that is not whole.
            (2.0, "CPUs", -2, "2 CPUs"),
            (2.5, "CPUs", -2, "2.50 CPUs"),
            # Zero carries no sign.
            (0, "mi", 1, "0.0 mi"),
            (-0.04, "min", 1, "0.0 min"),
            (-0.04, "mi", -1, "0.0 mi"),
        ):
            argument = unit if places is None else f"{unit},{places}"
            for by, said in (
                ("python", measured(value, unit, places)),
                ("template", drawn("{{ x|measured:unit }}", x=value, unit=argument)),
            ):
                with self.subTest(value=value, unit=unit, places=places, by=by):
                    self.assertEqual(said, written)
