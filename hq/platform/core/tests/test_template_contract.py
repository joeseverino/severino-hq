"""The host's templates as a contract: what an extension may use."""

import io
import re
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from django.template import engines
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase, tag

from hq.platform.application.tests.source import template_files
from hq.platform.core import plugin_validation as validation, template_contract
from hq.platform.core.plugin_validation import template_violations
from hq.platform.core.tests.browser.catalog.drawings import drawings
from hq_sdk.money import money
from hq_sdk.pages import PageAction, PageDialog, page_context
from hq_sdk.testing import plain

ROOT = Path(__file__).resolve().parents[4]

# One extension that steps outside the contract every way there is, beside
# what it may use of its own.
OUTSIDE = {
    "templates/example/shell.html": '{% extends "base.html" %}{% block content %}{% endblock %}',
    "templates/example/list.html": (
        '{% extends "list_page.html" %}\n{% block page %}{{ block.super }}{% endblock %}\n'
    ),
    "templates/example/includes.html": (
        '{% include "partials/_modal.html" with id="x" %}\n'
        '{% include "partials/_empty_state.html" with message="None yet." compact=True %}\n'
        '{% for field in form %}{% include "partials/_dropzone.html" %}{% endfor %}\n'
        '{% include "example/_own.html" %}\n'
        '{% include "partials/_form.html" with form=form verb="Save" only %}\n'
        '{% include "partials/_form.html" with form=form only %}'
    ),
    "templates/example/_own.html": "{% load example_tags %}{{ value|doubled }}{% lorem 1 w %}",
    "templates/example/tags.html": (
        "{% load nav_tags %}\n{% change_table %}\n{{ value|readable }}\n{{ count|counted }}\n"
        '{% data_table rows color="red" %}\n{% present first second %}x{% endpresent %}'
    ),
    "templates/example/markup.html": (
        '<div class="compact invented {{ chosen }}">\n<p data-secret>x</p><svg data-chart></svg></div>\n'
        '<span class="compact" style="--part: {{ width }}">x</span>\n<H1 id="own">{{ title }}</H1>'
    ),
    # A class beside a tag is still written, and one built from a value is
    # its prefix's.
    "templates/example/beside.html": (
        '<b class="{% if a %}glow{% endif %}"></b>\n<i class="compact {% if b %}kpi{% endif %}"></i>\n'
        '<s class="tone-{{ t }}"></s>'
    ),
    "templates/example/parts.html": (
        '{% card %}{% section "A" %}B{% aside %}C{% endsection %}{% aside %}C{% endcard %}\n'
        "{% aside %}D\n"
        '{% card css="compact invented-card" %}{% endcard %}{% card css=chosen %}{% endcard %}\n'
        '{% button "Go" url css="invented-button" %}\n{% card css="invented-note" %}{% endcard %}\n'
        '{% facts %}{% fact "A" value=n %}{% detail %}B{% endfacts %}'
    ),
    "templatetags/example_tags.py": (
        "from django import template\n\nregister = template.Library()\n\n\n"
        "def doubled(value):\n    return value * 2\n\n\nregister.filter(doubled)\n"
    ),
}


class TemplateValidationTests(SimpleTestCase):
    def test_the_example_extension_uses_only_public_pieces(self):
        self.assertEqual(template_violations(ROOT / "tests" / "fixtures"), [])

    def test_every_way_outside_the_contract_is_named_where_it_is(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name, text in OUTSIDE.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text, encoding="utf-8")
            found = template_violations(root)

        expected = {
            "shell.html:1": "base.html",
            "list.html:2": "block page",
            "includes.html:1": "partials/_modal.html",
            "includes.html:2": "compact",
            "includes.html:3": "field",
            "includes.html:6": "verb",
            "tags.html:1": "nav_tags",
            "tags.html:2": "change_table",
            "tags.html:3": "readable",
            "tags.html:4": "counted",
            "tags.html:5": "color",
            "tags.html:6": "present",
            "markup.html:1": "invented",
            "markup.html:2": "data-secret",
            "markup.html:3": "style attribute",
            "markup.html:4": "heading",
            "beside.html:1": "class glow ",
            "beside.html:2": "class kpi ",
            "beside.html:3": "class tone-* ",
            "parts.html:1": "aside",
            "parts.html:2": "aside",
            "parts.html:3": "invented-card",
            "parts.html:4": "invented-button",
            "parts.html:5": "invented-note",
            "parts.html:6": "detail",
        }
        for place, name in expected.items():
            with self.subTest(place=place):
                self.assertTrue(any(place in line and name in line for line in found), f"{place} {name} not in {found}")
        self.assertEqual(len(found), len(expected), found)


