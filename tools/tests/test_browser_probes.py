"""What the browser gate hands the page, held without a browser."""

import ast
import importlib
import re
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, tag

from hq.platform.core import verdicts
from hq.platform.core.stylesheets import SHEETS
from hq.platform.core.tests.browser import catalog
from hq.platform.core.tests.browser.serving import static_file
from tools.browser import survey
from tools.browser.probes import Role, axe, settle
from tools.browser.probes.audit import AUDIT
from tools.browser.probes.palette import LINE_CONTRAST, losses, lost_fills
from tools.browser.survey import palette_probes, survey_checks
from tools.browser.widths import WIDE
from tools.tests.browser_modules import browser_modules

# Every module of the browser packages, found rather than listed, so a new
# probe is read without an edit here.
MODULES = tuple(importlib.import_module(name) for name in browser_modules())

_WALK = re.compile(r"\bcreate(?:TreeWalker|NodeIterator)\(")


def _arguments(source: str, start: int) -> list[str]:
    """The top-level arguments of the call whose ``(`` is at ``start``."""

    depth, current, found = 0, [], []
    for char in source[start:]:
        if char in "([{":
            depth += 1
            if depth == 1:
                continue
        elif char in ")]}":
            depth -= 1
            if depth == 0:
                return [*found, "".join(current)]
        elif char == "," and depth == 1:
            found.append("".join(current))
            current = []
            continue
        current.append(char)
    raise AssertionError(f"unbalanced call in {source[start : start + 60]!r}")


def walks_with_a_callback(source: str) -> list[str]:
    """Each tree walk in ``source`` that hands the engine a filter to call."""

    return [
        source[match.start() : match.start() + 80]
        for match in _WALK.finditer(source)
        if len(_arguments(source, match.end() - 1)) > 2
    ]


def probes() -> dict[str, str]:
    """Every probe source the gate holds, and the audit's."""

    held = {
        f"{module.__name__}.{name}": value
        for module in MODULES
        for name, value in vars(module).items()
        if name.startswith("_") and isinstance(value, str)
    }
    return held | {AUDIT.name: AUDIT.read_text(encoding="utf-8")}


class ProbeTests(SimpleTestCase):
    def test_no_probe_walks_the_page_with_a_callback(self):
        """An engine with script off refuses to call a page function back, so
        a walk with a filter throws there instead of reading the page."""

        self.assertTrue(walks_with_a_callback("document.createTreeWalker(el, NodeFilter.SHOW_TEXT, (n) => f(n, 1))"))
        self.assertFalse(walks_with_a_callback("document.createTreeWalker(f(el, 1), NodeFilter.SHOW_TEXT)"))
        self.assertTrue(any(_WALK.search(source) for source in probes().values()), "the walk found no probe")
        self.assertEqual(
            {name: walks for name, source in probes().items() if (walks := walks_with_a_callback(source))}, {}
        )


class SurveyCheckTests(SimpleTestCase):
    def test_a_check_that_holds_only_once_script_has_run_is_left_out_without_it(self):
        """Only script folds a row, so a page with none is never held to keep
        its rows folded; the gate and the look both read the survey this way."""

        scripted = {name for name, check in survey.CHECKS.items() if check.scripted}
        self.assertIn("folded rows stay folded", scripted)
        self.assertLessEqual(scripted, set(survey_checks("/", WIDE)))
        self.assertEqual(scripted & set(survey_checks("/", WIDE, scripted=False)), set())

    def test_every_palette_check_reads_the_page_settled(self):
        """A color caught mid-transition is one the page never settles on,
        so each check of the colors a page paints finishes its transitions
        first."""

        first = f"async (arg) => {{ ({settle.FINISH_TRANSITIONS})(); return "
        axe.axe_probe.cache_clear()
        try:
            with mock.patch.object(axe, "axe_core", return_value=""):
                sources = {check: source for check, (source, _arg) in palette_probes().items()}
                sources["axe"] = axe.rules_read()[0]
        finally:
            axe.axe_probe.cache_clear()
        self.assertIn("contrast", sources)
        self.assertEqual(sorted(check for check, source in sources.items() if not source.startswith(first)), [])

    def test_a_finding_is_fixed_at_the_part_that_names_its_class(self):
        """A class one Part names outranks a prefix another Part writes
        (`is-*`), wherever each stands in the finding."""

        said = "th.is-folded in tr.row-detail is drawn over tr#example.is-expanded by 200x20px"
        self.assertEqual(survey.drawn_by("into a neighbor", said)[1], "templates/partials/_data_table.html")

    def test_a_failure_says_what_a_reader_sees_and_the_least_page_that_finds_it_again(self):
        """A defect found on an estate page and on a catalog entry is found
        again on the entry alone, and a Part read from a class the finding
        names, never measured by its check, is said to be unconfirmed."""

        gates = {name: check for name, check in survey.CHECKS.items() if check.role is Role.GATE}
        measured = next(name for name, check in gates.items() if check.part)
        guessed = next(name for name, check in gates.items() if not check.part)
        entry = catalog.PAGES[0]
        for check, unconfirmed in ((measured, False), (guessed, True)):
            with self.subTest(check=check):
                found = [
                    survey.finding(check, "table.data-table +40px", page, again=f"look {page}", page=page)
                    for page in ("/infrastructure/containers/", entry)
                ]
                (verdict,) = verdicts.verdicts(found)
                self.assertIn(gates[check].reader_sees, str(verdict))
                self.assertEqual("unconfirmed" in str(verdict), unconfirmed)
                self.assertIn(f"look {entry}", str(verdict))
                self.assertNotIn("look /infrastructure", str(verdict))


