"""Which host tests run beside the installed extensions (``composed``)."""

import contextlib
import io
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, override_settings

from hq.platform.core.tests import composed

TREE = {
    "example_rule/registry.py": """
from dataclasses import dataclass
from hq.platform.application import plugins

@dataclass
class Graph:
    commands: dict[str, object]
    kinds: tuple[object, ...]

@dataclass
class Report:
    count: int
    kinds: tuple[object, ...]

def entries() -> tuple[object, ...]:
    return (*_gathered().commands, "host")

def _gathered() -> Graph:
    return Graph({}, plugins.installed_plugins())

def one(name: str) -> tuple[object, ...]:
    return entries()

def report() -> Report:
    return Report(1, entries())

def counted() -> int:
    return len(entries())

def own() -> tuple[str, ...]:
    return ("host",)
""",
    "example_rule/tests/support.py": """
from example_rule.registry import entries

class WalksThem:
    def walk(self):
        return entries()

def every():
    return [entry for entry in entries()]
""",
    "example_rule/tests/host_only.py": "def host_only(): ...\n",
    "example_rule/tests/test_each.py": """
from example_rule import registry
from example_rule.registry import counted, entries, one, own, report
from .host_only import host_only
from .support import WalksThem, every

CASES = tuple(entries())

class ByName:
    def test(self): entries()

class ByModule:
    def test(self): registry.entries()

class ByConstant:
    def test(self): CASES

class ByBase(WalksThem): ...

class BySupport:
    def test(self): every()

class WithinTheTest:
    def test(self):
        from example_rule.registry import entries as found
        found()

class AsTheHostAlone:
    def setUp(self): self.enterContext(host_only())
    def test(self): entries()

class OfOtherThings:
    def test(self): own(), one("a"), report(), counted()
""",
}


class ComposedChoiceTests(SimpleTestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        for name, source in TREE.items():
            path = Path(root, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8")
        self.enterContext(override_settings(BASE_DIR=root))

    def test_a_class_is_held_however_it_names_a_registry(self):
        for name in ("ByName", "ByModule", "ByConstant", "ByBase", "BySupport", "WithinTheTest"):
            with self.subTest(name):
                self.assertTrue(composed.goes_over_a_registry(f"example_rule.tests.test_each.{name}"))

    def test_the_host_alone_and_what_no_extension_adds_to_are_left_to_the_test_job(self):
        for name in ("AsTheHostAlone", "OfOtherThings"):
            with self.subTest(name):
                self.assertFalse(composed.goes_over_a_registry(f"example_rule.tests.test_each.{name}"))

    def test_a_test_whose_source_is_not_here_is_held(self):
        self.assertTrue(composed.goes_over_a_registry("example_rule.tests.test_gone.AnyTests"))

    def test_a_run_says_how_many_it_holds_and_refuses_too_few_to_believe(self):
        walk, other = (
            type(name, (SimpleTestCase,), {"__module__": "example_rule.tests.test_each"})()
            for name in ("ByName", "OfOtherThings")
        )

        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(composed.beside_extensions([walk, other]), [walk])
        self.assertIn("1 of 2 host tests", said.getvalue())
        with self.assertRaisesMessage(RuntimeError, "0 of 1 host tests"):
            composed.beside_extensions([other])


class RegistriesTests(SimpleTestCase):
    def test_each_registry_an_extension_declares_into_is_read_as_one(self):
        for module, reader in (
            ("capabilities", "capability_registry"),
            ("resources", "resource_registry"),
            ("integrations", "held_graph"),
            ("findings.rules", "finding_rules"),
            ("domains", "all_domains"),
            ("routes", "routed"),
            ("sequences", "declared"),
            ("outbound_work", "declared_work"),
        ):
            with self.subTest(reader):
                self.assertTrue(composed.reads_a_registry(f"hq.platform.application.{module}.{reader}"))
