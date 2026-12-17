"""Human labels for stable machine names: capabilities, providers, kinds."""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from string.templatelib import Interpolation, Template, convert
from typing import TYPE_CHECKING, Literal, cast

lazy from django.utils.html import conditional_escape
lazy from django.utils.safestring import SafeString, mark_safe

from .moments import Fresh, rewords
from .tone import Phrase
lazy from .display_words import Code, refused
lazy from .quoted import Quoted

if TYPE_CHECKING:
    from .record_errors import Sentence

_ACRONYMS = frozenset({"acl", "api", "dns", "hq", "id", "mcp", "npm", "nws", "ssh", "tls", "url", "vin", "vm"})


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


def _as_written(text: object) -> bool:
    """Whether a first letter keeps its case whatever place the text takes: a
    ``Code`` value (a key, a hostname, a path) or a ``Quoted`` one (someone's
    own words) by its kind, and a word whose second letter is a capital ("HQ",
    "TLS", "IPv6", "iOS"), an acronym, by its own spelling. A ``Phrase``
    of such a value keeps its kind beside its tone, and a run (``Listed``)
    its first item's."""

    return (
        isinstance(text, Code | Quoted)
        or getattr(text, "as_written", False) is True
        or (isinstance(text, str) and text[1:2].isupper())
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
    return said[0].upper() + said[1:]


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
    opens: object = ""
    after_value = False
    for piece in _pieces(template):
        if isinstance(piece, str):
            closed = after_value and said[-1].rstrip()[-1:] in (".", "!", "?")
            said.append(piece[1:] if closed and piece.startswith(".") else piece)
            after_value = False
            continue
        text = _said(piece)
        if text and not "".join(said):
            opens = piece.value
            text = text if not isinstance(opens, str) or _as_written(opens) else text[0].upper() + text[1:]
        said.append(text)
        after_value = bool(text)
    made = Phrase("".join(said))
    made.as_written = isinstance(opens, str) and _as_written(opens)
    return made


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
    return text[:1].lower() + text[1:]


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


# A whole digest among words: a commit's 40 hex digits or a content digest's
# 64, standing alone or inside a name ("pull@<commit>.service").
_DIGEST = re.compile(r"(?<![0-9A-Za-z])(?:[0-9a-f]{64}|[0-9a-f]{40})(?![0-9A-Za-z])")


def short_digests(text: str) -> str:
    """``text`` with each whole digest in it said as ``short_commit`` says a
    commit, as GitHub abbreviates one written in prose: a title names it, and
    the record's own page and evidence hold it whole. ``text`` keeps its kind."""

    said = _DIGEST.sub(lambda found: short_commit(found[0]), text)
    if said == text:
        return text
    if isinstance(text, Phrase):
        made = Phrase(said, text.tone)
        made.as_written = text.as_written
        return made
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

    amount = max(0.0, float(value or 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if amount < 1024 or unit == "TB":
            # A size's words are HQ's, whatever the size.
            return cast("Sentence", f"{amount:.0f} {unit}" if unit in {"B", "KB", "MB"} else f"{amount:.1f} {unit}")
        amount /= 1024
    return cast("Sentence", "0 B")


# The dot between two parts of one line, held to the part before it by a
# no-break space so no line starts with it or holds it alone. {% dot %} draws
# it as DOT_MARKUP, which hides the mark and that space from a reader, who
# hears the parts one space apart; so does `breakable`, drawing text that
# holds it.
DOT = "\u00a0· "
DOT_MARKUP = '<span aria-hidden="true">&nbsp;·</span> '


def unflattened[T](given: T) -> T:
    """``given`` as a part that draws a run takes it (a fact's detail, a hop's
    detail): a run is the ``Listed`` ``dotted`` gives, drawn part by part, so
    its text, which holds ``DOT``, is refused there."""

    if isinstance(given, str) and DOT in given:
        raise TypeError(f"A run reached a part that draws runs as its text, {given!r}: hand it the run itself.")
    return given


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
        return (each for _, each in self.joined())

    def __bool__(self) -> bool:
        # Construction drops empty runs, so a presence check need not flatten them.
        return bool(self.items)

    def __len__(self) -> int:
        return sum(1 for _ in self)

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


_BETWEEN: dict[Join, str] = {"dots": DOT, "spaced": " "}


@rewords
def _text(run: Listed) -> str:
    return "".join(f"{_BETWEEN[join] if at else ''}{item}" for at, (join, item) in enumerate(run.joined()))


def dotted[T](*parts: T | Listed[T] | None) -> Listed[T]:
    """Parts of one line, a dot between each, an empty one left out: the run
    a cell, a fact's line and ``{% listed %}`` draw part by part, and its
    text (``str``) where only text goes."""

    return Listed(*(part if _drawn(part) else None for part in parts))


def dotted_html(*parts: object) -> SafeString:
    """``dotted`` for markup: each part escaped unless it is markup already,
    joined by ``{% dot %}``'s mark."""

    drawn = [conditional_escape(part) for part in parts if _drawn(part)]
    return mark_safe("".join([*map(dot_after, drawn[:-1]), *drawn[-1:]]))  # noqa: S308 - each part escaped here


# The tags a drawn part closes on, its link and bold among them: the box the
# dot after it is drawn in. A box is a place a line may break even before a
# no-break space (WebKit, as CSS Text says), so a dot written after it could
# open the next line. A painted box (a pill, a chip) and a link are the
# exceptions: the dot inside would be drawn on the paint or underlined and
# pressed with the link, so it goes after it, inside whatever box holds it,
# the two held together (`.joined`, base.css). A link that ends on a name's
# box (a token) keeps the dot inside that box: a name as long as its line
# fills it, and a dot after it would open the next.
_CLOSES = ("</span>", "</a>", "</strong>")
_PAINTED = re.compile(r'\bclass="(?:pill|tag)\b')
_NAME = re.compile(r'\bclass="(?:token|whole)\b')
_MARK = DOT_MARKUP.rstrip()


def _opening(markup: str, tag: str, closing: int) -> int:
    """Where the ``tag`` element that closes at ``closing`` opens, or -1."""

    depth, at = 0, closing
    while True:
        opens = markup.rfind(f"<{tag}", 0, at)
        while opens >= 0 and markup[opens + len(tag) + 1 : opens + len(tag) + 2] not in " \n>":
            opens = markup.rfind(f"<{tag}", 0, opens)
        closes = markup.rfind(f"</{tag}>", 0, at)
        if opens < 0:
            return -1
        if closes > opens:
            depth, at = depth + 1, closes
        elif depth:
            depth, at = depth - 1, opens
        else:
            return opens


def _dot_at(markup: str, end: int) -> tuple[int, int]:
    """Where the dot after the part ending at ``end`` goes, inside its last
    box, and where the painted box or link it follows opens, or -1 where it
    follows none."""

    closers = []
    at = end
    while closing := next((tag for tag in _CLOSES if markup.endswith(tag, 0, at)), None):
        at -= len(closing)
        closers.append((at, closing[2:-1]))
    held, named = -1, False
    for start, tag in reversed(closers):
        opens = _opening(markup, tag, start)
        if opens < 0:
            return end, -1
        head = markup[opens : markup.index(">", opens)]
        kind = "painted" if _PAINTED.search(head) else "name" if _NAME.search(head) else tag
        named = named or kind == "name"
        if kind == "painted" or (kind == "a" and not named):
            at, held, named = start + len(tag) + 3, opens, False
    return at, held


def _placed(markup: str, end: int, mark: str) -> list[tuple[int, int, str]]:
    """The edits that draw the ``DOT_MARKUP`` written at ``end`` as ``mark``
    inside the box before it, then the space a line breaks at."""

    at, held = _dot_at(markup, end)
    edits = [(at, 0, mark), (end, len(DOT_MARKUP), " ")]
    if held >= 0:
        # Held to the painted box it follows, so the dot never opens a line.
        edits = [(held, 0, '<span class="joined">'), (at, 0, f"{mark}</span>"), edits[1]]
    return edits


def _edited(markup: str, edits: list[tuple[int, int, str]]) -> SafeString:
    pieces, done = [], 0
    for at, cut, text in sorted(edits, key=lambda edit: edit[0]):
        pieces += (markup[done:at], text)
        done = at + cut
    return mark_safe("".join([*pieces, markup[done:]]))  # noqa: S308 - markup already drawn, and HQ's own literal


def dot_after(drawn: str, css: str = "") -> SafeString:
    """Drawn markup with ``{% dot %}``'s dot inside its last box, then the
    space a line breaks at. ``css`` is the class the part after the dot shows
    by, so the dot hides with it."""

    markup = f"{drawn}{DOT_MARKUP}"
    return _edited(markup, _placed(markup, len(drawn), f'<span class="{css}">{_MARK}</span>' if css else _MARK))


def held_dots(markup: SafeString) -> SafeString:
    """A template's drawing, each ``{% dot %}`` in it drawn as ``dot_after``
    draws it: the tag draws its dot not knowing the part it follows."""

    found = [found.start() for found in re.finditer(re.escape(DOT_MARKUP), markup)]
    return _edited(markup, [edit for end in found for edit in _placed(markup, end, _MARK)]) if found else markup


# Where a browser breaks a line of plain words: any space but a no-break one
# (U+00A0, a figure space, a narrow no-break space).
_SPACES = re.compile(r"[^\S\xa0\u2007\u202f]+")


def longest_run(text: str) -> int:
    """The characters of the longest run of ``text`` a line never breaks inside."""

    return max(map(len, _SPACES.split(text)), default=0)
