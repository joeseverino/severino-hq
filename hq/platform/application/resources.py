"""Discoverable, authorized read resources shared by every HQ adapter."""

import re
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, Literal, NotRequired, TypedDict, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    with_config,
)
from pydantic_core import to_json

from .answer_fields import Permitted, RequiredPermissions, SchemaVersion
from .contracts import Closed
from .describe import Describe
from .field_masks import FieldMaskRefusal, Fields, field_paths, kept_fields, selected
from .input_errors import pydantic_refusal
from .integration_specs import PAGE_FIELD, SEARCH_FIELD, SORT_FIELD, ResourceSpec, typed_keys
from .integration_validation import required_capability_names
from .integrations import held_graph
from .json_schemas import narrowed, sent_schema
from .projection import MAX_PAGE_SIZE, PageScope, answering, paging
from .record_errors import HostRefusal, RecordNotFound
from .refusal_status import next_call
from .resource_refusals import (
    FOUND_BY,
    ResourceError,
    UnsupportedResourceOperation,
    missed,
    undetailed,
    unknown,
    unlisted,
)
from .search_contracts import SearchDefinition
from .security import Capability, Principal
lazy from .search import apply_search

if TYPE_CHECKING:
    from .record_errors import Sentence


class ResourceQuery(Closed):
    """Base for list inputs: unknown fields are always programmer errors."""


def limit_words(most: int, *, paged: bool) -> str:
    """What a list query's ``limit`` says, its bound from the value it is checked by."""

    return (
        f"Records per page, 1 to {most}; `page` reads the next ones."
        if paged
        else f"How many records to return, 1 to {most}, first by the list's own ranking."
    )


# Each list's ``limit`` is a named alias, so the API document writes it once
# for every query that takes it; a query whose default differs takes an alias
# of its own, since the parameter the document writes carries the default.
# The fields every paged list takes:
type PageLimit = Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE, description=limit_words(MAX_PAGE_SIZE, paged=True))]
# A list its handler derives whole takes the same bound, and without it is answered whole.
type WholeLimit = Annotated[
    int,
    Field(ge=1, le=MAX_PAGE_SIZE, description=f"Records per page, 1 to {MAX_PAGE_SIZE}. Absent, every one."),
]
# A page past any list HQ holds is still one whose first row a database can count to.
type PageNumber = Annotated[
    int,
    Field(
        ge=1,
        le=1_000_000,
        description="Which page to read, 1 first, each `limit` records long; each page names the pages beside it.",
    ),
]


# What a list's own ``status`` and ``query`` narrow by, wherever a query declares them.
STATUS_FILTER = "Only the records in this status; absent, every status."
TEXT_FILTER = "Only the records whose text holds this, ignoring case; absent, every record."
# The ``query`` of a kind that declares its search, which looks it up there.
type SearchText = Annotated[
    str | None,
    Field(
        description="Only the records a search for this finds, the best match first unless a sort is asked; absent, "
        "every record."
    ),
]
# A ranked list's ``limit``: the deployment-wide ceiling, declared so a caller
# reads it in the schema and a page past it is refused rather than quietly cut.
type TopLimit = Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE, description=limit_words(MAX_PAGE_SIZE, paged=False))]


# The fields that page a list rather than narrow it: MCP's list_resource
# takes them beside its filters, and a listing describes them apart from its
# filters, as its ``paging``.
PAGING = frozenset({"limit", PAGE_FIELD})


def list_filters(query: type[BaseModel]) -> tuple[str, ...]:
    """What a list query narrows by: every field but the ones that page it."""

    return tuple(name for name in query.model_fields if name not in PAGING)


class TopQuery(ResourceQuery):
    """A list's first ``limit`` by its own ranking, which a read narrows rather than pages past."""

    limit: TopLimit = 50


class BoundedQuery(TopQuery):
    """A list read one page at a time, every row reached by following each page's ``next``."""

    limit: PageLimit = 50
    page: PageNumber = 1


