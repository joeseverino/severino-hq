"""The component catalog's entries a change to a sheet or a template reaches:
what a look names ``catalog:<path>`` for, and what fast judges in a browser
after such a change (mise-tasks/fast/look).

An entry is reached by a template its page draws, as Django's test rendering
announces each, and by a changed rule of a sheet it can match: one whose
markup holds every class and data attribute some way of the rule requires
(``css_blocks.required``), less those a script writes as it runs
(``_scripted``). A rule a way of which requires nothing else (an element,
``:root``, a state only a script sets) reaches every entry, as does an
at-rule that holds declarations rather than rules (``@font-face``,
``@property``, ``@keyframes``), and a statement outside every rule
(``@layer a, b;``). A rule is changed where a line of it, comments aside, differs from the base the
look's environment names (``FAST_BASE``, which fast sets to its own; else HEAD), on
either side, so a rule a change deletes reaches the entries it styled. A file
the base holds as it is is read whole.
"""

import functools
import os
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from django.utils.text import Truncator

from hq.platform.core.stylesheets import SHEETS
from hq.platform.core.tests.browser.catalog.drawings import drawings
from hq.platform.core.tests.css_blocks import Block, blocks_of, required, written
from tools.task import FAST_BASE, ROOT

# The at-rules that group rules, each of which is drawn only as its rules are.
GROUPS = ("@media", "@supports", "@container", "@layer", "@scope", "@starting-style")
# A sheet's path from the checkout's root: the stylesheets live under static/.
STATIC = "static/"
# A hunk of `git diff -U0`: where it starts and how many lines it spans, before and after.
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
_COMMENT = re.compile(r"/\*.*?(?:\*/|\Z)", re.DOTALL)
# The one way of a rule that requires nothing: it matches on any page.
_ANY = frozenset({frozenset[str]()})
# HQ's scripts, and each way one writes a class or a data attribute onto the markup it is handed.
_SCRIPTS = "static/js"
_WRITES = re.compile(
    r"(?:classList\.(?:add|toggle|replace)\(|className\s*\+?=|setAttribute\(\s*[\"'`]class[\"'`])(?P<names>[^;]*)"
    r"|(?:set|toggle)Attribute\(\s*[\"'`](?P<attribute>data-[\w-]+)"
    r"|\bdataset(?:\.(?P<key>\w+)|\[\s*[\"'`](?P<quoted>\w+)[\"'`]\s*\])\s*=(?!=)"
)
_LITERAL = re.compile(r"[\"'`]([\w-]+)[\"'`]")
# A name a template literal builds from a variable, by the prefix it is built on (`tone-${tone}`).
_BUILT = re.compile(r"`([\w-]*-)\$\{")


@dataclass(frozen=True, slots=True)
class Reach:
    """The entries a path reaches, in the catalog's order, and the line that says why."""

    entries: tuple[str, ...]
    said: str


def reach(path: str) -> Reach:
    """The entries ``path`` reaches, a sheet HQ links or a template a loader
    finds; AssertionError for any other file, which no page draws."""

    if path.endswith(".css"):
        if path.removeprefix(STATIC) not in SHEETS:
            return Reach((), f"{path}: no page of the catalog links it")
        return _sheet(path)
    parts = Path(path).parts
    if path.endswith(".html") and "templates" in parts[:-1]:
        name = "/".join(parts[len(parts) - parts[::-1].index("templates") :])
        entries = tuple(entry for entry, drawn in drawings().items() if name in drawn.templates)
        said = f"drawn by {_count(entries)}" if entries else "drawn by no catalog entry"
        return Reach(entries, f"{path}: {said}")
    raise AssertionError(f"catalog:{path}: a stylesheet under static/css/ or a template is what a page draws")


def _sheet(path: str) -> Reach:
    base = os.environ.get(FAST_BASE) or "HEAD"
    tip = _text(ROOT / path)
    was = _shown(base, path)
    hunks = _hunks(base, path)
    whole = not hunks and was is not None
    if whole:
        hunks = [((), range(1, tip.count("\n") + 2))]
    ways: set[frozenset[str]] = set()
    rules: list[str] = []
    for text, lines in [(was or "", [old for old, _ in hunks]), (tip, [new for _, new in hunks])]:
        for prelude, found in _reached(text, [line for each in lines for line in each]):
            rules.append(prelude)
            ways |= found
    rules = list(dict.fromkeys(rules))
    drawn = drawings()
    every = frozenset() in ways
    entries = tuple(entry for entry, held in drawn.items() if any(way <= held.words for way in ways))
    if not rules:
        return Reach((), f"{path}: its change is in no rule")
    changed = f"as {base} has it, so whole" if whole else "changed"
    said = f"{len(rules)} rule{'s' * (len(rules) != 1)} {changed} ({_listed(rules)})"
    reached = "every entry, as one matches on any page" if every else _count(entries) if entries else "no catalog entry"
    return Reach(entries, f"{path}: {said} reach{'es' * (len(rules) == 1)} {reached}")


