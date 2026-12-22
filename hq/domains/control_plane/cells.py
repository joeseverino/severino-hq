"""The cells the infrastructure pages' tables share."""

from collections.abc import Iterable

from hq.platform.application.labels import Listed
from hq.platform.application.pieces import Partial
from hq.platform.application.tables import Cell, Piece


def run(values: Iterable[Cell]) -> Cell:
    """Values on one line, each after the one before it; nothing for none."""

    return Cell(parts=Listed(*values, join="spaced"))


def codes(values: Iterable[str]) -> Cell:
    """Identifiers on one line, each as a readout draws it."""

    return run(Cell(str(value), readout=True) for value in values)


def change(was: str, now: str, *, url: str = "", code: bool = False, word: str = "to") -> Cell:
    """A value and the one it leads to, as the change part draws them:
    identifiers with ``code``, the new one linked outside HQ with ``url``,
    the arrow heard as ``word``."""

    drawn = {"from": was, "to": now, "url": url, "code": code, "word": word}
    return Cell(piece=Piece(Partial.CHANGE, drawn, f"{was} {word} {now}"))
