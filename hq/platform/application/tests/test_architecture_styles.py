"""The style bundle as the contract extensions render against."""

import re

from django.test import SimpleTestCase, tag

from hq.platform.core.stylesheets import STATIC, sheet_paths, stylesheet
from hq.platform.core.template_classes import class_words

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

    def test_each_container_a_query_asks_is_held_and_each_held_is_asked(self):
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
        self.assertEqual(held, asked)


def defined_classes() -> set[str]:
    """Every class a stylesheet HQ serves defines: the bundle every page
    links, and a sheet one page links on its own."""

    sheets = (path.read_text(encoding="utf-8") for path in (STATIC / "css").rglob("*.css"))
    return {name for sheet in sheets for name in re.findall(r"\.([a-z][a-z0-9-]*)", sheet)}


@tag("source")
class TemplateClassStyleTests(SimpleTestCase):
    """Every class a template names is one the stylesheet defines.

    A class the bundle lacks raises no error; the element is unstyled,
    so a page that means a primitive and misspells it, or keeps a class whose
    rule is gone, looks wrong with nothing to say why. Read over every
    template Django loads, an extension's included, since extensions draw
    with the host's stylesheet.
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
