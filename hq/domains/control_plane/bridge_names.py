"""The registry's enumerations a bridge message's member is typed with.

Each alias is filed under its registry component's name, so a message that
uses one refers to the component ``bridge_registry`` writes. Their values
are read when a schema or a validator is first built.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import GetCoreSchemaHandler
from pydantic_core import CoreSchema, PydanticCustomError, core_schema

lazy from .provider_adapters.contracts import FAILURES, REFUSALS


@dataclass(frozen=True, slots=True)
class Enumeration:
    """A registry enumeration a message's member is held to, declared once:
    its values, refused outside them in the words an enumeration's refusal
    takes, and the description and constant prefix ``bridge_registry``
    writes its component with."""

    description: str
    values: Callable[[], Iterable[str]]
    prefix: str
    blank: str = ""

    def __get_pydantic_core_schema__(self, source: Any, handler: GetCoreSchemaHandler) -> CoreSchema:
        names = frozenset(self.values())
        listed = ", ".join(repr(name) for name in sorted(names))

        def held(value: str) -> str:
            if value not in names:
                raise PydanticCustomError("enum", "Input should be {expected}", {"expected": listed})
            return value

        return core_schema.no_info_after_validator_function(held, handler(source))


FAILURE_CLASS = Enumeration(
    "Why a read got no usable answer: refused, the wrong service answered, or nothing answered. Empty when "
    "unclassified.",
    lambda: ("", *FAILURES),
    "FailureClass",
    blank="FailureClassUnclassified",
)
REFUSAL = Enumeration(
    "Why a provider refused a read: the credential itself, or one permission it lacks. Empty when the reason is "
    "unclassified.",
    lambda: ("", *REFUSALS),
    "Refusal",
    blank="RefusalUnclassified",
)

# A message's member that is one of the registry's enumerations is typed with
# the alias filed under its name, so the message refers to the registry's.
type ResourceKind = str
type ConnectionProvider = str
type JobState = str
type FailureClass = Annotated[str, FAILURE_CLASS]
type Refusal = Annotated[str, REFUSAL]
