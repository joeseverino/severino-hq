"""A command's input, or a value stored beside a record, in a person's words.

A payload is a machine contract: lists of records, flags, nested documents.
Printed as Python prints it, a held request reads ``manifest to [{'doc_id': …``.
Read through the command's own schema, the same request reads "Manifest to 4
entries, confirm prune to yes".
"""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from typing import Any, NamedTuple

from django.utils.text import Truncator

from hq.platform.core.digests import canonical

from .display_words import display, reads_as_words
from .json_schemas import LABELS, fields
from .labels import field_label, human_bytes, lower_first, plural
from .moments import moment
from .printable import admitted
from .quoted import Quoted, own_words
from .tone import Phrase
from .ui import counted, cut_after
lazy from .moments import when_exact

# How many plain facts a record may carry and still be said whole. Past this it
# is counted, because a sentence of twenty facts is not read.
SAID_WHOLE = 6
# The extended form a stamp is written in: a date with its dashes, then
# optionally a time and an offset. The basic form ("20261023") is also a
# number, so it is left to read as one.
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}(?::?\d{2})?)?)?")


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _plain(value: Any) -> bool:
    """A value said in a few words: a scalar, or a list of them."""

    return _scalar(value) or (isinstance(value, (list, tuple, set, frozenset)) and all(_scalar(item) for item in value))


def _items_title(schema: Mapping[str, Any] | None) -> str:
    """What one element of a list field is called, when its schema names it."""

    for option in _options(schema):
        title = (option.get("items") or {}).get("title", "")
        if title:
            return title
    return ""


def _options(schema: Mapping[str, Any] | None) -> tuple[Mapping[str, Any], ...]:
    """A schema and each alternative it offers, where what it says of a value may stand."""

    return (schema, *schema.get("anyOf", ())) if schema else ()


