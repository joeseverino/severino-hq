"""The names HQ's source can put on a page's markup: what a sheet's selector may ask for.

A support module rather than part of the check, so ``mise run test --at``
holds a change to the reader to the check at a ref.
"""

import ast
import re
from collections.abc import Iterator

from django.forms.utils import ErrorList

from hq.platform.application.interface_text import TEMPLATE_COMMENT
from hq.platform.core.template_classes import class_words
from hq.platform.core.template_contract import HOOKS, STYLED, public_classes
from hq.platform.core.tests.css_blocks import scripted

from .source import ROOT, template_files

_DATA = re.compile(r"\bdata[-_]\w(?:[\w-]*\w)?")
_CLASS = re.compile(r"(?!data-)[a-z][a-z0-9-]*")
# What draws the Design page's catalog, a page HQ ships.
_CATALOG = ROOT / "hq/platform/core/tests/browser/catalog/__init__.py"
# Samples of markup a page is refused or allowed, which nothing draws.
_SAMPLES = {"hand_drawn.py", "file_rules.py"}


def drawn_names() -> frozenset[str]:
    """Every class and data attribute a template, a script or a Python module
    writes, or an extension may, as ``css_blocks.written`` reads them: a name
    built as the page renders is its prefix."""

    names = {*scripted(), *public_classes(), *HOOKS, *STYLED, ErrorList().error_class}
    for path in (_CATALOG, *(path for _, path in template_files())):
        names.update(_markup(TEMPLATE_COMMENT.sub("", path.read_text(encoding="utf-8"))))
    for folder in ("hq", "hq_sdk"):
        for path in (ROOT / folder).rglob("*.py"):
            if path.name not in _SAMPLES and not {"tests", "migrations"} & set(path.parts):
                names.update(_python(path.read_text(encoding="utf-8")))
    return frozenset(names)


def _markup(text: str) -> Iterator[str]:
    yield from (word.removesuffix("*") for _, word in class_words(text))
    yield from (name.replace("_", "-") for name in _DATA.findall(text))
    yield from re.findall(r'\bmodal_class="([\w-]+)"', text)


def _python(source: str) -> Iterator[str]:
    """What one module writes: the names in its markup and its ``data_x``
    options, the keys it hands over as ``data=``, and, where it draws, each
    value made of class names alone."""

    draws = re.search("class=|css", source)
    if not draws and not re.search(r"\bdata[=_-]", source):
        return
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.keyword) and node.arg:
            yield from _markup(node.arg)
            if node.arg == "data":
                handed = (key for each in ast.walk(node.value) if isinstance(each, ast.Dict) for key in each.keys)
                yield from (f"data-{key.value}" for key in handed if isinstance(key, ast.Constant))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield from _markup(node.value)
            if draws and all(map(_CLASS.fullmatch, words := node.value.split())):
                yield from words
