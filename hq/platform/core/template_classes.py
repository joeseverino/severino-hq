"""The classes a template writes, and those any template may."""

import re
from collections.abc import Iterator

from hq.platform.application.interface_text import TEMPLATE_COMMENT

# The layout classes no part owns, which any template may write; with each
# part's ``public_classes``, the classes an extension may write. A class
# missing from both is the host's to add, never the extension's to invent.
CLASSES = (
    "actions-col",
    "cell-whole",
    "compact",
    "count",
    "danger",
    "date-col",
    "eyebrow",
    "ghost",
    "glyph",
    "help",
    "inline",
    "key-col",
    "keyboard-only",
    "narrow-more",
    "narrow-only",
    "optional-col",
    "page-lede",
    "primary",
    "prose",
    "row-below",
    "row-gutter",
    "row-more",
    "section-foot",
    "swatch",
    "swatch-key",
    "table-scroll",
    "tone-attention",
    "tone-good",
    "tone-neutral",
    "tone-serious",
    "visually-hidden",
    "wide-only",
)

_VARIABLE = re.compile(r"\{\{.*?\}\}", re.DOTALL)
_BLOCK = re.compile(r"\{%.*?%\}", re.DOTALL)
_CLASS_ATTRIBUTE = re.compile(r'\bclass="([^"]*)"')
# A tag's option that hands it class names (``css``, ``link_css``).
_CLASS_OPTION = re.compile(r"""\b(?:\w+_)?css=(["'])(.*?)\1""")
_PREFIX = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*-")


def _blanked(pattern: re.Pattern[str], mark: str, text: str) -> str:
    """Each match as one mark, keeping its line breaks so lines still count."""

    return pattern.sub(lambda match: mark + "\n" * match.group().count("\n"), text)


def _named(pieces: list[str], built: bool) -> Iterator[str]:
    if not built:
        if pieces[0]:
            yield pieces[0]
    elif _PREFIX.fullmatch(pieces[0]):
        yield f"{pieces[0]}*"


def _words(value: str) -> Iterator[str]:
    """The class names in one attribute, ``\\0`` marking a variable and ``\\1`` a tag.

    A variable is decided at render time, so a word joined to one is built
    (``tone-{{ tone }}``, named ``tone-*``). A tag only chooses which words
    are written, so it ends the word before it and starts the one after,
    unless a hyphen joins the word across it (``tone-{% if a %}ok{% endif %}``),
    which is built too.
    """

    for word in value.split():
        pieces = re.split("([\0\1])", word)
        name, built = [pieces[0]], False
        for mark, piece in zip(pieces[1::2], pieces[2::2], strict=True):
            if mark == "\0" or name[-1].endswith("-") or piece.startswith("-"):
                name.append(piece)
                built = True
            else:
                yield from _named(name, built)
                name, built = [piece], False
        yield from _named(name, built)


def class_words(text: str) -> list[tuple[int, str]]:
    """``(line, name)`` for each class a template writes outside its comments:
    in a class attribute, or as a tag's ``css`` option. A class built at
    render time is named by its prefix and ``*``.

    The one reader of a template's classes, for the host's pages and an
    extension's alike, so what one is refused the other is too.
    """

    text = _blanked(TEMPLATE_COMMENT, "", text)
    found = [
        (text.count("\n", 0, tag.start()) + 1, word)
        for tag in _BLOCK.finditer(text)
        for option in _CLASS_OPTION.finditer(tag.group())
        for word in option.group(2).split()
    ]
    markup = _blanked(_BLOCK, "\1", _blanked(_VARIABLE, "\0", text))
    found += [
        (markup.count("\n", 0, attribute.start()) + 1, word)
        for attribute in _CLASS_ATTRIBUTE.finditer(markup)
        for word in _words(attribute.group(1))
    ]
    return found
