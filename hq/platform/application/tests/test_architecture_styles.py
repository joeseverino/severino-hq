"""The style bundle as the contract extensions render against."""

import inspect
import re
from unittest import mock

from django.test import SimpleTestCase, tag

from hq.platform.core.stylesheets import STATIC, sheet_paths, stylesheet
from hq.platform.core.template_classes import CLASSES, class_words
from hq.platform.core.template_contract import parts
from hq.platform.core.tests.css_blocks import blocks_of, named, written

from .drawn_names import drawn_names
from .source import template_files

_TABLE_PARTS = frozenset({"table", "thead", "tbody", "tfoot", "tr", "td", "th"})
_BOXES = frozenset({"block", "flex", "grid", "inline-flex", "inline-grid"})


def _table_part_classes() -> set[str]:
    """Every class the templates put on a table part."""

    cell_classes: set[str] = set()
    for _name, template in template_files():
        for attrs in re.findall(
            r"<(?:table|thead|tbody|tfoot|tr|td|th)\b([^>]*)>",
            template.read_text(encoding="utf-8"),
        ):
            found = re.search(r'class="([^"{}]*)"', attrs)
            if found:
                cell_classes.update(found.group(1).split())
    return cell_classes


def _styles_a_table_part(selector: str, display: str, cell_classes: set[str]) -> bool:
    """Whether one selector of a rule declaring ``display`` styles a table part itself."""

    # The subject is the rightmost compound selector: what the rule
    # actually styles, rather than what it is scoped by.
    subject = selector.rsplit(maxsplit=1)[-1].rsplit(">", maxsplit=1)[-1].strip()
    # A part's pseudo-element is a box inside the part, not the part:
    # giving it a display leaves the cell in table layout.
    if "::" in subject:
        return False
    # An element qualifier settles it either way: `span.x` cannot
    # match a table part however `.x` is used elsewhere, and `td.x`
    # always does. Only an unqualified class has to be judged by
    # where the templates put it.
    qualifier = re.match(r"^([A-Za-z][\w-]*)", subject)
    if qualifier:
        return qualifier.group(1) in _TABLE_PARTS
    # `block` is common on spans that share a class with a cell
    # (`.muted`), so it is judged only where a table part is named.
    if display == "block":
        return False
    return bool(set(re.findall(r"\.([A-Za-z0-9_-]+)", subject)) & cell_classes)


@tag("source")
class StyleContractTests(SimpleTestCase):
    """The style bundle is a contract that extensions render against.

    These guard failures that are invisible in review and silent at runtime:
    CSS resolves an undefined custom property to an invalid value rather than
    erroring, so a typo'd token degrades to a browser default (a black SVG
    fill) instead of breaking loudly.
    """

    @staticmethod
    def _stylesheet() -> str:
        return stylesheet()

    def test_a_table_part_is_never_given_a_block_flex_or_grid_display(self):
        """A table is laid out by its primitive alone (tables.css, a grid whose
        rows are its subgrids), so a box display any other sheet gives a table
        part takes the row out of its tracks: its cells no longer line up with
        the columns, and neither fails loudly. This reads the classes the
        templates actually put on table parts and rejects the declaration
        there. Lay out a div inside the cell instead.
        """

        cell_classes = _table_part_classes()
        offenses = []
        # Comments first: one sitting above a rule is otherwise read as part of
        # that rule's selector.
        sheets = "\n".join(path.read_text(encoding="utf-8") for path in sheet_paths() if path.name != "tables.css")
        source = re.sub(r"/\*.*?\*/", " ", sheets, flags=re.DOTALL)
        for selector, block in re.findall(r"([^{}]+)\{([^{}]*)\}", source):
            declared = re.search(r"(?<![\w-])display\s*:\s*([a-z-]+)", block)
            if not declared or declared.group(1) not in _BOXES:
                continue
            offenses.extend(
                f"{part.strip()} sets display: {declared.group(1)}"
                for part in selector.split(",")
                if part.strip() and _styles_a_table_part(part.strip(), declared.group(1), cell_classes)
            )

        self.assertEqual(sorted(set(offenses)), [])

    def test_a_selector_is_styled_in_one_place(self):
        """A component's rule lives once, so a change to it is made once.

        Only rules naming a single selector are counted: a shared list (the
        frame rule, the band rule) and a state beside its base (`a, a:hover`)
        are the idioms that put one name in two rules on purpose. Breakpoint
        and container variants are the same rule at another size and are not
        counted either.

        Stylelint's no-duplicate-selectors does not replace it: it judges one
        file and one at-rule block at a time, so a selector in two sheets or
        in two `@layer` blocks of one sheet passes it.
        """

        import collections

        css = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group().count("\n"), self._stylesheet(), flags=re.DOTALL)
        seen: dict[str, list[int]] = collections.defaultdict(list)
        stack: list[str] = []
        start = 0
        for match in re.finditer(r"[{}]", css):
            if match.group() == "{":
                selector = " ".join(css[start : match.start()].split())
                stack.append(selector)
                outer = stack[:-1]
                top_level = all(s.startswith("@layer") for s in outer)
                single = "," not in re.sub(r"\([^()]*\)", "", selector)
                if top_level and single and not selector.startswith("@"):
                    seen[selector].append(css.count("\n", 0, match.start()) + 1)
            elif stack:
                stack.pop()
            start = match.end()
        twice = {selector: lines for selector, lines in seen.items() if len(lines) > 1}
        self.assertEqual(twice, {})

    def test_a_fallback_never_hides_an_undefined_custom_property(self):
        """A var() with a fallback still names a property some sheet defines.

        Stylelint's no-unknown-custom-properties (`lint:css`) passes any
        var() that carries a fallback, and a typo there degrades silently to
        the fallback.
        """

        css = "\n".join(path.read_text(encoding="utf-8") for path in sorted((STATIC / "css").rglob("*.css")))
        defined = set(re.findall(r"(--[\w-]+)\s*:", css))
        fallen_back = set(re.findall(r"var\(\s*(--[\w-]+)\s*,", css))
        self.assertTrue(fallen_back)
        self.assertEqual(sorted(fallen_back - defined), [])


