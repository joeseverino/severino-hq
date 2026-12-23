"""Text a person wrote outside HQ, typed so every page shows it as written."""

from collections.abc import Iterable
from html import escape
from typing import Self


class Quoted(str):
    """Text a person wrote outside HQ, read where HQ reads it (a playbook's
    title and statements, an input's description, a scan's problems): the
    author's own words, shown as written however they read, and escaped on
    the page like any text. Joined only with more of them it is wrapped
    again; beside HQ's own words it is a field or item of its own, never
    one str with them.
    """

    __slots__ = ()


class Found(Quoted):
    """Where a search found a record: the record's own words, in runs, each
    with whether it is the match, which a page marks."""

    __slots__ = ("runs",)

    runs: tuple[tuple[str, bool], ...]

    def __new__(cls, runs: Iterable[tuple[str, bool]]) -> Self:
        held = tuple(runs)
        found = super().__new__(cls, "".join(text for text, _matched in held))
        found.runs = held
        return found

    def __html__(self) -> str:
        said = (f"<mark>{escape(text)}</mark>" if matched else escape(text) for text, matched in self.runs)
        return f'<span class="found">{"".join(said)}</span>'


# Where a sentence's own words leave out a text it quotes: no word, so the words either side never run together.
QUOTES = "\N{HORIZONTAL ELLIPSIS}"


def own_words(text: str) -> str:
    """What HQ says in ``text`` itself, each ``Quoted`` value left out of it."""

    if isinstance(text, Quoted):
        return QUOTES
    ours = getattr(text, "ours", None)
    return str.__str__(text) if ours is None else ours
