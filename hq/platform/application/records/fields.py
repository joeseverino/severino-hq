"""The fields several record commands declare alike, each said once.

Each is a named type alias, so every schema that takes one (a command's,
the API document's) writes its definition once under the alias's name and
each use as a reference to it, with that use's default beside the reference.
A field only one record declares is declared there, where it means what it
says.
"""

from collections.abc import Iterable
from decimal import Decimal
from typing import Annotated, Any, Literal

from django.db.models import BigIntegerField
from pydantic import Field

from ..command_fields import Day, Describe

# A record's id, as every input that names one takes it: from 1 to the most a
# BigAutoField holds, which is SQLite's integer, so one past it is refused as
# invalid before it reaches the database. The one plain alias here: a call's
# target is one, and a door copies the target's schema whole, so each schema
# says the bounds where it stands rather than by a reference.
MOST_INTEGER = BigIntegerField.MAX_BIGINT
RecordId = Annotated[int, Field(ge=1, le=MOST_INTEGER)]
type Notes = Annotated[str, Describe(api="Anything else worth keeping.")]
type Slug = Annotated[str, Describe("Its address in HQ; blank derives one from the name.")]
type TotalCost = Annotated[Decimal, Describe(api="What it cost in all.")]
type PublishedAt = Annotated[Day | None, Describe(api="When it was published. Null when it is not.")]
type PublishedUrl = Annotated[str, Describe(api="Where it is published. Empty for none.")]


def one_of(choices: Iterable[Any], *, blank: bool = False) -> Any:
    """The ``Literal`` of a model's choices (``(value, label)`` pairs or bare
    values), so the schema says the set as its ``enum``; ``blank`` adds the
    empty value a field left unset holds. Built from the declaration, a type
    checker reads it as a value, so it is typed ``Any``."""

    values = [choice[0] if isinstance(choice, tuple) else choice for choice in choices]
    return Literal[tuple([""] * blank + values)]
