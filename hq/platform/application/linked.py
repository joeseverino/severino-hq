"""Words that name another page, carrying its address.

A leaf, importing nothing, so any answer can hold them where words go.
"""

from typing import Self


class Linked(str):
    """Words that name a page, with its address: plain words wherever words
    alone are read (an answer's JSON, a title), and linked where a page draws
    them, as a refused press's panel links the run in its way."""

    href: str

    # ``href`` has a default, so a copy (``dataclasses.asdict``) rebuilds the
    # words before it restores the address.
    def __new__(cls, words: str, href: str = "") -> Self:
        linked = super().__new__(cls, words)
        linked.href = href
        return linked