def value_words(value: Any, schema: Mapping[str, Any] | None = None) -> str:
    """One value as a person reads it: a flag as yes or no, a list of words as
    those words, a list of records as a count, a small record as its facts.

    ``schema`` is the field's JSON Schema, when there is one; it names what a
    list holds.
    """

    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (str, int)) and (named := (schema or {}).get(LABELS, {}).get(str(value))):
        return str(named)
    if isinstance(value, str) and (schema or {}).get("format") == "base64":
        return human_bytes(len(value) * 3 // 4 - value[-2:].count("="))
    if isinstance(value, Mapping):
        return _record_words(value)
    if isinstance(value, (list, tuple, set, frozenset)):
        return _list_words(list(value), schema)
    return _plain_words(value)


def _said_whole(record: Mapping[Any, Any]) -> bool:
    return len(record) <= SAID_WHOLE and all(_plain(child) for child in record.values())


def _record_words(record: Mapping[Any, Any]) -> str:
    """A small record of plain facts (a list of words among them) said whole,
    any other counted by its fields."""

    if not _said_whole(record):
        return counted(len(record), "field")
    said = [(lower_first(field_label(str(key))), value_words(child) or "empty") for key, child in record.items()]
    return _strung(", ", [_strung(" ", pair) for pair in said])


# How many records of a list are said by name before the rest are counted.
NAMED = 3


def _list_words(items: list[Any], schema: Mapping[str, Any] | None) -> str:
    """A list of plain values said as those values, a list of records each
    known by a name of its own (``entry_names``) as its first names and a count
    of the rest, any other counted by what its schema calls one item, when that
    is a single word."""

    if all(_scalar(item) for item in items):
        return _joined([value_words(item) for item in items])
    names = entry_names(items)
    if items and all(names):
        shown, rest = cut_after(names, NAMED)
        said = _joined(shown)
        return _strung(" and ", (said, counted(len(rest), "more", "more"))) if rest else said
    noun = lower_first(_items_title(schema))
    # A title of several words names the list, never one item of it.
    return counted(len(items), noun, plural(noun)) if noun and " " not in noun else counted(len(items), "entry")


def as_written(text: str) -> str:
    """``text`` from a payload, its author's own where it does not read as words."""

    return text if reads_as_words(text) else Quoted(text)


def _joined(words: list[str]) -> str:
    """A payload's values one after another: where one is its author's words, all are."""

    joined = ", ".join(words)
    return Quoted(joined) if any(isinstance(each, Quoted) for each in words) else joined


def _strung(separator: str, words: Sequence[str]) -> str:
    """``words`` one after another, each its author's own told from HQ's."""

    said = separator.join(words)
    ours = separator.join(own_words(each) for each in words)
    return said if ours == said else Phrase(said, ours=ours)


def _entry_name(entry: Any) -> str:
    """What a record in a list is known by: its first field that holds text
    (a grant's sources, a location's path, a doc's id), or nothing."""

    entry = document(entry)
    if not isinstance(entry, Mapping):
        return ""
    for value in entry.values():
        if isinstance(value, str) and value.strip():
            return value_words(value)
        if isinstance(value, (list, tuple)) and value and all(isinstance(item, str) for item in value):
            return value_words(value)
    return ""


def entry_names(items: list[Any]) -> list[str]:
    """Each entry's name (``_entry_name``) where no other entry of the list
    shares it, so a name points at one entry; "" where it has none."""

    names = [_entry_name(item) for item in items]
    shared = {name for name in names if names.count(name) > 1}
    return [name if name not in shared else "" for name in names]


def _plain_words(value: Any) -> str:
    """A value that is neither a record nor a list: a moment in full, text and
    numbers as they are, and nothing a page would refuse to print. A moment
    is never an age or a day without its year, since these words are stored
    (an audit row's message and changes) and read long after."""

    if isinstance(value, str):
        value = _instant(value) or as_written(value)
    if isinstance(value, date):
        return when_exact(value)
    return value if isinstance(value, str) else str(admitted(value, "value_words"))


def _instant(text: str) -> date | None:
    """The day or instant ``text`` wholly names, if it names one."""

    text = text.strip()
    found = moment(text) if _STAMP.fullmatch(text) else None
    return found.date() if found and len(text) == len("YYYY-MM-DD") else found


def field_words(name: str, schema: Mapping[str, Any] | None = None) -> str:
    """A field's name as a person reads it, from its schema's title."""

    return field_label(name, (schema or {}).get("title"))


class Listing(NamedTuple):
    """A field of a record in a list: the record by where it is ("Docs ›
    rb-example"), by its name alone, and the field's own label ("Title")."""

    record: str
    name: str
    label: str


@display
class ChangeRow:
    """One value that moves, named and valued in words.

    ``change`` is "added" when there was no such value before, "removed" when
    there is none after, "cleared" when it stays with nothing in it, "sent"
    when it is filled and what it was before is not known, and "changed" otherwise. A
    ``redacted`` value is said only to have changed.
    """

    label: str
    before: str
    after: str
    change: str
    redacted: bool = False
    # The record of a comparison of many it is a field of, by the record's
    # name, which is often its author's (``Quoted``): never one str with ``label``.
    within: str = ""
    # The page of the thing its value names, where it names one a reader can open.
    url: str = ""
    # What the row leaves out for its reader, said under its label.
    note: str = ""
    # The record of a list it is a field of, and what it is called there; None for a value of no such record.
    listed: Listing | None = None

    @property
    def named(self) -> str:
        """Its label, after its record's name where it has one ("Empty a cache › Access")."""

        return f"{self.within}{STEP}{self.label}" if self.within else self.label

    @property
    def said(self) -> str:
        """The move as one phrase, its name apart from what it did, since a
        field's title may be no noun, and what it will hold before what it
        held, so a line cut short still says it: "Points at: 192.0.2.2, was
        192.0.2.1", "Notes: cleared, was Spare", "Notes: Spare"."""

        before, after = _inline(self.before), _inline(self.after, _NEW)
        if self.change in ("cleared", "removed") and not self.redacted:
            after = self.change
        elif self.redacted or not after:
            before, after = "", "set" if self.change == "added" else "changed"
        was, note = f", was {before}" if before else "", f" ({lower_first(self.note)})" if self.note else ""
        return f"{self.named}: {after}{was}{note}"


# How much of a value a phrase says, no wider than a table's cell of words, so
# a value with no space to break at stays on one line; the whole of it is the table's.
_INLINE = 40
# How much of what it will hold: a digest or the longest name a record points
# at stands whole on a row's two lines.
_NEW = 64


def _inline(words: str, most: int = _INLINE) -> str:
    return Truncator(" ".join(words.split())).chars(most)


# Between the names of a value inside a document, outermost first.
STEP = " › "

_ABSENT = sentinel("_ABSENT")
# What a field held before, where nothing read says: a change to it is always shown.
UNREAD = sentinel("UNREAD")


@dataclass(frozen=True, slots=True)
class Entry:
    """A step into a list of records: the entry's position, and the name it is
    known by in its list, when it has one of its own (``entry_names``)."""

    index: int
    name: str = ""

    def __str__(self) -> str:
        return self.name or f"Entry {self.index + 1}"


type Path = tuple[str | Entry, ...]


def document(value: Any) -> Any:
    """A string that is really a JSON document, read as one.

    A field that carries a policy is a string as far as its schema is
    concerned, and compared as a string its change is two walls of text.
    """

    if isinstance(value, str) and value.strip()[:1] in {"{", "["}:
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _leaves(value: Any, path: Path) -> dict[Path, Any]:
    """Each value a document holds, by where it is: a record is opened by key,
    a list of records by position. A list of plain values is one value, said
    as its words.
    """

    value = document(value)
    if isinstance(value, Mapping) and value:
        found: dict[Path, Any] = {}
        for key, child in value.items():
            found.update(_leaves(child, (*path, str(key))))
        return found
    if isinstance(value, (list, tuple)) and not all(_scalar(item) for item in value):
        found = {}
        for index, (child, name) in enumerate(zip(value, entry_names(list(value)), strict=True)):
            found.update(_leaves(child, (*path, Entry(index, name))))
        return found
    return {path: value}


def _inside(schema: Mapping[str, Any] | None, step: str | Entry, root: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The schema of what stands at ``step`` of a value of ``schema``, when it
    says; a named definition is read from ``root``, the command's own."""

    for option in _options(schema):
        at = option.get("items") if isinstance(step, Entry) else option.get("properties", {}).get(step)
        if at:
            return fields({"$defs": root.get("$defs", {}), "properties": {"": at}})[""]
    return None


def _listed(path: Path, schema: Mapping[str, Any] | None) -> Listing | None:
    """The record of a list ``path`` is a field of, and the field's own label there."""

    at = next((at for at, step in enumerate(path, 1) if isinstance(step, Entry)), len(path))
    if at == len(path):
        return None
    record, entry = path_words(path[:at], schema), path[at - 1]
    name = as_written(entry.name) if isinstance(entry, Entry) and entry.name else record
    return Listing(record, name, path_words(path, schema, after=at))


def path_words(path: Path, schema: Mapping[str, Any] | None = None, *, after: int = 0) -> str:
    """Where a value is in a document, as a person names it: each key as a
    field label, the title ``schema`` gives it first, each entry of a list by
    its name, else its position ("Grants › group:admins › Dst", "Grants ›
    Entry 1 › Src"), its first ``after`` steps left out.

    A key that is not a name (a hostname, a tag) is said as it is written.
    """

    said: list[str] = []
    root = schema or {}
    for step in path:
        schema = _inside(schema, step, root)
        named = isinstance(step, Entry) or not step.isidentifier()
        said.append(as_written(str(step)) if named else field_words(str(step), schema))
    return _strung(STEP, said[after:])


def changed_words(before: Any, after: Any, *, schema: Mapping[str, Any] | None = None) -> tuple[ChangeRow, ...]:
    """The values that differ between two documents, each named by where it
    is, through the ``schema`` of the command that sends them when there is one.

    Absent and empty are the same nothing: a validated record carries an unset
    field as a blank where a request omits it, and that is no change. One
    whose value before is ``UNREAD`` is always shown. The
    entries of a list of records are matched by content (``_entries``), so one
    inserted reads as one entry added, never as every later entry shifted.
    """

    moves = (each for move in _coalesced(_differences(before, after, ())) for each in _opened(move))
    return tuple(row for move in moves if (row := _worded(move, schema)) is not None)


def _record_list(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and not all(_scalar(item) for item in value)


class Move(NamedTuple):
    """One value on each side of a comparison, before it is said in words."""

    path: Path
    was: Any
    now: Any

    @property
    def place(self) -> tuple[str | int, ...]:
        """Its path with each entry by its position alone, so an entry
        removed where another is added shares it."""

        return tuple(step.index if isinstance(step, Entry) else step for step in self.path)


def _differences(before: Any, after: Any, path: Path) -> list[Move]:
    before, after = document(before), document(after)
    if isinstance(before, Mapping) and before and isinstance(after, Mapping) and after:
        # In the document's own order, then what only the new one holds.
        keys = [*before, *(key for key in after if key not in before)]
        return [
            move
            for key in keys
            for move in _differences(before.get(key, _ABSENT), after.get(key, _ABSENT), (*path, str(key)))
        ]
    if _record_list(before) and _record_list(after):
        return _entries(list(before), list(after), path)
    return _leaf_moves(before, after, path)


def _leaf_moves(before: Any, after: Any, path: Path) -> list[Move]:
    """Each value two documents hold at the same place, where their shapes
    give nothing to match: a record or list on one side only is opened by key
    and position (``_leaves``)."""

    if before is UNREAD:
        return [Move(at, UNREAD, value) for at, value in _leaves(after, path).items()]
    was = {} if before is _ABSENT else _leaves(before, path)
    now = {} if after is _ABSENT else _leaves(after, path)
    was_at = {Move(at, value, None).place: value for at, value in was.items()}
    now_at = {Move(at, None, value).place: value for at, value in now.items()}
    places = {Move(at, None, None).place: at for at in [*was, *now]}
    return [Move(at, was_at.get(place, _ABSENT), now_at.get(place, _ABSENT)) for place, at in places.items()]


def _opened(move: Move) -> list[Move]:
    """``move``, or each value of an entry that comes or goes whole and is
    too large to say in a few words, so none of it is only counted."""

    sides = [document(side) for side in (move.was, move.now) if side is not _ABSENT]
    whole = move.path and isinstance(move.path[-1], Entry) and any(isinstance(side, Mapping) for side in sides)
    if not whole or all(isinstance(side, Mapping) and _said_whole(side) for side in sides):
        return [move]
    return _leaf_moves(move.was, move.now, move.path)


def _amount(value: Any, schema: Mapping[str, Any] | None) -> Decimal | None:
    """The number ``value`` is, its text among them where ``schema`` takes one,
    so 120 is no change to "120.00"."""

    if isinstance(value, bool) or not any(option.get("type") in ("number", "integer") for option in _options(schema)):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _worded(move: Move, schema: Mapping[str, Any] | None) -> ChangeRow | None:
    """``move`` in words, or None when both sides are the same value."""

    path, was, now = move
    at, root = schema, schema or {}
    for step in path:
        at = _inside(at, step, root)
    was_words = "" if was is _ABSENT or was is UNREAD else value_words(was, at)
    now_words = "" if now is _ABSENT else value_words(now, at)
    if was is not UNREAD:
        amount = _amount(was, at)
        if was_words == now_words or (amount is not None and amount == _amount(now, at)):
            return None
    hidden = bool(at and at.get("writeOnly"))
    return ChangeRow(
        label=path_words(path, schema),
        before="" if hidden else was_words,
        after="" if hidden else now_words,
        change=_kind(was, now, now_words),
        redacted=hidden,
        listed=_listed(path, schema),
    )


def _kind(was: Any, now: Any, now_words: str) -> str:
    if was is UNREAD:
        return "sent" if now_words.strip() else "cleared"
    if was is _ABSENT:
        return "added"
    if now is _ABSENT:
        return "removed"
    return "changed" if now_words.strip() else "cleared"


def _canonical(value: Any) -> str:
    """An entry as text that two equal entries share, to match it by."""

    try:
        return canonical(document(value))
    except TypeError:
        return repr(value)


# How alike two entries' texts must be to be read as one entry changed rather
# than one removed and another added, and how far apart in their lists they may
# stand: ``difflib.Differ``'s own cutoff and window for pairing similar lines.
_ALIKE = 0.75
_WINDOW = 10


def _entries(before: list[Any], after: list[Any], path: Path) -> list[Move]:
    """Two lists of records compared as ``git diff`` compares lines: the
    longest runs of equal entries are matched (``difflib.SequenceMatcher``,
    without its heuristic that treats a common entry of a long list as junk),
    and in what lies between, an entry alike enough to one on the other side
    is read as that entry changed, field by field, at the place it now stands,
    by the name it was known by, so the field that names it may move under
    it. Every other entry comes or goes whole, as one row."""

    was, now = [_canonical(entry) for entry in before], [_canonical(entry) for entry in after]
    was_names, now_names = entry_names(before), entry_names(after)
    moves: list[Move] = []

    def whole(index: int, entry: Any, *, added: bool) -> None:
        step = Entry(index, (now_names if added else was_names)[index])
        moves.append(Move((*path, step), _ABSENT if added else entry, entry if added else _ABSENT))

    def unpaired(alo: int, ahi: int, blo: int, bhi: int) -> None:
        for index in range(alo, ahi):
            whole(index, before[index], added=False)
        for index in range(blo, bhi):
            whole(index, after[index], added=True)

    for tag, alo, ahi, blo, bhi in SequenceMatcher(None, was, now, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        # As ``difflib.Differ._fancy_replace`` pairs lines: each new entry in
        # turn takes the most alike old one near it, past the last pair.
        alike = SequenceMatcher(autojunk=False)
        done_a, done_b = alo, blo
        for j in range(blo, bhi):
            alike.set_seq2(now[j])
            best, best_ratio = None, _ALIKE
            start = alo + (j - blo)
            for i in range(max(start - _WINDOW, done_a), min(start + _WINDOW + 1, ahi)):
                alike.set_seq1(was[i])
                if alike.real_quick_ratio() <= best_ratio or alike.quick_ratio() <= best_ratio:
                    continue
                if (ratio := alike.ratio()) > best_ratio:
                    best, best_ratio = i, ratio
            if best is None:
                continue
            unpaired(done_a, best, done_b, j)
            moves.extend(_differences(before[best], after[j], (*path, Entry(j, was_names[best] or now_names[j]))))
            done_a, done_b = best + 1, j + 1
        unpaired(done_a, ahi, done_b, bhi)
    return moves


def _coalesced(moves: list[Move]) -> tuple[Move, ...]:
    """One move per place: an entry removed where another is added, at the same
    position, reads as that position changing from one to the other, named as
    the entry that now stands there."""

    found: dict[tuple[str | int, ...], Move] = {}
    for move in moves:
        met = found.get(move.place)
        if met is None:
            found[move.place] = move
        else:
            gone, came = (met, move) if met.now is _ABSENT else (move, met)
            found[move.place] = came._replace(was=gone.was)
    return tuple(found.values())