def one_of(values: Iterable[str]) -> Any:
    """A ``Literal`` of ``values``, taken from where they are declared: a query
    field typed by it lists them as its schema's enum and refuses any other,
    naming the field.

    Built at run time, so a query model declares such a field through
    ``create_model``: a type checker reads a ``Literal`` only from literals.
    """

    chosen = tuple(dict.fromkeys(values))
    if not chosen:
        raise ValueError("A choice needs at least one value to choose.")
    return Literal[chosen]


def several_like(character: str, longest: int) -> str:
    """The pattern of values sent comma-separated, each of ``character`` and
    up to ``longest`` of them: for a filter whose values are read, which
    ``several_of`` cannot list."""

    one = f"{character}{{1,{longest}}}"
    return f"^{one}(?:,{one})*$"


def several_of(values: Iterable[str]) -> str:
    """The pattern of a comma-separated text whose every part is one of
    ``values``: a query field held to it lists them in its schema and refuses
    any other part, as ``one_of`` does for one. It takes as many parts as
    there are values, enough to ask for every one."""

    chosen = tuple(dict.fromkeys(values))
    either = "|".join(re.escape(value) for value in chosen)
    return rf"^(?:{either})(?:,(?:{either})){{0,{len(chosen) - 1}}}$"


class EmptyQuery(ResourceQuery):
    pass


class InvalidResourceInput(ResourceError):
    """Input a resource's read refused, said once for every door: each field
    that was wrong and why, the filters its kind's list takes, and the call
    that says each one's type, so the next call can be right."""

    def __init__(self, name: str, errors: Iterable[Mapping[str, Any]]) -> None:
        refusal = pydantic_refusal(name, errors)
        spec = resource_registry().get(name)
        details: dict[str, Any] = {"errors": refusal.details, "next": next_call("describe_resources", name=name)}
        if spec is not None and spec.listing:
            details["filters"] = list(list_filters(spec.listing.query))
        # HQ's words, quoting the name asked for.
        super().__init__(cast("Sentence", refusal.message))
        self.details = details


def _held(spec: ResourceSpec, principal: Principal) -> list[object]:
    """The identifiers on the first page of ``spec``'s list read as
    ``principal``, so a miss never names a record the caller could not list."""

    if not (spec.listing and spec.identifier):
        return []
    try:
        page = list_resource(spec.name, {"limit": MAX_PAGE_SIZE}, principal=principal, fields=[spec.identifier])
    except HostRefusal, ResourceError:
        # A list that needs a filter only the caller can choose, or whose
        # rows do not carry the identifier, holds no candidates.
        return []
    return [item[spec.identifier] for item in page["items"] if spec.identifier in item]


# Each resource tool, and the refusal of a resource that does not serve its read.
_TOOL_READS: dict[str, Callable[[ResourceSpec], UnsupportedResourceOperation | None]] = {
    "describe_resources": lambda _spec: None,
    "list_resource": lambda spec: None if spec.listing else unlisted(spec),
    "get_resource": lambda spec: None if spec.detail and spec.identifier else undetailed(spec),
}


def name_refusal(tool: str, name: object) -> HostRefusal | None:
    """What ``tool`` raises for a resource ``name`` it cannot read, for a door
    that checks the name first; None for any other tool or a name not a string."""

    if tool not in _TOOL_READS or not isinstance(name, str):
        return None
    spec = resource_registry().get(name)
    return unknown(name, resource_registry()) if spec is None else _TOOL_READS[tool](spec)


def resource_registry() -> dict[str, ResourceSpec]:
    return dict(held_graph().resources)


def resource_search_definitions() -> tuple[SearchDefinition, ...]:
    return tuple(held_graph().search.values())


def resource_search_capabilities() -> dict[str, tuple[Capability | str, ...]]:
    return {spec.search.scope: spec.required_capabilities for spec in held_graph().resources.values() if spec.search}


# Every top-level field a mask over a resource's records may name, which a read
# of that one resource lists, so a call names them right the first time.
type AllFields = Annotated[
    list[str],
    Describe(
        "Every field a record here holds, each a name `fields` may keep; a dot after one keeps a part inside it. "
        "Only in a read of this one resource."
    ),
]


