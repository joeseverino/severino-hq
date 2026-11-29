"""A stylesheet's blocks, each rule's span and nesting, and the classes and
data attributes a selector names.

No Python CSS parser says where a rule ends (tinycss2 keeps only where a node
starts), so ``blocks_of`` reads each rule's span itself: comments, strings
and braces are the whole of CSS's block structure.
"""

import re
from collections import defaultdict
from dataclasses import dataclass


@dataclass(frozen=True)
class Block:
    """One block of a sheet: a style rule or an at-rule with a body."""

    start: int  # where its prelude begins, as an index into the text
    end: int  # just past its closing brace
    opens: int  # its opening brace
    line: int
    prelude: str  # the selector or at-rule, its whitespace collapsed
    parent: int | None  # the block it is nested in, by index
    own: int  # its bytes outside the blocks nested in it
    keyframe: bool = False  # a step of an @keyframes, which Chromium's rule usage never tracks

    @property
    def style(self) -> bool:
        return not self.prelude.startswith("@") and not self.keyframe


_SKIPPED = re.compile(r"(?:\s+|/\*.*?(?:\*/|\Z))*", re.DOTALL)
_COMMENT = re.compile(r"/\*.*?(?:\*/|\Z)", re.DOTALL)


def _string_end(text: str, at: int) -> int:
    quote, i = text[at], at + 1
    while i < len(text) and text[i] not in (quote, "\n"):
        i += 2 if text[i] == "\\" else 1
    return i + 1


def blocks_of(text: str) -> list[Block]:
    """Every block in ``text``, each listed once its body closes."""

    spans: list[tuple[int, int, int | None, str, int]] = []  # start, end, parent, prelude, opens
    stack: list[tuple[int, str, int]] = []  # start, prelude, slot reserved in spans
    statement = 0
    i = 0
    while i < len(text):
        char = text[i]
        if text.startswith("/*", i):
            close = text.find("*/", i + 2)
            i = len(text) if close < 0 else close + 2
            continue
        if char in "\"'":
            i = _string_end(text, i)
            continue
        if char == "\\":
            i += 2
            continue
        if char == "{":
            start = _SKIPPED.match(text, statement).end()
            prelude = " ".join(_COMMENT.sub(" ", text[start:i]).split())
            spans.append((start, -1, stack[-1][2] if stack else None, prelude, i))
            stack.append((start, prelude, len(spans) - 1))
            statement = i + 1
        elif char == "}":
            if stack:
                start, prelude, slot = stack.pop()
                spans[slot] = (start, i + 1, spans[slot][2], prelude, spans[slot][4])
            statement = i + 1
        elif char == ";":
            statement = i + 1
        i += 1
    nested: dict[int, int] = defaultdict(int)
    sizes = [len(text[start:end].encode()) for start, end, _parent, _prelude, _opens in spans]
    for index, (_start, _end, parent, _prelude, _opens) in enumerate(spans):
        if parent is not None:
            nested[parent] += sizes[index]
    return [
        Block(
            start,
            end,
            opens,
            text.count("\n", 0, start) + 1,
            prelude,
            parent,
            sizes[index] - nested[index],
            parent is not None and spans[parent][3].startswith("@keyframes"),
        )
        for index, (start, end, parent, prelude, opens) in enumerate(spans)
        if end >= 0
    ]


_QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")
_CLASS = re.compile(r"\.(-?[_a-zA-Z][\w-]*)")
_DATA = re.compile(r"\[\s*(data-[\w-]+)")


def named(selector: str) -> list[str]:
    """The classes and data attributes ``selector`` names."""

    bare = _QUOTED.sub('""', selector)
    return [*_CLASS.findall(bare), *_DATA.findall(bare)]
