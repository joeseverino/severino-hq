"""What each shared part refuses beyond what EveryPartTests writes for every
part (an unknown option, a required one left out, a value outside its
choices): a pairing of options a part cannot draw, refused where it is
written or drawn."""

from django import forms
from django.template import Context, RequestContext, Template, TemplateSyntaxError
from django.test import RequestFactory, SimpleTestCase

from hq.platform.application.labels import Listed
from hq.platform.application.page_parts import SectionPart
from hq.platform.application.pages import PageAction, RowOrder
from hq.platform.application.printable import Unprintable
from hq.platform.application.status_pill import status_pill
from hq.platform.application.table_layout import TRACKS
from hq.platform.application.tables import Cell, DataTable, Field, Row, RowEditor
from hq.platform.application.tone import Phrase
from hq.platform.application.ui import PageNavigation, PageSection
from hq.platform.core.templatetags.action_tags import MOST_BESIDE, head_actions
from hq.platform.core.templatetags.value_tags import or_empty
from hq.platform.core.testing import leaving, render

# Each written wrong in one way, and nothing else about it wrong.
SOURCES = (
    '{% list kind="dots" below="Affected" %}<li>example.com</li>{% endlist %}',
    "{% list muted=True %}<li>example.com</li>{% endlist %}",
    '{% list kind="chips" numbered=True %}<li>example.com</li>{% endlist %}',
    # Words between the items would join a run with no dot before them.
    '{% list kind="dots" %}Online<li>example-host</li>{% endlist %}',
    '{% list kind="dots" %}<li>Online</li> since today{% endlist %}',
    '{% select "view" options every="view" %}',
    '{% select "rule" options tone="allow" %}',
    '{% select "" options %}',
    # A count with no total, a hold with no way to it, a narrowing with no way back.
    '{% filter_bar shown=3 %}<input name="q">{% endfilter_bar %}',
    '{% filter_bar shown=3 total=12 held=held %}<input name="q">{% endfilter_bar %}',
    '{% filter_bar filtered=True %}<input name="q">{% endfilter_bar %}',
    '{% button "Example" "/example/" look="invented" %}',
    '{% button "Example" "/example/" look="ghost" css="example-pin" %}',
    '{% button "Example" offer=press data_example=True %}',
    '{% button "Open" outside=True %}',
    '{% button "Open" "https://example.com/" outside=True data_example=1 %}',
    '{% button "Example" "/example/" post=True %}',
    '{% button "Example" offer=link %}',
    '{% button "Example" "/example/" offer=press %}',
    '{% button "Example" offer=press value="down" %}',
    # A tone is written only as one value with its words.
    '{% status words tone="attention" %}',
    "{% status a.label tone=b.tone %}",
    "{% status a tone=b %}",
    "{% section counts=rows %}{% endsection %}",
    '{% load value_tags %}{{ x|measured:"mi,two" }}',
)

# A word that is no tone, wherever a tone colors words.
TONED = (
    "{{ tone|tone_class }}",
    "{% status x.label tone=x.tone %}",
    "{% status x.label tone=x.tone dot=True %}",
    "{% status x.label tone=x.tone pill=False %}",
    '{% status x.label tone=x.tone icon="shield" pill=False %}',
)

COLUMNS = tuple(Field(f"Column {at}") for at in range(TRACKS))
UP = Phrase("Up", "good")