class ClassWordsTests(SimpleTestCase):
    def test_attributes_and_tag_options_are_read_outside_comments(self):
        self.assertEqual(
            template_contract.class_words(
                '<p class="note {{ tone }} tone-{{ x }}{% if a == "b" %} on {% endif %}">\n{% card css="frame wide" %}'
                '{% comment %}<b class="gone">{% endcomment %}{# class="gone" #}{% button link_css=\'link\' %}'
            ),
            [(2, "frame"), (2, "wide"), (2, "link"), (1, "note"), (1, "tone-*"), (1, "on")],
        )

    def test_a_tag_ends_a_word_unless_a_hyphen_joins_it_across(self):
        words = template_contract.class_words(
            '<a class="tab{% if a %} tab-current{% endif %}"><b class="{% if a %}band{% else %}list{% endif %}">'
            '<i class="table{% if dense %} is-dense{% endif %}"><s class="series-{{ slot }}{% if a %} is-start{% endif %}">'
            '<u class="tone-{% if a %}ok{% endif %} mark-{% if a %}{% endif %} {{ a }}-{{ b }}">'
        )

        self.assertEqual(
            {word for _, word in words},
            {"tab", "tab-current", "band", "list", "table", "is-dense", "series-*", "is-start", "tone-*", "mark-*"},
        )


@tag("source")
class PublicClassTests(TestCase):
    def test_every_class_an_extension_may_write_the_host_writes_too(self):
        """A public class only an extension writes is the host styling, or
        declaring, what it may not know: each is written by a host template, a
        script, or Python a part's catalog entry draws."""

        words = {
            word
            for path in (ROOT / "templates").rglob("*.html")
            for _, word in template_contract.class_words(path.read_text(encoding="utf-8"))
        }
        for path in (ROOT / "static" / "js").rglob("*.js"):
            words |= set(re.findall(r"[\w-]*\w", path.read_text(encoding="utf-8")))
        words |= set().union(*(drawing.words for drawing in drawings().values()))
        built = tuple(word[:-1] for word in words if word.endswith("*"))

        unwritten = {
            name for name in template_contract.public_classes() if name not in words and not name.startswith(built)
        }

        self.assertEqual(unwritten, set())


# The shapes a report can lose: a violation inside a block override, the same
# violation twice in one template and twice on one line, a template no view
# renders, a template that is not HTML, and an include named at render time.
EVERY = {
    "example_pkg/__init__.py": "",
    "example_pkg/templates/example/list.html": (
        '{% extends "list_page.html" %}\n{% block page %}\n{{ block.super }}\n'
        '{% include "partials/_modal.html" with id="import" %}\n{% endblock %}\n'
    ),
    "example_pkg/templates/example/detail.html": (
        '{% extends "page.html" %}\n{% block page %}\n{% if empty %}\n'
        '{% include "partials/_empty_state.html" with message="None." compact=True %}\n{% else %}\n'
        '{% include "partials/_empty_state.html" with message="Nothing." compact=True %}\n{% endif %}\n'
        '{% include "partials/_empty_state.html" with message="A." compact=True %}'
        '{% include "partials/_empty_state.html" with message="B." compact=True %}\n{% endblock %}'
    ),
    "example_pkg/templates/example/_unrendered.html": '{% include "partials/_modal.html" %}',
    "example_pkg/templates/example/email.txt": "{{ total|readable }}",
    "example_pkg/templates/example/chosen.html": "{% include chosen %}",
    "example_pkg/templates/example/icon.png": b"\x89PNG\r\n\x1a\n\xff\xfe",
}


