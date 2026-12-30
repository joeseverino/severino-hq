"""Human labels for stable machine names: capabilities, providers, kinds."""

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from string.templatelib import Interpolation, Template, convert
from typing import TYPE_CHECKING, Literal, cast

lazy from django.utils.html import conditional_escape
lazy from django.utils.safestring import SafeString, mark_safe
lazy from django.utils.text import get_text_list

from .figured import Figure
from .linked import Linked
from .moments import Fresh, rewords
from .tone import Phrase
lazy from .display_words import Code, refused
lazy from .quoted import Quoted, own_words

if TYPE_CHECKING:
    from .absence import Absent
    from .record_errors import Sentence

_ACRONYMS = frozenset({"acl", "api", "dns", "hq", "id", "mcp", "npm", "nws", "ssh", "sso", "tls", "url", "vin", "vm"})


def human_label(name: str) -> str:
    """``tls.certificate`` → "TLS Certificate", ``cloudflare_api`` → "Cloudflare API"."""

    words = name.replace(".", " ").replace("_", " ").split()
    return " ".join(word.upper() if word in _ACRONYMS else word.title() for word in words)


def field_label(name: str, title: str | None = None) -> str:
    """A field as a person names it: its declared title, else its name as a
    sentence (``confirm_prune`` → "Confirm prune", ``dns_name`` → "DNS name").
    The one labeler of a field, wherever its name is shown."""

    if title:
        return title
    words = name.replace(".", " ").replace("_", " ").split()
    said = " ".join(word.upper() if word in _ACRONYMS else word for word in words)
    return capfirst(said)


def one(noun: str) -> str:
    """``noun`` after its indefinite article, as a command names what it acts
    on: "an asset", "a receipt", "an HQ unit", "a unit".

    The article follows the first sound: an acronym is read letter by letter,
    and a "u" sounded "you" (a consonant, then a vowel: "unit", "user") takes "a"."""

    first = noun.split(maxsplit=1)[0] if noun.strip() else ""
    if first[1:2].isupper():
        vowel = first[:1].upper() in "AEFHILMNORSX"
    else:
        word = first.lower()
        you = word[:1] == "u" and word[1:2] not in "aeiou" and word[2:3] in tuple("aeiou")
        vowel = word[:1] in tuple("aeiou") and not you
    return f"{'an' if vowel else 'a'} {noun}"


# What a form that changes a record it already holds is submitted by.
SAVE_CHANGES = "Save changes"


def adding(noun: str) -> str:
    """What makes one new ``noun``, on its list, its form and its command:
    "Add an asset". The one create verb of Design's one-name table."""

    return f"Add {one(noun)}"