class ListOperation(TypedDict):
    """How a resource is listed, where it can be."""

    filters: Annotated[
        list[str],
        Describe(
            "The fields a listing narrows by, without `limit` and `page`, which page it; `describe_resources` "
            "given this name says each one's type and choices."
        ),
    ]
    fields: NotRequired[Annotated[list[str], Describe("The fields each item keeps unless the caller names its own.")]]
    all_fields: NotRequired[AllFields]
    query_schema: NotRequired[
        Annotated[
            dict[str, Any],
            Describe(
                "The JSON Schema of the `filters` a listing takes, each one's type and choices; only in a read of "
                "this one resource."
            ),
        ]
    ]
    paging: NotRequired[
        Annotated[
            dict[str, Any],
            Describe(
                "The JSON Schema of `limit`, with the most it may ask for, and `page`, where the list takes them: "
                "`list_resource` takes each as an argument of its own beside `filters`, and the machine API as a "
                "query parameter beside them. Only in a read of this one resource."
            ),
        ]
    ]


class GetOperation(TypedDict):
    """How one record of a resource is read, where it can be."""

    identifier: Annotated[str, Describe("The field of a record that `get_resource` finds it by.")]
    all_fields: NotRequired[AllFields]


class SearchOperation(TypedDict):
    """How a resource is searched, where it can be."""

    scope: Annotated[str, Describe("The name search takes to look only in this resource.")]


class ResourceOperations(TypedDict):
    """What can be done with a resource: each read it serves, or null."""

    list: ListOperation | None
    get: GetOperation | None
    search: SearchOperation | None


class ResourceDescription(TypedDict):
    """One registry entry as every adapter describes it."""

    name: Annotated[str, Describe("The resource's name, which `list_resource` and `get_resource` take.")]
    label: Annotated[str, Describe("The name a page gives the resource.")]
    summary: Annotated[str, Describe("What the resource holds, in a sentence.")]
    required_capabilities: NotRequired[RequiredPermissions]
    operations: ResourceOperations
    permitted: NotRequired[Permitted]


# The shape describe_resources answers in; it moves when that shape does.
RESOURCES_SCHEMA_VERSION = 6


class ResourceCatalog(TypedDict):
    """What ``describe_resources`` answers."""

    schema_version: SchemaVersion
    resources: Annotated[list[ResourceDescription], Describe("Each resource asked for: every one, or the one named.")]


def describe_resources(*, principal: Principal | None = None, name: str | None = None) -> ResourceCatalog:
    """Every resource HQ serves and its operations, each list by the fields it
    narrows by; or, given ``name``, that one resource with the permissions it
    requires and its list's whole query schema. Given ``principal``, each entry says whether it is
    ``permitted``, by the rule its read refuses by."""

    if name is not None:
        return {
            "schema_version": RESOURCES_SCHEMA_VERSION,
            "resources": [_described(_resource(name), principal, whole=True)],
        }
    described = [_described(spec, principal, whole=False) for spec in held_graph().resources.values()]
    return {"schema_version": RESOURCES_SCHEMA_VERSION, "resources": described}


def _listing(spec: ResourceSpec, *, whole: bool) -> ListOperation | None:
    if not spec.listing:
        return None
    listing: ListOperation = {"filters": list(list_filters(spec.listing.query))}
    if whole:
        listing["fields"] = list(spec.listing.fields)
        listing["all_fields"] = _top_level(spec, listed=True)
        schema = sent_schema(spec.listing.query)
        properties = schema.get("properties", {})
        listing["query_schema"] = narrowed(schema, properties.keys() - PAGING)
        if PAGING & properties.keys():
            listing["paging"] = narrowed(schema, PAGING)
    return listing


def _getting(spec: ResourceSpec, *, whole: bool) -> GetOperation | None:
    if not spec.identifier:
        return None
    getting: GetOperation = {"identifier": spec.identifier}
    if whole and (named := _top_level(spec, listed=False)):
        getting["all_fields"] = named
    return getting


