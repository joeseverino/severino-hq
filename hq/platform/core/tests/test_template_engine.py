"""What HQ's engine refuses as a template loads: a shape no template may
write, and a literal a tag refuses."""

import tempfile
from pathlib import Path

from django.conf import settings
from django.template import TemplateSyntaxError, engines
from django.test import SimpleTestCase, override_settings


def loaded(source: str):
    """``example.html`` written as ``source``, as the engine loads it."""

    with tempfile.TemporaryDirectory() as directory:
        Path(directory, "example.html").write_text(source, encoding="utf-8")
        backend = settings.TEMPLATES[0] | {"DIRS": [directory]}
        with override_settings(TEMPLATES=[backend]):
            return engines["django"].get_template("example.html")


class LoadedTests(SimpleTestCase):
    def test_each_shape_refuses_its_examples_and_keeps_the_rest(self):
        from hq.platform.core.hand_drawn import SHAPES
        from hq.platform.core.template_source import Source

        for shape in SHAPES:
            for source in shape.refuses:
                with self.subTest(shape.name, refused=source):
                    self.assertTrue(list(shape.find(Source(source))))
            for source in shape.keeps:
                with self.subTest(shape.name, kept=source):
                    self.assertEqual(list(shape.find(Source(source))), [])

    def test_what_is_refused_fails_as_its_template_loads_and_names_where(self):
        """A shape no template may write, and a literal a tag refuses."""

        for source, where in (
            ("<PRE>Example</PRE>", ":2"),
            ('{% status "Up" tone="goood" %}', ""),
            ('{% status "Up" chip=True tone="good" %}', ""),
            ('{% button "Open" "/example/" icon="hq-no-such-icon" %}', ""),
            ('{% button "Example" "/example/" look="ghost" css="example-pin" %}', ""),
            ('{% table_heading "Name" sort="name" local_sort=True %}', ""),
        ):
            with self.subTest(source), self.assertRaisesMessage(TemplateSyntaxError, f"example.html{where}"):
                loaded(f"<p>Example</p>\n{source}")
