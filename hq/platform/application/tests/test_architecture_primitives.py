"""Questions asked in many places, each answered by one primitive or one definition.

The per-module ones are ast-grep rules, such as zone-membership-asked-by-in-zone.
Ruff's banned-api holds the imports.
"""

import re

from django.template.loader import render_to_string
from django.test import SimpleTestCase, tag

from .source import ROOT, source_files, template_files


@tag("source")
class FragmentPrimitiveTests(SimpleTestCase):
    """Reads are one component: `static/js/fragment.js`, the requests it builds
    on (`static/js/requests.js`), and the part it asks for.

    `lint:js` holds the scripts to it; this holds the templates that load
    and name its parts.
    """

    PRIMITIVE = ["requests.js", "fragment.js"]

    def test_the_primitive_loads_before_the_scripts_that_use_it(self):
        base = render_to_string("base.html")
        deferred = re.findall(r'js/([\w-]+\.js)"[^>]*\bdefer\b', base)

        self.assertGreater(len(deferred), len(self.PRIMITIVE))
        self.assertEqual(deferred[: len(self.PRIMITIVE)], self.PRIMITIVE)

    def test_every_part_a_template_names_is_one_something_answers(self):
        sources = [path.read_text(encoding="utf-8") for _name, path in template_files()]
        named = {name for text in sources for name in re.findall(r'data-fragment-name="(\w+)"', text)}
        defined = {name for text in sources for name in re.findall(r"{% partialdef (\w+)", text)}
        # A page answers a part by itself, or its whole body where a dialog shows it too (``PageMixin.regions``, ``panel``).
        for path in source_files(ROOT / "hq", "*views.py"):
            defined.update(
                re.findall(
                    r'^    (?:panel = |regions = frozendict\(\{)"(\w+)"', path.read_text(encoding="utf-8"), re.MULTILINE
                )
            )

        self.assertTrue(named)
        self.assertEqual(named - defined, set())
