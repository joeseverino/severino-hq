"""What fast selects: every test that refers to a changed definition, every test that loads a change no name
carries, and every check that reads a changed file."""

import ast
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import grimp
from django.test import SimpleTestCase, tag

from tools.gate import chain, selection
from tools.gate.tests.base import fixture_git

PROBES = Path("hq/platform/core/tests/test_settings_env.py")


@tag("source")
class ReaderSelectionTests(SimpleTestCase):
    def test_editing_a_test_selects_it_and_any_test_that_imports_its_fixture(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(chain, "ROOT", Path(folder)):
            root = Path(folder)
            (root / "tests").mkdir()
            (root / "tests/__init__.py").touch()
            shared = Path("tests/test_example.py")
            other = Path("tests/test_other.py")
            (root / shared).write_text("def fixture(): return 2")
            (root / other).write_text("from tests.test_example import fixture\ndef test_other(): assert fixture()")

            with patch.object(selection.ran, "recorded", side_effect=AssertionError("isolated test read coverage")):
                labels, *_ = selection.selection([str(shared)], [], [shared], "HEAD")
                self.assertEqual(labels, ["tests.test_example"])

            with (
                patch.object(selection.ran, "recorded", return_value=selection.ran.Found(None, "none kept")),
                patch.object(selection, "at_base", return_value={str(shared): "def fixture(): return 1"}),
            ):
                labels, *_ = selection.selection([str(shared)], [], [shared, other], "HEAD")
                self.assertEqual(labels, ["tests.test_example", "tests.test_other"])

    def test_a_sheet_selects_its_reader_without_consulting_python_coverage(self):
        reader = Path("hq/platform/core/tests/test_part_sheets.py")
        with patch.object(selection.ran, "recorded", side_effect=AssertionError("CSS has no Python edits")):
            labels, *_ = selection.selection(["static/css/app/figures.css"], [], [reader, PROBES], "HEAD")
        self.assertEqual(labels, [selection.module_name(reader)])

    def test_a_file_selects_the_source_checks_whose_walk_reads_it(self):
        tests = Path("hq/platform/application/tests")
        primitives, docs = tests / "test_architecture_primitives.py", tests / "test_doc_paths.py"
        for changed, reader, read in (
            ("templates/example/new.html", primitives, True),
            ("docs/AI.md", docs, True),
            ("docs/AI.md", primitives, False),
        ):
            with self.subTest(changed, reader=reader.name):
                labels, *_ = selection.selection([changed], [], [tests / "source.py", reader], "HEAD")
                self.assertEqual(labels, [selection.module_name(reader)] * read)


# Modules across the apps and layers, the host and the SDK.
SAMPLE = (
    "hq.domains.control_plane.dns_lookup",
    "hq.domains.contacts.inbox",
    "hq.domains.receipts.validation",
    "hq.domains.expenses.models",
    "hq.platform.application.capabilities",
    "hq.platform.core.rules",
    "hq_sdk.ui",
)


@tag("source")
class LoadedImportTests(SimpleTestCase):
    def test_a_change_selects_every_test_module_that_loads_it(self):
        """The walk along the imports a module runs as it loads, which a change no name carries takes, goes all
        the way, as grimp reads them."""

        files = selection.python_files()
        tests = {selection.module_name(path) for path in files if selection.is_test(path)}
        paths = {selection.module_name(path): path for path in files}
        graph = grimp.build_graph("hq", "hq_sdk", "tests", "tools", cache_dir=None)
        for importer in graph.modules & paths.keys():
            lines = selection.load_lines(ast.parse((chain.ROOT / paths[importer]).read_text()))
            for imported in graph.find_modules_directly_imported_by(importer):
                details = graph.get_import_details(importer=importer, imported=imported)
                if not any(not d["is_lazy"] and d["line_number"] in lines for d in details):
                    graph.remove_import(importer=importer, imported=imported)
        for module in SAMPLE:
            with self.subTest(module=module):
                expected = graph.find_downstream_modules(module) & tests
                self.assertLessEqual(expected, selection.importing({module}, {}, files))


# A tree of its own that Django starts: settings naming a middleware and the URLconf, an app whose ready()
# imports its signals, a web entry that reads one lazy import as it loads and another only in a function, and a
# test that measures the start in a process of its own, importing nothing of it.
STARTED = {
    "example/__init__.py": "",
    "example/settings.py": 'ROOT_URLCONF = "example.urls"\nMIDDLEWARE = ["example.middleware.Gate"]\n',
    "example/middleware.py": "class Gate:\n    pass\n",
    "example/urls.py": "from example import views\n\nurlpatterns = [views.page]\n",
    "example/views.py": "def page(request):\n    return None\n",
    "example/apps.py": (
        "from django.apps import AppConfig\n\n\nclass ExampleConfig(AppConfig):\n"
        '    name = "example"\n\n    def ready(self):\n        from example import signals  # noqa: F401\n'
    ),
    "example/signals.py": "RECEIVERS = []\n",
    "example/models.py": "",
    "example/asgi.py": (
        "lazy from django.core.asgi import get_asgi_application\n\nlazy from example import compression\nlazy from example import console\n\n"
        "application = compression.Compressed(get_asgi_application())\n\n\ndef debug():\n    return console.open()\n"
    ),
    "example/compression.py": "class Compressed:\n    pass\n",
    "example/console.py": "def open():\n    return None\n",
    "example/tests/__init__.py": "",
    "example/tests/test_startup.py": (
        'from django.test import SimpleTestCase, tag\n\n\n@tag("startup")\nclass StartupTests(SimpleTestCase):\n    pass\n'
    ),
}


class StartupSelectionTests(SimpleTestCase):
    def test_a_change_to_what_starting_loads_selects_the_tests_that_measure_a_start(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(chain, "ROOT", Path(folder)):
            root = Path(folder)
            for path, text in STARTED.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(text)
            files = [Path(path) for path in STARTED]
            with (
                patch.object(sys, "path", [folder, *sys.path]),
                patch.object(selection.ran, "recorded", return_value=selection.ran.Found(None, "none kept")),
                patch.object(selection, "at_base", return_value={}),
            ):
                for changed, measured in (
                    ("example/apps.py", True),
                    ("example/signals.py", True),
                    ("example/models.py", True),
                    ("example/settings.py", True),
                    ("example/middleware.py", True),
                    ("example/compression.py", True),
                    ("example/views.py", False),
                    ("example/urls.py", False),
                    ("example/console.py", False),
                ):
                    with self.subTest(changed):
                        labels, *_ = selection.selection([changed], [], files, "base")
                        self.assertEqual("example.tests.test_startup" in labels, measured)


# A tree of its own whose URL module renames a route: a helper a test imports reverses the old name, as do a
# browser gate's test and a template a view draws for a route of another URL module, which a test drives.
ROUTED = {
    "example/__init__.py": "",
    "example/settings.py": 'ROOT_URLCONF = "example.urls"\n',
    "example/views.py": ('class Approval:\n    pass\n\n\nclass Devices:\n    template_name = "example/devices.html"\n'),
    "example/urls.py": (
        "from django.urls import path\n\nfrom example import views\n\n"
        'urlpatterns = [path("devices/approval/", views.Approval, name="device")]\n'
    ),
    "example/pages.py": (
        "from django.urls import path\n\nfrom example import views\n\n"
        'urlpatterns = [path("devices/", views.Devices, name="devices")]\n'
    ),
    "example/templates/example/devices.html": '<form action="{% url "device" %}"></form>\n',
    "example/demo/__init__.py": "",
    "example/demo/first_glance.py": (
        'from django.urls import reverse\n\n\ndef settle():\n    return reverse("device")\n'
    ),
    "example/demo/tests/__init__.py": "",
    "example/demo/tests/test_settle.py": (
        "from django.test import TestCase\n\nfrom example.demo import first_glance\n\n\n"
        "class SettleTests(TestCase):\n    def test_settle(self):\n        first_glance.settle()\n"
    ),
    "example/browser/__init__.py": "",
    "example/browser/gate.py": "from django.test import SimpleTestCase\n\n\nclass BrowserGate(SimpleTestCase):\n    pass\n",
    "example/browser/agent_devices.py": (
        "from django.urls import reverse\n\nfrom example.browser.gate import BrowserGate\n\n\n"
        'class DeviceTests(BrowserGate):\n    def test_press(self):\n        reverse("device")\n'
    ),
    "example/tests/__init__.py": "",
    "example/tests/test_devices.py": (
        "from django.test import SimpleTestCase\nfrom django.urls import reverse\n\n\n"
        'class DevicesTests(SimpleTestCase):\n    def test_page(self):\n        reverse("devices")\n'
    ),
}


class RouteNameSelectionTests(SimpleTestCase):
    def test_a_renamed_route_selects_what_still_reverses_its_old_name(self):
        """Its callers run the tests that load them: one that imports a helper that reverses it, and the test
        of the page whose template reverses it. A browser gate's test is reached, and left to its gate."""

        with tempfile.TemporaryDirectory() as folder, patch.object(chain, "ROOT", Path(folder)):
            root = Path(folder)
            for path, text in ROUTED.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(text)
            git = fixture_git(root)
            git("init", "--quiet")
            git("add", ".")
            git("commit", "--quiet", "-m", "base")
            urls = root / "example/urls.py"
            urls.write_text(urls.read_text().replace('name="device"', 'name="device_approval"'))
            files = [Path(path) for path in ROUTED if path.endswith(".py")]
            with (
                patch.object(sys, "path", [folder, *sys.path]),
                patch.object(selection.ran, "recorded", return_value=selection.ran.Found(None, "none kept")),
            ):
                reached, *_ = selection.affected(["example/urls.py"], [], files, "HEAD")
                labels, *_ = selection.selection(["example/urls.py"], [], files, "HEAD")

        self.assertLessEqual({"example.demo.first_glance", "example.browser.agent_devices"}, reached)
        self.assertLessEqual({"example.demo.tests.test_settle", "example.tests.test_devices"}, set(labels))
        self.assertNotIn("example.browser.agent_devices", labels)


# A tree of its own: a constant two definitions read, one of them through a page a test drives, the other
# through a registry another test reads, and a test that patches one by its dotted name.
NAMED = {
    "example/limits.py": "LIMIT = 4\nOTHER = 1\n\n\ndef recent(rows):\n    return rows[:LIMIT]\n\n\ndef unread():\n    return OTHER\n",
    "example/page.py": "from example import limits\n\n\nclass Page:\n    def get(self):\n        return limits.recent([])\n",
    "example/registry.py": "from example.limits import unread\n\nCOUNTS = (unread,)\n",
    "example/urls.py": "from example.page import Page\n\nurlpatterns = [Page]\n",
    "example/tests/test_page.py": "from example.page import Page\n\n\nclass PageTests:\n    page = Page\n",
    "example/tests/test_registry.py": "from example import registry\n\n\nclass CountTests:\n    counts = registry.COUNTS\n",
    "example/tests/test_patch.py": 'class PatchTests:\n    target = "example.limits.recent"\n',
}
TESTS = {"example.tests.test_page", "example.tests.test_registry", "example.tests.test_patch"}


def named_reach(tree: dict[str, str], edits: dict[str, str], recorded: dict[str, frozenset[str]] | None = None):
    from tools.gate.names import changes, name_reach, outline

    modules = frozenset(selection.module_name(Path(path)) for path in tree)
    every = {
        selection.module_name(Path(p)): outline(ast.parse(edits.get(p, t)), Path(p), modules) for p, t in tree.items()
    }
    seeds = {selection.module_name(Path(p)): changes(tree[p], text) for p, text in edits.items()}
    return name_reach(seeds, every, TESTS | {"example.urls"}, recorded)


# Every module of the tree but the tests, as a record of what each test ran holds them, with no body run as
# the suite started.
RECORDED = dict.fromkeys(("example.limits", "example.page", "example.registry", "example.urls"), frozenset[str]())


class NameReachTests(SimpleTestCase):
    def test_an_edited_definition_reaches_the_tests_that_refer_to_it_and_no_other_loader(self):
        edited = NAMED["example/limits.py"].replace("LIMIT = 4", "LIMIT = 5")
        found = named_reach(NAMED, {"example/limits.py": edited})

        self.assertEqual(found.names.keys() & TESTS, {"example.tests.test_page", "example.tests.test_patch"})
        self.assertIn("Page", found.names["example.page"])
        self.assertEqual(found.dynamic, set())

    def test_a_comment_or_a_docstring_reaches_nothing(self):
        edited = '"""Limits."""\n# How many.\n' + NAMED["example/limits.py"]
        found = named_reach(NAMED, {"example/limits.py": edited}, RECORDED)

        self.assertEqual((found.names, found.ran, found.dynamic), ({}, {}, set()))

    def test_what_a_name_cannot_carry_reaches_every_module_that_loads_it(self):
        """A bare statement, a definition a decorator of this tree takes or one nothing refers to."""

        base = NAMED["example/limits.py"]
        for edit in (
            base + "\nprint(LIMIT)\n",
            base.replace("def recent", "@unread\ndef recent"),
            base + "\n\ndef unused():\n    return LIMIT\n",
        ):
            with self.subTest(edit=edit.splitlines()[-1]):
                found = named_reach(NAMED, {"example/limits.py": edit.replace("LIMIT = 4", "LIMIT = 5")})
                self.assertEqual(found.dynamic, {"example.limits"})

    def test_a_check_the_module_makes_as_it_loads_reaches_it_as_a_check_alone(self):
        """Any one module that loads it shows the check's failure, so it reaches none of the rest."""

        checked = (
            NAMED["example/limits.py"] + "\nif bad := [n for n in (LIMIT,) if n < 0]:\n    raise ValueError(bad)\n"
        )
        tree = NAMED | {"example/limits.py": checked}
        for edit in (checked.replace("LIMIT = 4", "LIMIT = 5"), checked.replace("n < 0", "n < 1")):
            with self.subTest(edit=edit):
                found = named_reach(tree, {"example/limits.py": edit})
                self.assertEqual((found.dynamic, found.checked), (set(), {"example.limits"}))


class RecordedReachTests(SimpleTestCase):
    """A body the record holds reaches the tests that ran it, and through no definition that refers to it."""

    def test_an_edited_body_reaches_the_tests_that_ran_it_and_none_that_refer_to_it(self):
        edited = NAMED["example/limits.py"].replace("return rows[:LIMIT]", "return rows[LIMIT:]")
        found = named_reach(NAMED, {"example/limits.py": edited}, RECORDED)

        self.assertEqual((found.names, found.ran), ({}, {"example.limits": {"recent"}}))
        # Read from the source alone, it reaches every test that refers to the page.
        self.assertIn("example.tests.test_page", named_reach(NAMED, {"example/limits.py": edited}).names)

    def test_a_constant_reaches_the_bodies_that_read_it(self):
        edited = NAMED["example/limits.py"].replace("LIMIT = 4", "LIMIT = 5")
        found = named_reach(NAMED, {"example/limits.py": edited}, RECORDED)

        self.assertEqual(found.ran, {"example.limits": {"recent"}})
        self.assertNotIn("example.tests.test_page", found.names)

    def test_a_body_a_module_runs_as_it_loads_or_a_cache_keeps_reaches_what_reads_its_answer(self):
        tree = NAMED | {"example/registry.py": "from example.limits import unread\n\nCOUNTS = (unread(),)\n"}
        cached = NAMED["example/limits.py"].replace("def unread", "@functools.cache\ndef unread")
        for name, base in (("called as it loads", tree), ("cached", NAMED | {"example/limits.py": cached})):
            with self.subTest(name):
                edited = base["example/limits.py"].replace("return OTHER", "return OTHER + 1")
                found = named_reach(base, {"example/limits.py": edited}, RECORDED)
                self.assertIn("example.tests.test_registry", found.names)

    def test_a_body_that_ran_as_the_suite_started_reaches_what_kept_its_answer_and_no_other_reader(self):
        edited = NAMED["example/limits.py"].replace("return OTHER", "return OTHER + 1")
        started = RECORDED | {"example.limits": frozenset({"unread"})}
        kept = NAMED | {
            "example/registry.py": NAMED["example/registry.py"] + "TOTALS = tuple(count() for count in COUNTS)\n",
            "example/tests/test_registry.py": NAMED["example/tests/test_registry.py"].replace("COUNTS", "TOTALS"),
        }
        for name, tree, reached in (("kept as its module loads", kept, True), ("only held", NAMED, False)):
            with self.subTest(name):
                found = named_reach(tree, {"example/limits.py": edited}, started)
                self.assertEqual("example.tests.test_registry" in found.names, reached)
                self.assertEqual(found.ran, {"example.limits": {"unread"}})

    def test_a_body_a_lambda_calls_reaches_no_statement_that_holds_the_lambda(self):
        """A lambda's body runs as it is called, so the tests that ran it ran what it calls."""

        tree = NAMED | {"example/registry.py": "from example.limits import unread\n\nCOUNTS = (lambda: unread(),)\n"}
        edited = NAMED["example/limits.py"].replace("return OTHER", "return OTHER + 1")
        found = named_reach(tree, {"example/limits.py": edited}, RECORDED)

        self.assertEqual((found.names, found.ran), ({}, {"example.limits": {"unread"}}))

    def test_a_body_a_registry_only_holds_reaches_no_reader_of_the_registry(self):
        edited = NAMED["example/limits.py"].replace("return OTHER", "return OTHER + 1")
        found = named_reach(NAMED, {"example/limits.py": edited}, RECORDED)

        self.assertEqual((found.names, found.ran), ({}, {"example.limits": {"unread"}}))

    def test_a_type_a_signature_names_reaches_only_a_function_a_decorator_of_this_tree_takes(self):
        limits = NAMED["example/limits.py"] + "\n\nclass Shape:\n    size = 1\n"
        page = "from example.limits import Shape, unread\n\n\n{}def show(shape: Shape) -> int:\n    return 1\n"
        edited = limits.replace("size = 1", "size = 2")
        for decorator, reached in (("", False), ("@unread\n", True)):
            with self.subTest(decorator=decorator):
                tree = NAMED | {"example/limits.py": limits, "example/page.py": page.format(decorator)}
                found = named_reach(tree, {"example/limits.py": edited}, RECORDED)
                self.assertEqual("show" in found.names.get("example.page", set()), reached)

    def test_an_added_method_reaches_the_tests_that_ran_its_class(self):
        edited = NAMED["example/page.py"] + "\n    def post(self):\n        return 1\n"
        found = named_reach(NAMED, {"example/page.py": edited}, RECORDED)

        self.assertIn("Page.get", found.ran["example.page"])
        self.assertEqual(found.dynamic, set())

    def test_a_decorator_from_outside_the_tree_or_a_dataclass_transform_leaves_a_class_to_its_names(self):
        from tools.gate.names import outline

        modules = frozenset({"example.rows", "example.shapes"})
        for decorator, transforms, decorated in (
            ("dataclass", frozenset(), False),
            ("shaped", frozenset({("example.shapes", "shaped")}), False),
            ("shaped", frozenset(), True),
        ):
            text = f"from dataclasses import dataclass\nfrom example.shapes import shaped\n\n\n@{decorator}\nclass Row:\n    size: int = 1\n"
            statements = outline(ast.parse(text), Path("example/rows.py"), modules, transforms)
            self.assertEqual(statements[-1].decorated, decorated)

    def test_the_record_answers_with_the_tests_and_the_start_that_ran_a_line_of_a_body(self):
        with tempfile.TemporaryDirectory() as folder:
            record = kept_record(Path(folder), {"": {"example/limits.py": {10}}, **RAN})

        self.assertEqual(record.tests, {"example.tests.test_page", "example.tests.test_registry"})
        self.assertEqual(record.ran({"example.limits": {"recent"}}), {"example.tests.test_page"})
        self.assertEqual(record.started["example.limits"], {"unread"})


# What each test ran on the record's tree (NAMED), by file and line: the page's test ran ``recent`` through
# ``Page.get``, the registry's ran ``unread``.
RAN = {
    "example.tests.test_page": {"example/limits.py": {6}, "example/page.py": {6}},
    "example.tests.test_registry": {"example/limits.py": {10}},
}


def kept_record(folder: Path, ran: dict[str, dict[str, set[int]]], tree: dict[str, str] = NAMED):
    """The record of a coverage run of ``tree`` that ran ``ran`` (test -> file -> lines), as CI keeps it."""

    from coverage import CoverageData

    from tools.gate.ran import Record, recorded_from

    folder.mkdir(exist_ok=True)
    data = CoverageData(str(folder / "data"))
    for test, lines in ran.items():
        data.set_context(test)
        data.add_lines(lines)
    data.write()
    (folder / "record.json").write_text(json.dumps(recorded_from(data, tree)))
    return Record(folder / "record.json")


# A tree of its own with a page two test modules draw: one that is nothing but a walk of the estate, and one with a
# walk beside a test of the page.
WALKED = {
    "example/__init__.py": "",
    "example/estate.py": "ROWS = [1]\n",
    "example/page.py": "def shown():\n    return 1\n\n\ndef folded():\n    return 2\n",
    "example/tests/__init__.py": "",
    "example/tests/test_estate.py": (
        "from django.test import TestCase, tag\n\nfrom example import estate, page\n\n\n"
        '@tag("walk")\nclass EveryPageTests(TestCase):\n'
        "    def test_every_page(self):\n        page.shown(), page.folded(), estate.ROWS\n"
    ),
    "example/tests/test_drawn.py": (
        "from django.test import TestCase, tag\n\nfrom example import page\n\n\n"
        "class PageTests(TestCase):\n    def test_shown(self):\n        page.shown()\n\n"
        '    @tag("walk")\n    def test_every_order(self):\n        page.shown()\n'
    ),
}
WALK_RAN = {
    "example.tests.test_estate": {"example/page.py": {2, 6}},
    "example.tests.test_drawn": {"example/page.py": {2}},
}


class WalkSelectionTests(SimpleTestCase):
    def test_a_walk_runs_only_for_a_change_it_alone_holds(self):
        """Its own module, the one it is named for, or a body no other test ran; the rest is CI's, and said."""

        estate, page = "example.tests.test_estate", "example.tests.test_drawn"
        shown, folded = "return 1", "return 2"
        for path, old, new, labels, walks, left in (
            ("example/page.py", shown, "return 3", [page], [], [page, estate]),
            ("example/page.py", folded, "return 3", [estate], [estate], []),
            ("example/estate.py", "[1]", "[2]", [estate], [estate], []),
            ("example/tests/test_drawn.py", "test_shown", "test_again", [page], [page], []),
        ):
            with (
                self.subTest(path=path, old=old),
                tempfile.TemporaryDirectory() as folder,
                patch.object(chain, "ROOT", Path(folder)),
                patch.object(sys, "path", [folder, *sys.path]),
            ):
                root = Path(folder)
                for each, text in (WALKED | {path: WALKED[path].replace(old, new)}).items():
                    (root / each).parent.mkdir(parents=True, exist_ok=True)
                    (root / each).write_text(text)
                kept = selection.ran.Found(kept_record(root / "record", WALK_RAN, WALKED), "kept")
                with (
                    patch.object(selection.ran, "recorded", return_value=kept),
                    patch.object(selection, "at_base", return_value={path: WALKED[path]}),
                ):
                    found = selection.selection([path], [], [Path(each) for each in WALKED], "base")

                self.assertEqual((found.labels, found.walks, found.left), (labels, walks, left))


@tag("source")
class WalkTagTests(SimpleTestCase):
    def test_the_runner_leaves_out_of_each_module_what_selection_says_is_a_walk(self):
        """A module selection leaves whole to CI holds no other test, and one it keeps runs some."""

        from hq.platform.core.test_runner import SeverinoTestRunner

        found = selection.walks(selection.python_files())
        self.assertTrue(found)
        for module, whole in found.items():
            with self.subTest(module):
                kept = SeverinoTestRunner(walks="", verbosity=0).build_suite([module]).countTestCases()
                every = SeverinoTestRunner(verbosity=0).build_suite([module]).countTestCases()
                self.assertEqual(kept == 0, whole)
                self.assertLess(kept, every)


class StaleRecordTests(SimpleTestCase):
    """A record made on another tree answers for every test whose bodies are as they ran."""

    def test_a_test_that_ran_a_body_changed_since_the_record_takes_the_reach_read_from_the_source(self):
        page = NAMED["example/page.py"]
        # The edit is to unread, which the page's test never ran on the record's tree.
        calls = page.replace("recent([])", "recent([limits.unread()])")
        for name, since, reached in (
            ("what it ran calls the edit as it did", page, set()),
            ("a body it ran calls the edit now", calls, {"page"}),
            ("a body it ran is gone for one that calls the edit", calls.replace("def get", "def head"), {"page"}),
        ):
            with (
                self.subTest(name),
                tempfile.TemporaryDirectory() as folder,
                patch.object(chain, "ROOT", Path(folder)),
            ):
                root = Path(folder)
                limits = NAMED["example/limits.py"]
                now = NAMED | {
                    "example/limits.py": limits.replace("return OTHER", "return OTHER + 1"),
                    "example/page.py": since,
                    "example/__init__.py": "",
                    "example/tests/__init__.py": "",
                }
                for path, text in now.items():
                    (root / path).parent.mkdir(parents=True, exist_ok=True)
                    (root / path).write_text(text)
                # The base passed with the page as it is now; only the edit to limits is the change.
                base = {"example/limits.py": limits, "example/page.py": since}
                with (
                    patch.object(
                        selection.ran,
                        "recorded",
                        return_value=selection.ran.Found(kept_record(root / "record", RAN), "kept"),
                    ),
                    patch.object(
                        selection, "at_base", side_effect=lambda ref, paths, base=base: {p: base[p] for p in paths}
                    ),
                ):
                    files = [Path(path) for path in now]
                    names, *_ = selection.reached({"example.limits"}, ["example/limits.py"], [], files, "base", set())

                expected = {"example.tests.test_registry"} | {f"example.tests.test_{test}" for test in reached}
                self.assertEqual(names.keys() & TESTS, expected)

    def test_a_docstring_written_into_a_body_since_the_record_leaves_the_tests_that_ran_it_described(self):
        from tools.gate.names import outline

        page = NAMED["example/page.py"].replace("def get(self):\n", 'def get(self):\n        """The page."""\n')
        modules = frozenset(selection.module_name(Path(path)) for path in NAMED)
        now = {
            selection.module_name(Path(p)): outline(ast.parse(page if p == "example/page.py" else t), Path(p), modules)
            for p, t in NAMED.items()
        }
        with tempfile.TemporaryDirectory() as folder:
            record = kept_record(Path(folder), RAN)

        self.assertEqual(record.changed(now), set())