MADE = (
    # A page head beside its title holds two to the most.
    lambda: head_actions([PageAction(label, f"/{label}/") for label in "abcde"], 1),
    lambda: head_actions([PageAction(label, f"/{label}/") for label in "abcde"], MOST_BESIDE + 1),
    # Context ink is only for a dotted state, a mark stands where a dot would,
    # and a chip is a name, with no dot.
    lambda: status_pill(UP, ink="context"),
    lambda: status_pill(UP, ink="context", pill=False),
    lambda: status_pill(UP, ink="other", dot=True),
    lambda: status_pill(UP, icon="check-circle", dot=True),
    lambda: status_pill(UP, icon="check-circle", chip=True),
    lambda: status_pill(UP, chip=True, dot=True),
    lambda: render('{% section "Renewals" more_url="/example/" %}<p>Body</p>{% endsection %}'),
    lambda: SectionPart(heading=""),
    lambda: SectionPart(heading="   "),
    lambda: SectionPart(heading="<b></b>"),
    lambda: SectionPart(heading="Receipts", empty="No receipts.", remedy_label="Upload one"),
    lambda: SectionPart(heading="Receipts", empty="No receipts.", remedy_url="/receipts/new/"),
    # A folded section's toggle holds no link, and a figure does not fold.
    lambda: SectionPart(heading="Runs", fold=True, more_label="All runs", more_url="/example/"),
    lambda: SectionPart(heading="Pace", figure=True, fold=True),
    lambda: SectionPart(heading="Today", when="day"),
    lambda: SectionPart(heading="Hosts", level=1),
    lambda: SectionPart(heading="Hosts", level=7),
    lambda: Field("Name", kind="color"),
    lambda: Field("Name", css="key-col", drop=1),
    lambda: Field("Name", drop=-1),
    lambda: leaving(Field("Name", drop=1), Field("Note")),
    # A table draws no more columns than its grid has tracks, its rows' actions counted.
    lambda: DataTable("Things", (*COLUMNS, Field("Over"))),
    lambda: DataTable(
        "Things", COLUMNS, (Row(tuple(Cell(each.label) for each in COLUMNS), actions=(PageAction("Open", "/"),)),)
    ),
    # A section's key is its place in the page's address, so each is one plain word and its own.
    lambda: PageSection("Recent work", "Recent work"),
    lambda: PageNavigation((PageSection("overview", "Overview"), PageSection("overview", "Again"))),
    # A total stands under its own heading, so a short row of them has no place to stand.
    lambda: DataTable("Things", (Field("Name"), Field("Bank"), Field("Cost")), footer=Row((Cell("Total"), Cell("3")))),
)


class PartRefusalTests(SimpleTestCase):
    def test_what_a_part_would_drop_or_draw_wrong_is_refused_as_it_is_written(self):
        (press,) = RowOrder("/example/7/", "example 7", up=True, down=False).presses
        held = {
            "options": (("", "Default"), ("allow", "On")),
            "held": ("3 readings",),
            "press": press,
            "link": PageAction("Example", "/example/"),
            "x": 1,
        }
        for source in SOURCES:
            with self.subTest(source), self.assertRaises(TemplateSyntaxError):
                render(source, **held)
        # One value with its words, however it is reached.
        for source in (
            '{% status "Up" tone="good" %}',
            "{% status a.label tone=a.tone %}",
            "{% status a.b.label tone=a|tone_class %}",
        ):
            with self.subTest(source):
                Template(source)

    def test_a_word_that_is_no_tone_is_refused_wherever_a_tone_colors_words(self):
        """A misspelled tone fails where it is drawn, never drawn as neutral, and a
        pill is never colored by a model's word ("archived"): only a Tone or a
        subject's Toned state."""

        for source in TONED:
            for word in ("goood", "archived"):
                refused = self.assertRaises((ValueError, TemplateSyntaxError))
                with self.subTest(source, word=word), refused:
                    render(source, tone=word, x={"label": "Example", "tone": word})

    def test_what_a_part_cannot_draw_is_refused_as_it_is_made(self):
        for at, made in enumerate(MADE):
            with self.subTest(at=at, line=made.__code__.co_firstlineno), self.assertRaises(ValueError):
                made()

    def test_a_thing_of_another_kind_is_refused_by_its_type(self):
        for press in (PageAction("Update example", "/example/update/"), "Update example"):
            # A usable press, or none, has no reason for the notice's words to be.
            with self.subTest(press=press), self.assertRaises(TypeError):
                render("{% notice press=press %}An example reason.{% endnotice %}", press=press)
        with self.assertRaises(Unprintable):
            or_empty(type("Named", (), {"__str__": lambda self: "example-operator"})())
        with self.assertRaises(TypeError) as refused:
            Template("{% data_table missing %}").render(Context())
        self.assertIn("{% data_table missing %}", " ".join(refused.exception.__notes__))

    def test_a_table_names_the_cell_or_the_value_it_cannot_draw(self):
        class Distance(forms.Form):
            distance_miles = forms.DecimalField()

        # A cell its row's open line copies holds no field, which the copy would draw twice.
        copied = Cell(field=object(), parts=Listed(Cell("since", shows="more"), join="spaced"))
        editor = RowEditor(Distance(), "example-01", "Correct", "/example/distance/", "Save", initial={"miles": "3.10"})
        request = RequestFactory().get("/example/runs/?edit=example-01")
        for table, refusal, said in (
            (
                DataTable("Things", (Field("Name"), Field("Note")), (Row((Cell("A"), copied)),)),
                ValueError,
                "holds no control",
            ),
            (
                DataTable("Runs", (Field("Run"),), (Row((Cell("example-01", name=True),), editor=editor),)),
                TemplateSyntaxError,
                "miles",
            ),
        ):
            with self.subTest(said), self.assertRaisesMessage(refusal, said):
                Template("{% data_table table %}").render(RequestContext(request, {"table": table}))
