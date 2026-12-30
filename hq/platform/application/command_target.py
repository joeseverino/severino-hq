"""What a command acts on, declared once beside the kind of record it is."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db.models import FETCH_PEERS, BigIntegerField, Model, QuerySet

from .command_fields import REGISTERED_CLIENT_ID
from .labels import capfirst
from .projection import projected
from .record_errors import Sentence, missing, worded
lazy from .ui import ended

if TYPE_CHECKING:
    from .security import Capability, Principal
    from .tables import Fact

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

    A press is judged on ``drawn``'s record, which says only how it is drawn:
    the command reads its own by ``find``, and again under its lock.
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
    # What one holds now, by command field, for a kind no resource's detail says it of.
    holds: Callable[[Record], Mapping[str, Any]] | None = None
    # What the command's page says beside the one it is opened for.
    beside: Callable[[Record], tuple[Fact, ...]] | None = None
    # What a person calls one, where that is not its ``str``.
    called: Callable[[Record], str] | None = None
    # What tells one from another of its name in a list; what a call names it by, where it says none.
    apart: Callable[[Record], str] | None = None
    # ``find`` from a read the answer shares, for one that is not ``stored``'s and reads each name alone.
    shared: Callable[[Any], Record | None] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "named_by", self.named_by or TARGET_KINDS[self.sent_as].words)

    @property
    def kinds(self) -> tuple[str, ...]:
        """The kinds of declaration it takes, where it takes only some."""

        return tuple(
            str(asked) for name, asked in self.query if name in ("kind", "kinds") for asked in str(asked).split(",")
        )

    @property
    def label(self) -> str:
        return capfirst(self.noun)

    @property
    def help(self) -> str:
        return ended(f"The {self.noun}, by its {self.named_by}")

    @property
    def dated(self) -> bool:
        """Whether its records keep the ``updated_at`` a caller's stale-write token is compared with."""

        return isinstance(self.find, Stored) and hasattr(self.find.model, "updated_at")

    def name_of(self, record: Record) -> str:
        """What a person calls ``record``."""

        return self.called(record) if self.called is not None else str(record)

    def drawn(self, name: str | int) -> Record | None:
        """The record a press names, from one read however many rows draw a press."""

        find = self.find.among if isinstance(self.find, Stored) else self.find
        return (self.shared or find)(name)

    def record(self, name: str | int, *, drawn: bool = False) -> Record:
        """The record ``name`` names, refused as not found where there is none; for a page, as ``drawn``."""

        if (found := (self.drawn if drawn else self.find)(name)) is None:
            raise missing(self.noun, self.named_by)
        return found


@dataclass(frozen=True, slots=True, kw_only=True)
class Addressed[Record]:
    """What a command with no target acts on, which its own fields name (a
    pull request by its repository and number): ``find`` reads it from them as
    an address spells them, or None, refused in ``missing``.

    Its handler takes it as ``current``, as one takes a target's record.
    """

    find: Callable[[Mapping[str, Any]], Record | None]
    missing: Sentence = worded("")
    # The fields that name it: a press that leaves one to its form is judged on nothing yet.
    by: tuple[str, ...] = ()
    # Whether a caller may act on it; one who may not is told it is missing.
    may: Callable[[Record, Principal], bool] | None = None
    # ``find`` from a read the answer shares, for a press drawn on many rows.
    shared: Callable[[Mapping[str, Any]], Record | None] | None = None

    def record(
        self, fields: Mapping[str, Any], asker: Principal | None = None, *, drawn: bool = False
    ) -> Record | None:
        """The record ``fields`` names, None for one there is not or ``asker`` may not act on;
        for a press ``drawn``, from one read however many rows draw it."""

        found = ((self.shared if drawn else None) or self.find)(fields)
        if found is None or (asker is not None and self.may is not None and not self.may(found, asker)):
            return None
        return found


@dataclass(frozen=True, slots=True)
class Stored[Row: Model]:
    """A ``Target.find`` over a model's rows (``stored``)."""

    model: type[Row]
    lookup: str
    only: Mapping[str, Any]

    def __call__(self, name: str | int) -> Row | None:
        try:
            return self.model._default_manager.get(**{**self.only, self.lookup: name})
        except ObjectDoesNotExist, ValidationError, ValueError:
            return None

    def rows(self) -> QuerySet[Row]:
        """Every row it may name."""

        return self.model._default_manager.filter(**self.only)

    def among(self, name: str | int) -> Row | None:
        """The row ``name`` names, from the one read of them all."""

        return _rows(self).get(str(name))


@projected
def _rows[Row: Model](found_by: Stored[Row]) -> dict[str, Row]:
    rows = found_by.rows().fetch_mode(FETCH_PEERS)
    return {str(getattr(row, found_by.lookup)): row for row in rows}


def stored[Row: Model](model: type[Row], lookup: str = "pk", **only: Any) -> Stored[Row]:
    """A ``Target.find`` over ``model``'s rows, ``only`` those it says, by
    ``lookup``; a name the column cannot hold names none."""

    return Stored(model, lookup, frozendict(only))