def _hunks(base: str, path: str) -> list[tuple[Iterable[int], Iterable[int]]]:
    """Each changed run of lines of ``path`` since ``base``: (its lines there, its lines here)."""

    done = subprocess.run(
        ["git", "diff", "-U0", "--no-color", "--no-ext-diff", base, "--", path],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    found = []
    for old, old_count, new, new_count in _HUNK.findall(done.stdout):
        before, after = int(old), int(new)
        found.append(
            (
                range(before, before + int(old_count or 1)),
                range(after, after + int(new_count or 1)),
            )
        )
    return found


def _shown(base: str, path: str) -> str | None:
    done = subprocess.run(["git", "show", f"{base}:{path}"], cwd=ROOT, capture_output=True, text=True, check=False)
    return done.stdout if done.returncode == 0 else None


def _text(file: Path) -> str:
    return file.read_text(encoding="utf-8") if file.is_file() else ""


def _reached(text: str, lines: list[int]) -> list[tuple[str, frozenset[frozenset[str]]]]:
    """Each rule of ``text`` a line of ``lines`` lies in, comments aside, by its
    prelude, with the ways it can match (``_ways``)."""

    if not lines:
        return []
    blocks = blocks_of(text)
    starts = [0, *(at + 1 for at, char in enumerate(text) if char == "\n")]
    bare = _COMMENT.sub(lambda comment: re.sub(r"[^\n]", " ", comment.group()), text)
    found: list[tuple[str, frozenset[frozenset[str]]]] = []
    for line in sorted(set(lines)):
        if line > len(starts):
            continue
        start = starts[line - 1]
        end = starts[line] if line < len(starts) else len(text)
        if not bare[start:end].strip():
            continue
        around = [block for block in blocks if block.start < end and start < block.end]
        if not around:
            found.append((bare[start:end].strip(), _ANY))
            continue
        inner = min(around, key=lambda block: block.end - block.start)
        index = blocks.index(inner)
        if inner.style:
            found.append((inner.prelude, _ways(blocks, index)))
        elif inner.prelude.startswith(GROUPS):
            within = [at for at, block in enumerate(blocks) if block.style and _inside(blocks, at, index)]
            found += [(blocks[at].prelude, _ways(blocks, at)) for at in within] or [(inner.prelude, _ANY)]
        else:
            found.append((inner.prelude, _ANY))
    return found


def _inside(blocks: list[Block], index: int, group: int) -> bool:
    parent = blocks[index].parent
    while parent is not None and parent != group:
        parent = blocks[parent].parent
    return parent == group


def _ways(blocks: list[Block], index: int) -> frozenset[frozenset[str]]:
    """The ways the style rule ``blocks[index]``, inside the rules it is nested
    in, can match (``css_blocks.required``): each of its own ways with each of
    theirs."""

    ways = {frozenset[str]()}
    at: int | None = index
    while at is not None:
        if blocks[at].style:
            ways = {way | theirs for way in ways for theirs in required(blocks[at].prelude)}
        at = blocks[at].parent
    scripted = _scripted()
    return frozenset(frozenset(word for word in way if not written(word, scripted)) for way in ways)


@functools.cache
def _scripted() -> frozenset[str]:
    """What HQ's scripts write onto a page's markup as they run, as ``written``
    reads it: each class a ``classList`` change or a ``className`` names (a
    name built from a variable by its prefix), and each data attribute an
    attribute change or a ``dataset`` key names. Every other word is the
    server's: lint:js refuses markup a script builds, so a script draws only
    what a template's ``<template>`` holds, which its page's words include."""

    words: set[str] = set()
    for script in (ROOT / _SCRIPTS).rglob("*.js"):
        for write in _WRITES.finditer(script.read_text(encoding="utf-8")):
            names = write.group("names") or ""
            words.update(_LITERAL.findall(names), _BUILT.findall(names))
            words.update(filter(None, (write.group("attribute"), write.group("key"), write.group("quoted"))))
    return frozenset(words)


def _count(entries: tuple[str, ...]) -> str:
    return f"{len(entries)} entr{'y' if len(entries) == 1 else 'ies'}"


def _listed(rules: list[str]) -> str:
    shown = [Truncator(rule).chars(60) for rule in rules[:3]]
    rest = f", and {len(rules) - len(shown)} more" if len(rules) > len(shown) else ""
    return "; ".join(shown) + rest