@tag("source")
class CheckRegistryTests(SimpleTestCase):
    def test_the_survey_names_no_check(self):
        """A check is declared beside its probe, so a new one is an edit to
        its probe module and never to the survey."""

        source = Path(survey.__file__).read_text(encoding="utf-8")
        named = {
            node.value
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        self.assertEqual(sorted(named & set(survey.CHECKS)), [])


class LostFillTests(SimpleTestCase):
    """The palettes are one set of distinctions: a box one sets apart, the
    other does too."""

    def test_a_fill_one_palette_loses_is_named_with_the_palette_that_loses_it(self):
        steps = {
            "light": {"4": [1.15, "code (light)"], "9": [1.02, "tag (light)"]},
            "dark": {"4": [1.04, "code (dark)"], "9": [1.2, "tag (dark)"]},
        }
        found = lost_fills(steps, LINE_CONTRAST)
        self.assertEqual(len(found), 2)
        self.assertIn("dark loses code (dark)", found[0])
        self.assertIn("light loses tag (light)", found[1])

    def test_a_fill_both_show_or_both_keep_faint_passes(self):
        steps = {
            "light": {"1": [1.3, "chip"], "2": [1.04, "raised row"]},
            "dark": {"1": [1.2, "chip"], "2": [1.05, "raised row"]},
        }
        self.assertEqual(lost_fills(steps, LINE_CONTRAST), [])

    def test_a_fill_painted_in_one_palette_only_is_lost_in_the_other(self):
        steps = {"light": {"3": [1.2, "active item"]}, "dark": {}}
        self.assertEqual(len(lost_fills(steps, LINE_CONTRAST)), 1)
        self.assertIn("dark loses active item", lost_fills(steps, LINE_CONTRAST)[0])

    def test_a_lost_fill_says_what_paints_it_in_the_palette_that_loses_it(self):
        steps = {
            "light": {"4": [1.15, "code (light)"], "9": [1.02, "tag (light)"]},
            "dark": {"4": [1.04, "code (dark)"], "9": [1.2, "tag (dark)"]},
        }
        self.assertEqual(losses(steps, LINE_CONTRAST), [("4", "dark"), ("9", "light")])
        found = lost_fills(steps, LINE_CONTRAST, {"4": "--code-bg in dark", "9": "no token paints this"})
        self.assertTrue(found[0].startswith("dark loses code (dark)"), found[0])
        self.assertTrue(found[0].endswith("--code-bg in dark"), found[0])
        self.assertTrue(found[1].endswith("no token paints this"), found[1])


class StaticFileTests(SimpleTestCase):
    def test_every_face_the_gate_serves_waits_for_its_font(self):
        """A face the browser may skip when late would be read in either face
        from run to run, so the gate's copy of the stylesheet waits for it."""

        served = b"\n".join(static_file(sheet)[1] for sheet in SHEETS)
        self.assertIn(b"@font-face", served)
        self.assertEqual(re.findall(rb"font-display:\s*optional", served), [])