# A day as HQ writes one, which opens on its month's name.
_DAY = re.compile(r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s\d")

# A word with a capital or a dot inside it, a number after its hyphen, or a
# path's, an address's or a URL's mark, which an acronym or a name has and a word of a sentence never does.
_NAMED = re.compile(r"[\w*-]+(?:[A-Z]|-\d|[.@/]\w|://)")


def _as_written(text: object) -> bool:
    """Whether a first letter keeps its case whatever place the text takes: a
    ``Code`` value (a key, a hostname, a path) or a ``Quoted`` one (someone's
    own words) by its kind, a day ("Oct 3") by its month's name, and a word
    with a mark of a name inside ("HQ", "iOS", "example.com", "example-01",
    "roles/web.yml") by its own spelling. A ``Phrase``
    of such a value keeps its kind beside its tone, and a run (``Listed``)
    its first item's."""

    return (
        isinstance(text, Code | Quoted)
        or getattr(text, "as_written", False) is True
        or (isinstance(text, str) and bool(_DAY.match(text) or _NAMED.match(text)))
    )


@rewords
def capfirst(text: object) -> str:
    """Text as it opens a sentence or a state, its first letter raised:
    "exited" reads "Exited", the rest as written. A value whose case is its
    own (``_as_written``) is left as it is, so a sentence that opens on a
    name says the name as written; its builder hands the name typed."""

    said = text if isinstance(text, str) else str(text if text is not None else "")
    if not said or _as_written(text) or _as_written(said):
        return said
    return recast(said, lambda each: each[:1].upper() + each[1:])


def recast(text: str, change: Callable[[str], str]) -> str:
    """``text`` after ``change`` (a first letter's case, a closing stop), its
    own words changed alike where it says ``Quoted`` text, so the check of
    what HQ says (``display_words.in_words``) still tells the two apart."""

    ours = own_words(text)
    said = change(str(text))
    return said if ours == str(text) else Phrase(said, ours=change(ours))


@rewords
def say(template: Template) -> Phrase:
    """A sentence HQ says, from a t-string whose values are typed pieces: a
    ``Code`` name, a ``Quoted`` text, a ``Phrase``, a ``Toned`` state, a
    figure, a moment, a template of its own as a part of it. The one place a
    sentence's case and stop are decided: a value that opens it is raised
    unless its case is its own (``_as_written``), a literal is said as
    written, and a stop the template writes after a value that ends on one is
    left out. HQ's mypy refuses a
    plain ``str`` value (tools/lint/mypy_sentence.py), and a value that is no
    words at all (None, a bool, a container, ``!r`` of text) is refused here."""

    said: list[str] = []
    ours: list[str] = []
    opens: object = ""
    after_value = False
    for piece in _pieces(template):
        if isinstance(piece, str):
            closed = after_value and said[-1].rstrip()[-1:] in (".", "!", "?")
            said.append(piece[1:] if closed and piece.startswith(".") else piece)
            ours.append(said[-1])
            after_value = False
            continue
        text = _said(piece)
        if text and not "".join(said):
            opens = piece.value
            text = text if not isinstance(opens, str) or _as_written(opens) else text[0].upper() + text[1:]
        said.append(text)
        quotes = isinstance(piece.value, Quoted) or getattr(piece.value, "ours", None) is not None
        ours.append(own_words(piece.value) if quotes else text)
        after_value = bool(text)
    return Phrase("".join(said), as_written=isinstance(opens, str) and _as_written(opens), ours="".join(ours))


def _pieces(template: Template) -> Iterator[str | Interpolation]:
    """A template's pieces, a template among its values said in its place,
    as a part of the one sentence."""

    for piece in template:
        if isinstance(piece, Interpolation) and isinstance(piece.value, Template):
            yield from _pieces(piece.value)
        else:
            yield piece


def _said(piece: Interpolation) -> str:
    """One value of a sentence, as its template formats it."""

    value = piece.value
    text = isinstance(value, str)
    if (
        value is None
        or isinstance(value, bool | bytes | Mapping | list | tuple | set)
        or (text and (piece.conversion in ("r", "a") or piece.format_spec))
    ):
        refused(f"A sentence says typed words, never {piece.expression!r} as it is.", "say was handed no words")
    return format(convert(value, piece.conversion), piece.format_spec)


@rewords
def lower_first(text: str) -> str:
    """A label as it reads mid-sentence: "Proxy host" belongs lowercase after
    "Add". A value whose case is its own (``_as_written``) keeps it: lowering
    "TLS certificate" would produce "tLS certificate"."""

    if _as_written(text):
        return text
    return recast(text, lambda each: each[:1].lower() + each[1:])


@rewords
def as_later[W: str | Absent](words: W) -> W | Phrase:
    """``words`` as a later part of a line says them, with the tone and the number they carry."""

    if not isinstance(words, str):
        return replace(words, later=True)
    said, figure = lower_first(getattr(words, "label", words)), getattr(words, "figure", None)
    return words if said is words else Phrase(said, getattr(words, "tone", ""), as_written=True, figure=figure)


def as_opening[W: str | Absent](words: W) -> W | Phrase:
    """``words`` as a value opens on them, with the tone and the number they
    carry; a declared state's label is already said so."""

    if not isinstance(words, str) or hasattr(words, "label") or (said := capfirst(words)) == words:
        return words
    figure, ours = getattr(words, "figure", None), getattr(said, "ours", None)
    return Phrase(said, getattr(words, "tone", ""), figure=figure, ours=ours)


def system_name(system: str) -> str:
    """An operating system as a person writes it: Tailscale says "linux" beside "macOS"."""

    return capfirst(system) if system.islower() else system


def restates(said: str, word: str, *, opening: bool = False, inside: bool = False) -> bool:
    """Whether ``said`` is only ``word``'s words, case, stops and separators
    aside ("Waiting…", ``get_resource`` and "Get resource"), with
    ``opening`` begins with them ("Waiting for checks"), or with ``inside``
    holds them in a run anywhere ("expired 3 days ago" in "example.com
    expired 3 days ago"): the one test of a line that says another again, so
    it is left out alike everywhere."""

    words, own = (re.findall(r"[^\W_]+", text.casefold()) for text in (said, word))
    if inside:
        return bool(own) and any(words[at : at + len(own)] == own for at in range(len(words) - len(own) + 1))
    return bool(own) and (words[: len(own)] if opening else words) == own


def short_commit(sha: object) -> Code:
    """A commit as every page, answer and message names it: Git's short
    form, its first seven characters, kept as written."""

    return Code(str(sha or "")[:7])


class Commit(Linked):
    """A commit by its whole hash, as a record holds it: a value drawn in its
    short form wherever it is said (``tables.Cell.saying``),
    a link where it has a page."""


# A whole digest among words: a commit's 40 hex digits or a content digest's
# 64, standing alone or inside a name ("pull@<commit>.service").
_DIGEST = re.compile(r"(?<![0-9A-Za-z])(?:[0-9a-f]{64}|[0-9a-f]{40})(?![0-9A-Za-z])")


def short_digests(text: str) -> str:
    """``text`` with each whole digest in it said as ``short_commit`` says a
    commit, as GitHub abbreviates one written in prose: a title names it, and
    the record's own page and evidence hold it whole. ``text`` keeps its kind."""

    def short(each: str) -> str:
        return _DIGEST.sub(lambda found: short_commit(found[0]), each)

    said = short(text)
    if said == text:
        return text
    if isinstance(text, Phrase):
        return Phrase(said, text.tone, as_written=text.as_written, ours=short(own_words(text)))
    return type(text)(said)


def short_run(run_id: object) -> str:
    """A run as every page, answer and message names it in short: the last
    eight characters of its id, its random part, since a run id's lead is the
    moment it was made and runs asked together share it."""

    return str(run_id or "").replace("-", "")[-8:]


_SIBILANT_ENDINGS = ("s", "x", "z", "ch", "sh")


def plural(noun: str) -> str:
    """Many of a noun, as English spells it: "entries", "addresses", "hosts".

    The one place a plural is derived from a singular. A noun whose plural
    this cannot reach ("person") is given whole to ``counted`` instead, or
    declared as its model's ``verbose_name_plural``.
    """

    lowered = noun.lower()
    if lowered.endswith("y") and lowered[-2:-1] not in ("", *"aeiou"):
        return f"{noun[:-1]}ies"
    if lowered.endswith(_SIBILANT_ENDINGS):
        return f"{noun}es"
    return f"{noun}s"


def human_bytes(value: int | float) -> Sentence:
    """A byte count as people say it: ``512 B``, ``38 MB``, ``1.7 GB``."""

    held = amount = max(0.0, float(value or 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if amount < 1024 or unit == "TB":
            # A size's words are HQ's, whatever the size.
            return cast("Sentence", Figure(f"{amount:.{0 if unit in {'B', 'KB', 'MB'} else 1}f} {unit}", held))
        amount /= 1024
    return cast("Sentence", "0 B")


def any_of(nouns: Iterable[Sentence]) -> Sentence:
    """The nouns one thing may be, mid-sentence: "container or HQ unit"."""

    # Each noun is HQ's own, and so are the words between them.
    return cast("Sentence", get_text_list([lower_first(noun) for noun in nouns], "or"))


# The dot between two parts of one line, as {% dot %} draws it: a reader hears
# the parts one space apart.
DOT_MARKUP = '<span aria-hidden="true">&nbsp;·</span> '
# The arrow that ends a link onward, as {% arrow %} draws it, unread.
ARROW = '<span aria-hidden="true">&nbsp;&rarr;</span>'


def _drawn(part: object) -> bool:
    return part is not None and part != ""


# How a run's items join on their line: a dot between each, or a space, as
# the words of one phrase.
type Join = Literal["dots", "spaced"]


@dataclass(frozen=True, slots=True, init=False)
class Listed[T]:
    """A run of items on one line and how they join. An item may be a run of
    its own, as a list formatter takes formatted pieces, so a line that mixes
    a phrase with dotted facts is a dotted run holding a spaced one. A None
    or an empty run is left out, and a run inside one of its own join is
    its items."""

    items: tuple[T | Listed[T], ...]
    join: Join

    def __init__(self, *items: T | Listed[T] | None, join: Join = "dots") -> None:
        runs = (item.items if isinstance(item, Listed) and item.join == join else (item,) for item in items)
        kept = (item for run in runs for item in run if item is not None and getattr(item, "items", True))
        object.__setattr__(self, "items", tuple(kept))
        object.__setattr__(self, "join", join)

    def joined(self) -> Iterator[tuple[Join, T]]:
        """Each item in order, runs opened, with the join before it: a run's
        own before each of its items, which stands before a nested run's first."""

        for item in self.items:
            inner = item.joined() if isinstance(item, Listed) else iter(((self.join, item),))
            yield (self.join, next(inner)[1])
            yield from inner

    def __iter__(self) -> Iterator[T]:
        # Most runs hold nothing, and every cell is asked for several of its own.
        return (each for _, each in self.joined()) if self.items else iter(())

    def __bool__(self) -> bool:
        # Construction drops empty runs, so a presence check need not flatten them.
        return bool(self.items)

    def __len__(self) -> int:
        return sum(1 for _ in self) if self.items else 0

    def __str__(self) -> str:
        """The run as text, where only text goes (a title, a tooltip, an
        export): its items with a dot or a space between, worded afresh where
        it holds an age (``moments.rewords``)."""

        return _text(self)

    @property
    def as_written(self) -> bool:
        """Whether it opens on a value whose case is its own (``_as_written``)."""

        return _as_written(next(iter(self), ""))

    @property
    def fresh(self) -> bool:
        """Whether it holds an age, so its text is worded afresh (``moments.rewords``)."""

        return any(isinstance(item, Fresh) for item in self)


_BETWEEN: dict[Join, str] = {"dots": "\u00a0· ", "spaced": " "}


@rewords
def _text(run: Listed) -> str:
    joined = [(_BETWEEN[join] if at else "", item) for at, (join, item) in enumerate(run.joined())]
    said = "".join(f"{between}{item}" for between, item in joined)
    ours = "".join(between + (own_words(item) if isinstance(item, str) else str(item)) for between, item in joined)
    return said if ours == said else Phrase(said, as_written=run.as_written, ours=ours)


def dotted[T](*parts: T | Listed[T] | None) -> Listed[T]:
    """Parts of one line, a dot between each, an empty one left out: the run
    a cell, a fact's line and ``{% listed %}`` draw part by part, and its
    text (``str``) where only text goes."""

    return Listed(*(part if _drawn(part) else None for part in parts))


def prose(*parts: str | Listed[str] | None) -> str:
    """Words and sentences run on as one text, a space between each and an
    empty one left out, worded afresh where one of them is
    (``moments.rewords``). One alone is handed back as it is, so a figure
    keeps its number."""

    run = Listed(*(part if _drawn(part) else None for part in parts), join="spaced")
    alone = run.items[0] if len(run.items) == 1 else run
    return alone if isinstance(alone, str) else str(alone)


def dotted_html(*parts: str | None) -> SafeString:
    """``dotted`` for markup: each part escaped unless it is markup already,
    joined by ``{% dot %}``'s mark."""

    return mark_safe(DOT_MARKUP.join(conditional_escape(part) for part in parts if part))  # noqa: S308 - each part escaped here


# Where a browser breaks a line of plain words: any space but a no-break one
# (U+00A0, a figure space, a narrow no-break space).
_SPACES = re.compile(r"[^\S\xa0\u2007\u202f]+")


def longest_run(text: str) -> int:
    """The characters of the longest run of ``text`` a line never breaks inside."""

    return max(map(len, _SPACES.split(text)), default=0)
