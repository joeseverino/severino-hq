"""Showing the shape of the data without showing the data, as a viewing mode.

It substitutes *values*, never *facts*: whether a credential is connected or
something needs attention stays true, since a screenshot of a green board that
was really red is the one outcome this must never produce. The host owns the
switch and the stand-ins. A model says which of its fields hold what a stranger
must not read (``private_fields.private``), and nothing that draws one asks.

What HQ writes is never a stand-in: a command runs, and every row is written,
inside ``demo_mode.stored_values``, and the database refuses a write outside it.
"""

import hashlib
import string
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Literal, TypedDict

from .describe import Describe
from .money import quantize_money
from .record_errors import InputError
from .request import context as request_context

# The capability that switches the mode, and where a browser's session keeps it.
SET_DEMO = "appearance.demo.set"
DEMO_SESSION_KEY = "showing_demo"


# The same record shows the same stand-in every time, since a balance that
# changes on every refresh reads as a bug in the page rather than as a number.
# Fixed, and not a secret. It exists to keep a stand-in stable across restarts,
# not to keep the real value hidden: the real value never reaches these
# functions in a form the stand-in is derived from.
_SALT = "severino-hq/demo/v1"

# Neutral, unremarkable words. A stand-in should read as a plausible label and
# announce itself as fiction on a second look; anything evocative gets read as
# a real name somebody chose.
_FIRST = (
    "Amber",
    "Basalt",
    "Cedar",
    "Dover",
    "Ember",
    "Fenwick",
    "Garnet",
    "Harrow",
    "Indigo",
    "Juniper",
    "Kestrel",
    "Larkin",
    "Marlow",
    "Norwood",
    "Onyx",
    "Pembroke",
    "Quarry",
    "Rowan",
    "Sable",
    "Thistle",
    "Umber",
    "Vesper",
)
_SECOND = (
    "Bridge",
    "Cove",
    "Drift",
    "Field",
    "Gate",
    "Hollow",
    "Ridge",
    "Row",
    "Shore",
    "Terrace",
    "Vale",
    "Way",
    "Wharf",
    "Yard",
)


def _fraction(key: str, stream: str = "") -> float:
    """A stable 0–1 from a record's key, and nothing derived from its value."""

    digest = hashlib.sha256(f"{_SALT}/{stream}/{key}".encode()).hexdigest()
    return int(digest[:12], 16) / float(16**12)


# The most figures a stand-in has. A stand-in of the real size says how large
# the real amount is, and for money that is most of what there is to know: a
# five-figure stand-in for a five-figure balance reads as plausibly the real
# one. Capped, a demo shows amounts nobody would take for anybody's.
DEMO_MAX_DIGITS = 4


def amount_for(real: Decimal, key: str) -> Decimal:
    """A stand-in amount of ``real``'s sign.

    A small one keeps its size, because the shape of a page depends on it: a
    coffee replaced by a salary reads as broken. One of ``DEMO_MAX_DIGITS``
    figures or more is shown at that many, so the stand-in says only "a
    thousand or more" about what it replaced.
    """

    size = abs(real)
    if size < 1:
        return quantize_money(Decimal(0))
    digits = min(len(str(int(size))), DEMO_MAX_DIGITS)
    floor = Decimal(10) ** (digits - 1)
    span = floor * 9
    stand_in = floor + (span * Decimal(str(_fraction(key, "amount"))))
    return quantize_money(-stand_in if real < 0 else stand_in)


def name_for(key: str) -> str:
    """The stand-in for the name kept under ``key``.

    Two neutral words, since a partially masked name is still a name, and
    reading half of one is how somebody works out the other half.
    """

    first = _FIRST[int(_fraction(key, "first") * len(_FIRST)) % len(_FIRST)]
    second = _SECOND[int(_fraction(key, "second") * len(_SECOND)) % len(_SECOND)]
    return f"{first} {second}"


_SENTENCES = (
    "Kept for the yearly review.",
    "Replaces the older one.",
    "Set up over a weekend.",
    "Worth another look in spring.",
    "Agreed by phone.",
)


def sentence_for(key: str) -> str:
    """The stand-in for words somebody wrote."""

    return _SENTENCES[int(_fraction(key, "sentence") * len(_SENTENCES)) % len(_SENTENCES)]


def identifier_for(real: str, key: str) -> str:
    """A stand-in of ``real``'s shape: each letter and digit another, and the marks between them kept."""

    def other(character: str, drawn: int) -> str:
        if character.isdigit():
            return string.digits[drawn % 10]
        if not character.isalpha():
            return character
        letter = string.ascii_lowercase[drawn % 26]
        return letter.upper() if character.isupper() else letter

    digest = hashlib.shake_256(f"{_SALT}/identifier/{key}".encode()).digest(len(real))
    return "".join(map(other, real, digest, strict=True))


@dataclass(frozen=True, slots=True)
class DemoCommand:
    """Whether this browser shows stand-in values."""

    showing: Annotated[bool, Describe(api="Whether this browser shows stand-in values in place of real ones.")]


class DemoSet(TypedDict):
    """Whether this browser shows stand-in values, as the call left it."""

    ok: Literal[True]
    showing: Annotated[bool, Describe("Whether this browser now shows stand-in values.")]
    message: Annotated[str, Describe("Whether demo data is on or off now.")]


def switched_on() -> bool:
    """Whether this browser's demo data is on, as the menu's switch draws it: a
    saved copy's is, though its example data has nothing to stand in for."""

    return getattr(request_context.current(), "showing_demo", False)


def set_demo(command: DemoCommand) -> DemoSet:
    """Set, not cycle, so a repeated request cannot undo itself.

    The session is all it writes, so the runner's record of the act is its
    only trace, kept because an operator who forgets the mode is on can
    screenshot fiction and file it as fact.
    """

    session = getattr(request_context.current(), "session", None)
    if session is None:
        raise InputError("Demo data belongs to one browser: switch it from HQ's pages.")
    session[DEMO_SESSION_KEY] = command.showing
    return {"ok": True, "showing": command.showing, "message": "Demo mode on" if command.showing else "Demo mode off"}
