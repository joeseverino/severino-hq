"""lint:sdk-breaking fails a break of hq_sdk's shape that PLUGIN_API_VERSION does not move with, and
names what broke; an addition, or a break the version moves with, passes."""

import tempfile
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from tools.gate.tests.base import fixture_git

PLUGINS = "hq/platform/application/plugins.py"
SHAPES = """\
import datetime
from dataclasses import dataclass
from typing import Optional, dataclass_transform


@dataclass_transform(frozen_default=True)
def display(cls):
    return dataclass(frozen=True)(cls)


@display
class Card:
    title: str = ""
    detail: str = ""


class Panel:
    @property
    def label(self) -> str: ...

    @property
    def card(self) -> Card: ...


def lookup(name: str, *, limit: int = 10) -> str:
    return name


def when() -> datetime.datetime: ...


def maybe() -> Optional[int] | str: ...
"""
SDK = """\
from hq.platform.application.shapes import Card, Panel, lookup, maybe, when

__all__ = ["Card", "Panel", "lookup", "maybe", "when"]
"""


class VerdictTests(SimpleTestCase):
    """Griffe judges a planted host and SDK in a fixture repository, as the gate runs it on the real one."""

    def judge(
        self,
        *,
        shapes: str = SHAPES,
        sdk: str = SDK,
        version: int = 1,
        stacked_on: int | None = None,
        trunk: str = "main",
        released: str = "",
        added: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        """The gate's verdict on the change, against a base on ``trunk``, or with ``stacked_on``
        against a branch off it whose one commit already moved the version to it, with the host
        modules ``added`` beside them, and main moved on to version 2 with ``released`` as its shapes."""

        from tools import sdk_breaking

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = {
            "hq/__init__.py": "",
            "hq/platform/__init__.py": "",
            "hq/platform/application/__init__.py": "",
            PLUGINS: "PLUGIN_API_VERSION = 1\n",
            "hq/platform/application/shapes.py": SHAPES,
            "hq_sdk/__init__.py": "",
            "hq_sdk/example.py": SDK,
        }
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        git = fixture_git(root)
        git("init", "-q", "-b", trunk)
        git("add", ".")
        git("commit", "-q", "-m", "base")
        if stacked_on is not None:
            git("switch", "-q", "-c", "stack")
            (root / PLUGINS).write_text(f"PLUGIN_API_VERSION = {stacked_on}\n")
            git("commit", "-q", "-am", "an earlier change of the release")
        base = git("rev-parse", "HEAD")
        if released:
            git("switch", "-q", "-c", "landed", trunk)
            (root / "hq/platform/application/shapes.py").write_text(released)
            (root / PLUGINS).write_text("PLUGIN_API_VERSION = 2\n")
            git("commit", "-q", "-am", "a release")
            git("branch", "-f", trunk, "landed")
            git("switch", "-q", "--detach", base)
        (root / "hq/platform/application/shapes.py").write_text(shapes)
        (root / "hq_sdk/example.py").write_text(sdk)
        (root / PLUGINS).write_text(f"PLUGIN_API_VERSION = {version}\n")
        for name, text in (added or {}).items():
            (root / name).write_text(text)
        said = StringIO()
        with (
            patch.object(sdk_breaking, "ROOT", root),
            patch.object(sdk_breaking, "merge_base", return_value=base),
            redirect_stdout(said),
            redirect_stderr(said),
        ):
            code = sdk_breaking.main([])
        return code, said.getvalue()

    def test_a_break_without_the_version_fails_and_names_what_broke(self):
        code, said = self.judge(shapes=SHAPES.replace(", *, limit: int = 10", ""))

        self.assertEqual(code, 1)
        self.assertIn("lookup(limit)", said)
        self.assertIn("Parameter was removed", said)

    def test_the_same_break_with_the_version_moved_passes(self):
        code, said = self.judge(shapes=SHAPES.replace(", *, limit: int = 10", ""), version=2)

        self.assertEqual(code, 0)
        self.assertIn("lookup(limit)", said)

    def test_a_break_on_a_branch_whose_base_moved_the_version_passes(self):
        """A branch stacked on one that already moved the version lands with it as one release, so
        that move admits a break the later change makes."""

        code, said = self.judge(shapes=SHAPES.replace(", *, limit: int = 10", ""), version=2, stacked_on=2)

        self.assertEqual(code, 0, said)
        self.assertIn("lookup(limit)", said)

    def test_a_second_move_on_one_branch_fails(self):
        """A release moves the version once, to main's next, whatever its changes break."""

        code, said = self.judge(shapes=SHAPES.replace(", *, limit: int = 10", ""), version=3, stacked_on=2)

        self.assertEqual(code, 1)
        self.assertIn("already moved", said)

    def test_a_second_move_into_main_fails(self):
        """A pull request into main is checked out as its merge commit alone, with no main to read
        the released version from, and its base is main's tip."""

        code, said = self.judge(version=3, trunk="pull")

        self.assertEqual(code, 1)
        self.assertIn("already moved", said)

    def test_a_version_main_already_released_admits_no_new_break(self):
        """A branch that left main before a release moved the version is judged by main's tip: the
        release's own break passes at its version, and one past it asks for the next."""

        landed = SHAPES.replace(", *, limit: int = 10", "")
        further = landed.replace("def when() -> datetime.datetime", "def when() -> str")
        self.assertEqual(self.judge(shapes=landed, released=landed, version=2)[0], 0)
        code, said = self.judge(shapes=further, released=landed, version=2)
        self.assertEqual(code, 1)
        self.assertIn("when: Return types", said)
        self.assertNotIn("lookup(limit)", said)
        self.assertIn("PLUGIN_API_VERSION to 3", said)
        self.assertEqual(self.judge(shapes=further, released=landed, version=3)[0], 0)

    def test_an_addition_passes(self):
        added = SHAPES.replace("limit: int = 10", "limit: int = 10, page: int = 1") + "\n\ndef more() -> None: ...\n"
        code, said = self.judge(
            shapes=added, sdk=SDK.replace('"when"]', '"when", "more"]').replace("when\n", "when, more\n")
        )

        self.assertEqual(code, 0, said)

    def test_a_changed_return_type_without_the_version_fails(self):
        """A caller typed against the old return breaks under mypy, as it would on a removed name."""

        code, said = self.judge(shapes=SHAPES.replace(") -> str:", ") -> list[str]:"))

        self.assertEqual(code, 1)
        self.assertIn("lookup: Return types are incompatible", said)

    def test_a_display_constructor_is_compared(self):
        """A class made by a dataclass_transform decorator gets its constructor compared, so
        reordering its fields breaks a positional call."""

        reordered = SHAPES.replace(
            '    title: str = ""\n    detail: str = ""\n', '    detail: str = ""\n    title: str = ""\n'
        )
        code, said = self.judge(shapes=reordered)

        self.assertEqual(code, 1)
        self.assertIn("Card.__init__(title)", said)

    def test_a_changed_parameter_or_property_type_without_the_version_fails(self):
        changed = SHAPES.replace("lookup(name: str", "lookup(name: bytes").replace(
            "def label(self) -> str", "def label(self) -> int"
        )
        code, said = self.judge(shapes=changed)

        self.assertEqual(code, 1)
        self.assertIn("lookup(name)", said)
        self.assertIn("Panel.label", said)

    def test_a_type_spelled_another_way_passes(self):
        """An imported name against its dotted module path, ``Optional[X]`` within a union against
        ``X | None``, and a class the SDK exports moved to another host module behind the same
        export, read as the same type."""

        card = SHAPES[SHAPES.index("@dataclass_transform") : SHAPES.index("class Panel")]
        respelled = (
            SHAPES.replace("import datetime\n", "from datetime import datetime\n")
            .replace("-> datetime.datetime", "-> datetime")
            .replace("Optional[int] | str", "int | None | str")
            .replace(card, "from hq.platform.application.cards import Card\n\n\n")
        )
        moved = "from dataclasses import dataclass\nfrom typing import dataclass_transform\n\n\n" + card
        code, said = self.judge(
            shapes=respelled,
            sdk=SDK.replace("shapes import Card, ", "cards import Card\nfrom hq.platform.application.shapes import "),
            added={"hq/platform/application/cards.py": moved},
        )

        self.assertEqual(code, 0, said)