def _top_level(spec: ResourceSpec, *, listed: bool) -> list[str]:
    return [path for path in mask_paths(spec, listed=listed) if "." not in path]


def _described(spec: ResourceSpec, principal: Principal | None, *, whole: bool) -> ResourceDescription:
    entry: ResourceDescription = {
        "name": spec.name,
        "label": spec.label,
        "summary": spec.summary,
        "operations": {
            "list": _listing(spec, whole=whole),
            "get": _getting(spec, whole=whole),
            "search": ({"scope": spec.search.scope} if spec.search else None),
        },
    }
    if whole:
        entry["required_capabilities"] = list(required_capability_names(spec))
    if principal is not None:
        entry["permitted"] = readable(spec, principal)
    return entry


def _resource(name: str) -> ResourceSpec:
    try:
        return resource_registry()[name]
    except KeyError as exc:
        raise unknown(name, resource_registry()) from exc


def readable(spec: ResourceSpec, principal: Principal) -> bool:
    """Whether ``principal`` may read ``spec`` (``Requires.permitted_to``), for an adapter, which asks no permission itself."""

    return spec.permitted_to(principal)


def _caller(spec: ResourceSpec, principal: Principal) -> dict[str, Principal]:
    return {"principal": principal} if spec.pass_principal else {}


def list_resource(
    name: str,
    query: dict[str, Any] | None = None,
    *,
    principal: Principal,
    strict: bool = True,
    fields: Fields | None = None,
) -> ResourceCollection:
    """One page of a resource; ``fields`` is a field mask read in each item,
    ``["*"]`` the whole item, and none its kind's ``ListRead.fields``."""

    spec = _resource(name)
    spec.authorize(principal)
    if spec.listing is None:
        raise unlisted(spec)
    read = spec.listing
    try:
        # Read as JSON, the form every caller sends it in, as a record's
        # identifier is: a strict day is its text there.
        parsed = read.query.model_validate_json(to_json(query or {}), strict=strict)
    except ValidationError as exc:
        raise InvalidResourceInput(name, exc.errors()) from exc
    asked = parsed.model_dump()
    around = {field: asked.pop(field, None) for field in spec.read_around}
    # A searched kind's text is its search scope's, which ranks what it finds.
    text = around.get(SEARCH_FIELD)
    searched = (
        partial(apply_search, scope=spec.search.scope, query=text, principal=principal)
        if spec.search and text
        else None
    )
    scope = PageScope(
        around[PAGE_FIELD] or 1,
        searched,
        read.ordering(around.get(SORT_FIELD)),
        read.sorts[0].ordering if read.sorts else (),
        read.counted,
        read.keeps(around, searched=searched is not None),
        read.totals,
        PAGE_FIELD in type(parsed).model_fields,
        around.get("limit"),
    )
    # Each item holds only what its type declares, whatever its handler built,
    # and by default only its kind's fields of that, derived only for those.
    kept = frozenset(read.fields if fields is None else typed_keys(read.item))
    if fields is not None and (masked := kept_fields(fields, mask_paths(spec, listed=True))) is not None:
        kept &= masked
    with paging(scope), answering(read.item, kept):
        result = read.reader(**asked, **_caller(spec, principal))
    # Every list's page is cut by ``page_of``, which says where it stands.
    if not scope.claimed:
        raise RuntimeError(f"Resource {name!r} list handler never cut its page through page_of.")
    invalid = RuntimeError(f"Resource {name!r} list handler returned an invalid collection.")
    try:
        page = _ANSWERED.validate_python(result, strict=True)
    except ValidationError:
        raise invalid from None
    if page["count"] != len(page["items"]):
        raise invalid
    items = [{key: value for key, value in item.items() if key in kept} for item in page["items"]]
    if fields is not None:
        items = _masked(spec, items, fields, listed=True)
    return {**page, "items": items}


