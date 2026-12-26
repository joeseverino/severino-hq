"""The fields several answers carry with one meaning, each said once as a named type alias.

The API document then defines each once under the alias's name
(``json_schemas``). A leaf that loads neither HQ nor pydantic, so a leaf
contract (``workflow_contracts``) can use it too.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal

from .describe import Describe

if TYPE_CHECKING:
    from pydantic import GetJsonSchemaHandler
    from pydantic_core import CoreSchema


@dataclass(frozen=True, slots=True)
class Pinned:
    """A use of an alias that holds one value of it: ``Annotated[Outcome,
    Pinned(value=True)]`` is the alias's reference with ``const`` beside it, so the
    alias says what the field is and the use says which value it always has."""

    value: Any

    def __get_pydantic_json_schema__(self, schema: CoreSchema, handler: GetJsonSchemaHandler) -> dict[str, Any]:
        return {**handler(schema), "const": self.value}


@dataclass(frozen=True, slots=True)
class DateTime:
    """A text that is an ISO 8601 date-time, said as the schema's ``format`` so a
    client parses it as one and a generator draws one."""

    def __get_pydantic_json_schema__(self, schema: CoreSchema, handler: GetJsonSchemaHandler) -> dict[str, Any]:
        return {**handler(schema), "format": "date-time"}


type Outcome = Annotated[bool, Describe("True when the answer holds `data`; false when it holds `error`.")]
# Where nothing has read it yet a use says how, by its own type: ``ObservedAt |
# None`` for null, ``ObservedAt | NotRead`` for empty.
type ObservedAt = Annotated[str, DateTime(), Describe("When it was last read from its source, an ISO 8601 date-time.")]
type NotRead = Annotated[Literal[""], Describe("Empty: nothing has read it.")]
type UpdatedAt = Annotated[str, DateTime(), Describe("When it last changed in HQ, an ISO 8601 date-time.")]
type AddedAt = Annotated[str, DateTime(), Describe("When it was added to HQ, an ISO 8601 date-time.")]
# Where what an answer names is read: a finding's evidence, a held request's fact.
type NamedPage = Annotated[
    str, Describe("The page of what it names: a path in HQ, or an outside address. Empty for none.")
]
# The one sentence a write says of what it did: every door carries it, and a
# page shows it once the write runs (``web_writes.said``).
type CallMessage = Annotated[str, Describe("What the call did, in a sentence.")]
# Never pinned to today's number: a client that read the schema before a release
# checks the answers it gets after it against that schema.
type SchemaVersion = Annotated[
    int,
    Describe("Which version of this answer's shape it is; it moves when a client must read the shape differently."),
]
# What every description of a list, a connection and a command says of who may use it.
type RequiredPermissions = Annotated[
    list[str], Describe("The permissions a caller must hold, every one of them, to use it.")
]
type Permitted = Annotated[
    bool,
    Describe(
        "Whether the caller holds every capability in `required_capabilities`. Absent when the read names no caller."
    ),
]
type WebRoute = Annotated[
    str | None,
    Describe("The page of HQ's web interface that shows it, by its route name such as `projects:list`; null for none."),
]
# A record's fields that projects, assets and content share.
type RecordSlug = Annotated[
    str, Describe("Its address in HQ, unique among records of its type: what its page and its links name it by.")
]
# A record's own page, as ``entity_link`` builds it.
type PageUrl = Annotated[str, Describe("Its page in HQ.")]
type PullUrl = Annotated[str, Describe("The pull request on GitHub.")]
type RepositoryPage = Annotated[str, Describe("The repository's page.")]
# A pull request's title, as GitHub lists it.
type PullTitle = Annotated[str, Describe("The pull request's title.")]
type PullDraft = Annotated[bool, Describe("Whether it is a draft.")]
# What an asset and an expense say of their cost alike.
type TotalCostAmount = Annotated[str, Describe("Total cost, a decimal string with two places.", examples=("12.50",))]
type DeductibleAmount = Annotated[
    str,
    Describe(
        "An estimate of what may be deducted: `total_cost` times `business_use_percentage`, "
        "rounded to the cent, as a decimal string."
    ),
]
# The records a project and an asset are each linked to alike.
type LinkedDocs = Annotated[
    list[str], Describe("The vault doc IDs of the docs linked to it, sorted, leaving out any too sensitive to share.")
]
type LinkedContent = Annotated[list[str], Describe("The slugs of the writeups and pages linked to it, sorted.")]
type LinkedExpenses = Annotated[list[int], Describe("The ids of the expenses linked to it, newest first.")]
type LinkedProjects = Annotated[list[str], Describe("The slugs of the projects it is about, sorted.")]
type LinkedAssets = Annotated[list[str], Describe("The slugs of the assets it is about, sorted.")]
# The expenses a writeup or a doc records, in the order HQ took them in.
type RecordedExpenses = Annotated[list[int], Describe("The ids of the expenses it records, oldest first.")]
# A part HQ passes on in the shape its source gave it (a provider's record, a
# policy entry as written, a reading type's record), so its keys are the
# source's and HQ names none of them. Every part HQ builds says its fields.
type AsRead = Annotated[
    dict[str, Any],
    Describe("An object in its source's own shape, passed on as HQ read it: its keys are the source's."),
]
# An item of the action queue, which HQ's own problems are too.
type Since = Annotated[
    str,
    Describe("When the matter began, an ISO 8601 date-time, where its source knows; empty when it does not."),
]
