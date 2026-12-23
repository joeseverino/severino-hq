"""A sheet's rules style shared parts, never a part only one page draws.

A part one page alone draws is a job a shared primitive should do: its rules
are a page styled by hand, which the next page needing the same job copies.
So every rule that names a part's class is that of a part drawn in more than
one place. A part that is one
page's own drawing, a job no other page has, says so (``drawing_of``), and is
held to it: that page is the one place it is drawn.

A part is placed where the source can draw it, read from the templates and
views, never from a render (``tools.look.reach``), which places only what one
catalog entry or seed's data happens to draw.
"""

import re
from collections import defaultdict
from pathlib import Path

from django.test import SimpleTestCase, tag

from hq.platform.application.pieces import Partial
from hq.platform.core import included_parts
from hq.platform.core.template_contract import parts
from hq.platform.core.template_parts import Part
from hq.platform.core.template_source import Source
from hq.platform.core.templatetags import section_tags
from hq.platform.core.tests.css_blocks import blocks_of, named

ROOT = Path(__file__).resolve().parents[4]
TEMPLATES = ROOT / "templates"
# Modules that declare, list or check the parts, which name a partial without drawing a page.
_DECLARING = (
    "hq/platform/application/pieces.py",
    "hq/platform/core/hand_drawn.py",
    "hq/platform/core/included_actions.py",
    "hq/platform/core/included_parts.py",
    "hq/platform/core/included_queue.py",
    "hq/platform/core/template_contract.py",
    "hq/platform/core/template_engine.py",
    "hq/platform/core/part_examples/",
    "hq/platform/core/templatetags/",
)
# What several pages draw through (cells they share, the drawer of their
# sections), whose places are the modules that import what it draws.
_SHARED = {
    "hq/domains/control_plane/cells.py": re.compile(r"\bcells import\b"),
    "hq/platform/core/templatetags/section_tags.py": re.compile(r"\bpage_body import\b"),
    "hq/platform/application/page_drawings.py": re.compile(r"\bpage_drawings import\b"),
}
_EXTENDS = re.compile(r"\{%\s*extends\b.*?%\}", re.DOTALL)
# What a frame draws, which every page extends, reaches every page, as does
# what Django's form renderer draws for every form.
_EVERY = "every page"
_RENDERED = "django/forms/"


def _read(folder: Path, pattern: str, within: Path = ROOT) -> dict[str, str]:
    return {
        path.relative_to(within).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(folder.rglob(pattern))
        if "tests" not in path.parts and "migrations" not in path.parts
    }


def _references(files: dict[str, str], pattern: str) -> dict[str, set[str]]:
    """The files that draw each reference. Scan each file once per spelling, independent of the part count."""

    mentions: dict[str, set[str]] = defaultdict(set)
    reference = re.compile(pattern)
    for name, text in files.items():
        for match in reference.findall(text):
            mentions[match].add(name)
    return mentions


# Look ahead from each quote so adjacent strings and nested quotes can each name a partial.
_QUOTED = r"""(?=["']([^"'#\n]+\.html)(?:#[\w-]+)?["'])"""


def one_place_rules() -> list[str]:
    """Each rule of a part only one place draws, and each part that says it is
    a page's own drawing where that page is not its one place."""

    every = parts()
    templates = _read(TEMPLATES, "*.html", TEMPLATES)
    included = {name: _EXTENDS.sub("", Source(text).text) for name, text in templates.items()}
    modules = {name: text for folder in ("hq", "hq_sdk") for name, text in _read(ROOT / folder, "*.py").items()}
    owner = {name: part for part in every for name in part.files()}
    # A module draws a part by its name too, as a cell's piece (`tables.Piece`).
    imported = {id(value): name for name, value in vars(included_parts).items() if isinstance(value, Part)}
    # A page's body is made of the parts its sections draw, and any table's cell may be a line, so each stands on any page.
    bodies = {"cell_line"} | {
        value.name for word in vars(section_tags) if isinstance(value := getattr(section_tags, word), Part)
    }
    includes = _references(included, _QUOTED)
    tags = _references(included, r"\{%\s*([\w-]+)")
    views = {name: text for name, text in modules.items() if name in _SHARED or not name.startswith(_DECLARING)}
    renders = _references(views, _QUOTED)
    pieces = _references(views, r"\bPartial\.(\w+)")
    imports = _references(views, r"from hq\.platform\.core\.included_\w+ import ([^\n]*)")
    by_part: dict[str, set[str]] = defaultdict(set)
    for names, users in imports.items():
        for word in re.findall(r"\w+", names):
            by_part[word].update(users)
    by_file: dict[str, set[str]] = defaultdict(set)
    for piece in Partial:
        by_file[piece.partition("#")[0]].update(pieces[piece.name])
    sharing = {key: {m for m, text in modules.items() if pattern.search(text)} for key, pattern in _SHARED.items()}
    seen: dict[str, set[str]] = {}

    def places(name: str) -> set[str]:
        """Each page template and view module that draws ``name``, through
        every part and partial between: a page is its own place, and a partial
        a view draws alone, as a fragment, is placed by the view's module."""

        if name in seen:
            return seen[name]
        seen[name] = set()
        part = owner.get(name)
        if name in {"base.html", "page.html"} or name.startswith(_RENDERED):
            seen[name] = {_EVERY}
        elif not part and not Path(name).name.startswith("_"):
            seen[name] = {name}
        else:
            own = set(part.files()) if part else {name}
            partial = part.partial.partition("#")[0] if part else name
            found = includes[partial] - own
            if part and part.name:
                found |= tags[part.name] - own
            drawing = renders[partial].union(*(by_file[file] for file in own))
            if part and id(part) in imported:
                drawing |= by_part[imported[id(part)]]
            for shares in drawing & sharing.keys():
                drawing.remove(shares)
                drawing |= sharing[shares]
            seen[name] = drawing.union(*(places(other) for other in found))
        return seen[name]

    classes: dict[str, str] = {}
    shared: set[str] = set()
    faults = []
    for part in every:
        name = part.name or part.partial
        reached = set().union(*(places(file) for file in part.files())) if part.partial else {_EVERY}
        if part.drawing_of and reached != {part.drawing_of}:
            faults.append(f"{name} is {part.drawing_of}'s own drawing, but is drawn by {', '.join(sorted(reached))}")
        if part.name in bodies or len(reached) > 1 or _EVERY in reached or part.drawing_of:
            shared |= part.owned()
            continue
        label = f"{name} (drawn by {', '.join(sorted(reached)) or 'nothing'})"
        classes |= {word: label for word in part.owned() if not word.endswith("*")}
    for path, text in _read(ROOT / "static" / "css", "*.css").items():
        for block in blocks_of(text):
            names = set(named(block.prelude))
            if (
                block.style
                and names.isdisjoint(shared)
                and (hit := sorted({classes[n] for n in names & classes.keys()}))
            ):
                faults.append(f"{path}:{block.line}  {', '.join(hit)}: {block.prelude}")
    return faults


@tag("source")
class PartSheetTests(SimpleTestCase):
    def test_a_rule_styles_a_shared_part_never_one_only_one_page_draws(self):
        faults = one_place_rules()

        self.assertFalse(
            faults,
            "A part only one page draws has rules of its own. Draw it with the shared part that does its job, "
            "grow that part an option, or draw the part in a second place, its rules then the shared part's:\n"
            + "\n".join(faults),
        )