def every_item(
    name: str, *, principal: Principal, fields: Fields | None = None, query: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Every item of a resource's list that ``query``'s filters keep, read
    page after page through ``list_resource`` at its largest page: what a web
    page drawing the whole list shows."""

    query = {**(query or {}), "limit": MAX_PAGE_SIZE}
    items: list[dict[str, Any]] = []
    while True:
        page = list_resource(name, query, principal=principal, strict=False, fields=fields)
        items.extend(page["items"])
        if page["next"] is None:
            return items
        query = {**query, PAGE_FIELD: page["next"]}


class PagePosition(TypedDict):
    """Where a page of a list stands among the others."""

    total: Annotated[
        int | None, Describe("How many records matched in all, where the list counts them cheaply; else null.")
    ]
    truncated: Annotated[
        bool, Describe("Whether more records follow this page; `next` reads the page after, and is null on the last.")
    ]
    next: Annotated[int | None, Describe("The `page` after this one; null on the last.")]
    previous: Annotated[int | None, Describe("The `page` before this one; null on the first.")]


@with_config(ConfigDict(extra="allow"))
class ResourceCollection(PagePosition):
    """One page of a list: every list holds these, and may hold metadata of its own."""

    items: Annotated[
        list[dict[str, Any]], Describe("The page's records, in the list's order, each of its list's item type.")
    ]
    count: Annotated[int, Describe("How many records this page holds.")]


_ANSWERED = TypeAdapter(ResourceCollection)


def masked_kind(spec: ResourceSpec, *, listed: bool) -> type | None:
    """The type a field mask over ``spec``'s records declares paths from: a
    list's item, or a read of one's record; none where it types neither."""

    if listed:
        return spec.listing.item if spec.listing else None
    return spec.detail.record if spec.detail else None


def mask_paths(spec: ResourceSpec, *, listed: bool) -> tuple[str, ...]:
    """Every field path a mask over ``spec``'s records may name, from ``masked_kind``."""

    kind = masked_kind(spec, listed=listed)
    return () if kind is None else field_paths(kind)


def _masked(spec: ResourceSpec, records: list[Any], fields: Fields, *, listed: bool) -> list[dict[str, Any]]:
    if any(not isinstance(record, dict) for record in records):
        raise TypeError(f"Resource {spec.name!r} returned a record that is not an object.")
    try:
        return selected(records, fields, mask_paths(spec, listed=listed))
    except FieldMaskRefusal as exc:
        raise InvalidResourceInput(spec.name, exc.errors) from exc


def get_resource(
    name: str,
    identifier: object,
    *,
    principal: Principal,
    strict: bool = True,
    fields: Fields | None = None,
) -> dict[str, Any]:
    """One record of a resource; ``fields`` is a field mask over it.

    A record that is not there raises ``RecordNotFound``, whichever handler
    looked for it.
    """

    spec = _resource(name)
    spec.authorize(principal)
    if not spec.detail or not spec.identifier:
        raise undetailed(spec)
    try:
        # Read as JSON, the form every caller sends it in and a record lists it
        # in: a strict UUID or day is its text there, and a number never one.
        parsed: Any = TypeAdapter(spec.identifier_type).validate_json(to_json(identifier), strict=strict)
    except ValidationError as exc:
        raise InvalidResourceInput(name, exc.errors()) from exc
    kept = None if fields is None else kept_fields(fields, mask_paths(spec, listed=False))
    try:
        with answering(masked_kind(spec, listed=False), kept):
            result = spec.detail.reader(parsed, **_caller(spec, principal))
    except RecordNotFound as exc:
        # The host's own sentence, with what finds the record beside it.
        raise missed(exc, spec, parsed, _held(spec, principal)) from None
    except spec.not_found_errors as exc:
        # An extension declares these types; their text is written for the
        # extension, not for a caller, so answer with this module's own.
        refusal = RecordNotFound("No record matches the requested identifier." + FOUND_BY)
        raise missed(refusal, spec, parsed, _held(spec, principal)) from exc
    if not isinstance(result, dict):
        raise TypeError(f"Resource {name!r} detail handler returned a non-object.")
    if fields is None:
        return result
    return _masked(spec, [result], fields, listed=False)[0]