def defined_classes() -> set[str]:
    """Every class a stylesheet HQ serves defines: the bundle every page
    links, and a sheet one page links on its own."""

    sheets = (path.read_text(encoding="utf-8") for path in (STATIC / "css").rglob("*.css"))
    return {name for sheet in sheets for name in re.findall(r"\.([a-z][a-z0-9-]*)", sheet)}


@tag("source")
class TemplateClassStyleTests(SimpleTestCase):
    """Every class a template names is one the stylesheet defines, and every
    name the stylesheet asks for is one the source writes.

    A class the bundle lacks raises no error; the element is unstyled,
    so a page that means a primitive and misspells it, or keeps a class whose
    rule is gone, looks wrong with nothing to say why. Read over every
    template Django loads, an extension's included, since extensions draw
    with the host's stylesheet. A rule that asks for a name nothing writes
    styles nothing and says the part it names still exists.
    """

    maxDiff = None

    def test_template_classes_are_defined_in_the_stylesheet(self):

        defined = defined_classes()
        offenders = sorted(
            f"{name}: .{word}"
            for name, path in template_files()
            for _, word in class_words(path.read_text(encoding="utf-8"))
            if not word.endswith("*") and word not in defined
        )
        self.assertEqual(offenders, [], "define the class where its part is styled, or delete it")

    def test_every_name_the_stylesheet_asks_for_is_written(self):
        drawn = drawn_names()
        unwritten = [
            f"{path.name}:{block.line}: {name}"
            for path in sheet_paths()
            for block in blocks_of(path.read_text(encoding="utf-8"))
            if block.style
            for name in named(block.prelude)
            if not written(name, drawn)
        ]
        css = re.sub(r"/\*.*?\*/", " ", stylesheet(), flags=re.DOTALL)
        # A query naming no container is asked of whichever is nearest, and a scroll-state
        # one of a size container is asked of nothing, so each names its own, of its kind.
        self.assertEqual(re.findall(r"@container\s+(?:not\s*)?\([^{]*", css), [])
        held = {
            (name, kind == "scroll-state") for name, kind in re.findall(r"\bcontainer:\s*([\w-]+)\s*/\s*([\w-]+)", css)
        }
        asked = {
            (name, bool(scrolled))
            for name, scrolled in re.findall(r"@container\s+(?!not\b|style\b)([a-z][\w-]*)\s*(scroll-state\()?", css)
        }
        unwritten += [
            f"container {each[0]}, which no rule {'asks' if each in held else 'holds'}" for each in held ^ asked
        ]
        self.assertEqual(unwritten, [], "delete the rule, or the name from it")

    def test_each_dialog_size_is_one_the_dialog_offers(self):
        """The dialog draws its `size` as a class built as it renders, which the
        literal read above never sees, so a size it does not offer would draw
        a form-width dialog with nothing to say why."""

        defined = defined_classes()
        sizes = [
            (name, size)
            for name, path in template_files()
            for include in re.findall(
                r'{%\s*include\s+"partials/_modal\.html"[^%]*%}', path.read_text(encoding="utf-8")
            )
            for size in re.findall(r'\bsize="([^"]*)"', include)
        ]
        self.assertTrue(sizes, "no dialog names a size, so this check reads nothing")
        self.assertEqual(
            [f"{name}: size={size!r}" for name, size in sizes if f"modal-{size}" not in defined],
            [],
            "name a size the dialog offers (partials/_modal.html), or add it beside .modal-wide in forms.css",
        )


def needless_classes() -> set[tuple[str, str]]:
    """Each class a part declares that neither its shape nor the module that
    marks what it draws writes, with the part's partial: its templates' are
    read from them, never declared."""

    needless = set()
    for part in parts():
        written = "".join(inspect.getsource(source) for source in (part.shape, part.marked_in) if source)
        needless |= {(part.partial, word) for word in part.classes if f'"{word}"' not in written}
    return needless


@tag("source")
class PartClassTests(SimpleTestCase):
    """A class is one part's own: two parts writing it are refused as the
    parts are read, and a template of no part writes only the layout classes."""

    def test_a_template_of_no_part_writes_only_the_layout_classes(self):
        drawn = {name for part in parts() for name in part.files()}
        self.assertEqual(
            sorted(
                f"{name}:{line}: .{word}"
                for name, path in template_files()
                if name not in drawn
                for line, word in class_words(path.read_text(encoding="utf-8"))
                if word not in CLASSES
            ),
            [],
            "draw it through the part that owns the class, or grow that part an option",
        )

    def test_a_part_declares_only_the_classes_its_partial_writes(self):
        self.assertEqual(sorted(needless_classes()), [], "remove it from the Part's classes")

    def test_a_class_only_its_marking_module_writes_is_written_and_one_nothing_writes_is_not(self):
        from hq.platform.application import table_layout
        from hq.platform.core.template_parts import Part, Purpose

        part = Part(
            name="",
            purpose=Purpose.RECORDS,
            about="A table whose open row its layout marks.",
            partial="partials/_data_table.html",
            marked_in=table_layout,
            classes=("is-expanded", "example-unwritten"),
        )
        with mock.patch(f"{__name__}.parts", return_value=[part]):
            self.assertEqual(needless_classes(), {("partials/_data_table.html", "example-unwritten")})