class TemplateValidationCompletenessTests(SimpleTestCase):
    def test_every_violation_in_every_template_is_reported(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name, content in EVERY.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                if isinstance(content, bytes):
                    (root / name).write_bytes(content)
                else:
                    (root / name).write_text(content, encoding="utf-8")
            found = template_violations(root)

        def at(place: str, name: str) -> list[str]:
            return [line for line in found if f"/{place}:" in line and name in line]

        self.assertEqual(len(at("list.html:2", "block page")), 1, found)
        self.assertEqual(len(at("list.html:4", "partials/_modal.html")), 1, found)
        self.assertEqual(len(at("detail.html:4", "compact")), 1, found)
        self.assertEqual(len(at("detail.html:6", "compact")), 1, found)
        self.assertEqual(len(at("detail.html:8", "compact")), 2, found)
        self.assertEqual(len(at("_unrendered.html:1", "partials/_modal.html")), 1, found)
        self.assertEqual(len(at("email.txt:1", "readable")), 1, found)
        self.assertEqual(len(at("chosen.html:1", "render time")), 1, found)
        self.assertEqual(len(found), 9, found)

    def test_a_root_with_no_package_fails_rather_than_passes(self):
        with (
            TemporaryDirectory() as directory,
            mock.patch("sys.argv", ["validation", directory]),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(validation.main(), 2)


class EveryTemplateTests(SimpleTestCase):
    """Every template HQ and its extensions serve compiles, so one no page
    walk draws is refused before it ships."""

    def test_every_template_compiles(self):
        for name, _path in template_files():
            with self.subTest(name):
                engines["django"].get_template(name)


class TemplateRecordTests(SimpleTestCase):
    def test_a_partials_parameters_are_what_it_reads(self):
        nodelist = (
            engines["django"]
            .from_string(
                "{% if why %}{{ why }}{% endif %}{{ message }}{% for item in items %}{{ item }}{% endfor %}"
                '{{ label|default:"" }}{% with total=items|length %}{{ total }}{% endwith %}'
                '{% if why %}{% firstof why as said %}{% else %}{% firstof "" as said %}{% endif %}{{ said }}'
                "{% partialdef aside %}{{ aside }}{% endpartialdef %}{% partialdef count inline %}{{ count }}{% endpartialdef %}"
                # A tag built to go without an argument reads it only when given.
                "{% reading_age_of reading at as age %}{{ age }}"
                # Forwarded arguments keep their role even under another name.
                '{% include "partials/_empty_state.html" with message=summary why=reason only %}'
            )
            .template.nodelist
        )
        reads = template_contract._Reads(engines["django"].engine)
        reads.walk(nodelist, set(), frozenset())

        self.assertEqual(
            reads.found,
            {
                "why": False,
                "message": True,
                "items": True,
                "label": False,
                "count": True,
                "reading": False,
                "at": False,
                "summary": True,
                "reason": False,
            },
        )

    def test_a_public_block_the_frame_stops_drawing_fails_the_record(self):
        with (
            mock.patch.dict(template_contract.FRAMES, {"list_page.html": ("summary", "empty")}),
            self.assertRaisesMessage(ValueError, "empty"),
        ):
            template_contract.describe()


class PageDialogTests(SimpleTestCase):
    def render(self, *actions):
        request = RequestFactory().get("/")
        return render_to_string("page.html", page_context("Example", actions=actions), request=request)

    def test_the_frame_draws_each_declared_dialog_once(self):
        dialog = PageDialog("import", "Import records", "partials/_empty_state.html", lede="Known files are skipped.")
        html = self.render(PageAction("Import", "/example/import/", primary=True, modal=dialog), PageAction("All", "/"))

        self.assertEqual(html.count('id="modal-import"'), 1)
        self.assertIn('href="/example/import/" data-modal-open="import"', html)

    def test_a_dialog_the_host_draws_elsewhere_is_only_opened(self):
        html = self.render(PageAction("Your connection", "/connection/", modal="connection"))

        self.assertIn('data-modal-open="connection"', html)
        self.assertNotIn('id="modal-connection"', html)

    def test_a_dialog_needs_a_usable_id(self):
        # Only a link opens one: a command's control takes no dialog.
        with self.assertRaises(ValueError):
            PageDialog("Import Records", "Import", "example/_form.html")


class TextHelperTests(SimpleTestCase):
    def test_plain_reads_no_break_spaces_as_spaces_and_drops_word_joiners(self):
        self.assertEqual(plain("2\xa0weeks, 3 days"), "2 weeks, 3 days")
        self.assertEqual(plain(b"2&nbsp;weeks 2&#160;days 2\xc2\xa0hours"), "2 weeks 2 days 2 hours")
        self.assertEqual(plain(money(-5)), "\u2212$5.00")
        self.assertEqual(plain(b"\xe2\x88\x92&#8288;$5"), "\u2212$5")
