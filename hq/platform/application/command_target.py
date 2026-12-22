"""What a command acts on, declared once beside the kind of record it is."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db.models import BigIntegerField, Model

from .command_fields import REGISTERED_CLIENT_ID
from .labels import capfirst
from .record_errors import RecordNotFound, Sentence, worded
lazy from .ui import ended

if TYPE_CHECKING:
    from .security import Capability

# What every handler takes the record it acts on as.
CURRENT = "current"

# What an integer target may be sent as besides a number: the digits of an
# id, a digit fewer than the most a record's id may be, so every one is an id
# the number form takes.
INTEGER_TARGET = rf"^[1-9][0-9]{{0,{len(str(BigIntegerField.MAX_BIGINT)) - 2}}}$"


@dataclass(frozen=True, slots=True)
class TargetKind:
    """What a call names a record by, in words, and the pattern a text one
    matches whole, which every door refuses the rest by and the API document states."""

    words: Sentence
    pattern: str = ""


TARGET_KINDS: dict[str, TargetKind] = {
    "slug": TargetKind("slug"),
    "doc_id": TargetKind("doc ID"),
    "integer": TargetKind("ID", INTEGER_TARGET),
    "key": TargetKind("key"),
    "client_id": TargetKind("client ID", REGISTERED_CLIENT_ID),
}


@dataclass(frozen=True, slots=True, kw_only=True)
class Target[Record]:
    """A kind of record commands act on: its ``noun`` ("Worker"), and
    ``find``, which reads the one a call names, or None.

    Everything a command says of its target is derived here: its label, its
    help, the records its form offers and the refusal of a name nothing has.
    The runner finds the record once the caller may run the command, and hands
    it to the handler, and to what measures a held call, as ``current``.
    """

    noun: Sentence
    find: Callable[[Any], Record | None]
    # What a call sends: a key of ``TARGET_KINDS``, and its words where the
    # kind's own say less ("script name").
    sent_as: str = "key"
    named_by: Sentence = worded("")
    # The resource that lists its records, and which of them a command takes.
    resource: str | None = None
    query: tuple[tuple[str, str | int | float | bool], ...] = ()
    # The name of each, for a kind no resource lists, offered to a reader who
    # holds ``reads``, or may read HQ at all where it says none.
    names: Callable[[], Iterable[str]] | None = None
    reads: Capability | str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "named_by", self.named_by or TARGET_KINDS[self.sent_as].words)

    @property
    def label(self) -> str:
        return capfirst(self.noun)

    @property
    def help(self) -> str:
        return ended(f"The {self.noun}, by its {self.named_by}")

    def record(self, name: str | int) -> Record:
        """The record ``name`` names, refused as not found where there is none."""

        if (found := self.find(name)) is None:
            raise RecordNotFound(f"HQ holds no {self.noun} by that {self.named_by}.")
        return found


def stored[Row: Model](model: type[Row], lookup: str = "pk", **only: Any) -> Callable[[str | int], Row | None]:
    """A ``Target.find`` over ``model``'s rows, ``only`` those it says, by
    ``lookup``; a name the column cannot hold names none."""

    def find(name: str | int) -> Row | None:
        try:
            return model._default_manager.get(**{**only, lookup: name})
        except ObjectDoesNotExist, ValidationError, ValueError:
            return None

    return find
