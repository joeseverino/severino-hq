"""A stylesheet's blocks, each rule's span and nesting, and the classes and
data attributes a selector names.

No Python CSS parser says where a rule ends (tinycss2 keeps only where a node
starts), so ``blocks_of`` reads each rule's span itself: comments, strings
and braces are the whole of CSS's block structure.
"""

import functools
import re
from collections import defaultdict
from dataclasses import dataclass

from hq.platform.core.stylesheets import STATIC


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


def written(name: str, words: frozenset[str]) -> bool:
    """Whether the source can write ``name``: whole, or by a prefix it is
    built from (``tone-`` before a tone)."""

    return name in words or any(word.endswith("-") and name.startswith(word) for word in words)


# HQ's scripts, and each way one writes a class or a data attribute onto the markup it is handed.
_WRITES = re.compile(
    r"(?:classList\.(?:add|toggle|replace)\(|className\s*\+?=|setAttribute\(\s*[\"'`]class[\"'`])(?P<names>[^;]*)"
    r"|(?:set|toggle)Attribute\(\s*[\"'`](?P<attribute>data-[\w-]+)"
    r"|\bdataset(?:\.(?P<key>\w+)|\[\s*[\"'`](?P<quoted>\w+)[\"'`]\s*\])\s*=(?!=)"
)
_LITERAL = re.compile(r"[\"'`]([\w-]+)[\"'`]")
# A name a template literal builds from a variable, by the prefix it is built on (`tone-${tone}`).
_BUILT = re.compile(r"`([\w-]*-)\$\{")


@functools.cache
def scripted() -> frozenset[str]:
    """What HQ's scripts write onto a page's markup as they run, as ``written``
    reads it: each class a ``classList`` change or a ``className`` names (a
    name built from a variable by its prefix), and each data attribute an
    attribute change or a ``dataset`` key names. Every other word is the
    server's: lint:js refuses markup a script builds, so a script draws only
    what a template's ``<template>`` holds, which its page's words include."""

    words: set[str] = set()
    for script in (STATIC / "js").rglob("*.js"):
        for write in _WRITES.finditer(script.read_text(encoding="utf-8")):
            names = write.group("names") or ""
            words.update(_LITERAL.findall(names), _BUILT.findall(names))
            if key := write.group("key") or write.group("quoted"):
                words.add("data-" + re.sub("[A-Z]", lambda letter: f"-{letter.group().lower()}", key))
            words.update(filter(None, [write.group("attribute")]))
    return frozenset(words)


# The pseudo-classes whose argument is a selector list one of which must match.
_EITHER = frozenset({"is", "where", "has", "matches", "-webkit-any", "-moz-any"})
_IDENT = re.compile(r"-?[_a-zA-Z][\w-]*")
_PSEUDO = re.compile(r":{1,2}(-?[\w-]+)(\()?")


def required(selector: str) -> frozenset[frozenset[str]]:
    """The ways ``selector`` can match, each the classes and data attributes a
    page must hold for it to: one per alternative of the list, an ``:is()``,
    ``:where()`` or ``:has()`` multiplying out into one per choice. A ``:not()``
    or any other pseudo-class's argument, an element, an id and an attribute
    other than a data attribute require nothing, so a way that is empty
    matches any page."""

    return _either(_QUOTED.sub('""', selector))


def _either(selectors: str) -> frozenset[frozenset[str]]:
    found: set[frozenset[str]] = set()
    depth, start = 0, 0
    for at, char in enumerate(f"{selectors},"):
        depth += (char in "([") - (char in ")]")
        if char == "," and not depth:
            found |= _all(selectors[start:at])
            start = at + 1
    return frozenset(found)


def _all(selector: str) -> set[frozenset[str]]:
    ways = {frozenset[str]()}
    at = 0
    while at < len(selector):
        char = selector[at]
        if char == "." and (ident := _IDENT.match(selector, at + 1)):
            ways = {way | {ident.group()} for way in ways}
            at = ident.end()
        elif char == "[":
            close = _closing(selector, at)
            if data := _DATA.match(selector, at, close):
                ways = {way | {data.group(1)} for way in ways}
            at = close + 1
        elif char == ":" and (pseudo := _PSEUDO.match(selector, at)):
            at = pseudo.end()
            if pseudo.group(2):
                close = _closing(selector, at - 1)
                if pseudo.group(1).lower() in _EITHER:
                    ways = {way | inner for way in ways for inner in _either(selector[at:close])}
                at = close + 1
        else:
            at += 1
    return ways


def _closing(text: str, opening: int) -> int:
    """Where the bracket opened at ``opening`` closes, or the text's end."""

    depth = 0
    for at in range(opening, len(text)):
        depth += (text[at] in "([") - (text[at] in ")]")
        if not depth:
            return at
    return len(text)
