"""The registry's enumerations a bridge message's member is typed with.

Each alias is filed under its registry component's name, so a message that
uses one refers to the component ``bridge_registry`` writes. Their values
are read when a schema or a validator is first built.
"""

from collections.abc import Collection
from typing import Annotated

from pydantic import AfterValidator
from pydantic_core import PydanticCustomError

lazy from .provider_adapters.contracts import FAILURES, REFUSALS


def among(names: Collection[str]) -> AfterValidator:
    """A value held to ``names``, refused in the words an enumeration's refusal takes."""

    def held(value: str) -> str:
        if value not in names:
            listed = ", ".join(repr(name) for name in sorted(names))
            raise PydanticCustomError("enum", "Input should be {expected}", {"expected": listed})
        return value

    return AfterValidator(held)


# A message's member that is one of the registry's enumerations is typed with
# the alias filed under its name, so the message refers to the registry's.
type ResourceKind = str
type ConnectionProvider = str
type JobState = str
type FailureClass = Annotated[str, among(("", *FAILURES))]
type Refusal = Annotated[str, among(("", *REFUSALS))]
