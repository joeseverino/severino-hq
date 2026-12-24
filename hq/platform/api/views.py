"""HQ's versioned machine API, over the same capabilities the web UI, CLI and MCP run.

It adds no capability, domain model or business rule, so the web UI, the CLI,
MCP and a Shortcut cannot drift into four behaviors. The version is in the
path, not a header, so a Shortcut not opened in months never meets a URL that
quietly changed meaning.
"""

import json
import re
from collections.abc import Callable, Iterable, Mapping
from http import HTTPStatus
from typing import Annotated, Any, Concatenate, TypedDict, Union, cast, get_args, get_type_hints

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.http import HttpRequest, HttpResponse
from django.urls import URLPattern
from django.views.decorators.csrf import csrf_exempt
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    GetPydanticSchema,
    ValidationError as PydanticValidationError,
    with_config,
)

from hq.platform.application import agent_admission, uploads
from hq.platform.application.access import (
    ANYONE,
    READS_A_LIST,
    READS_A_RECORD,
    RUNS_A_CAPABILITY,
    Access,
    holding,
)
from hq.platform.application.agent_access import AgentRefusal
from hq.platform.application.agent_limits import Limited
from hq.platform.application.answer_fields import Outcome, Pinned, SchemaVersion
from hq.platform.application.answers.page import ResourceCollection
from hq.platform.application.approvals import is_held
from hq.platform.application.call_envelope import ENVELOPE_SCHEMA, read_body
from hq.platform.application.capabilities import (
    CapabilityDescription,
    describe_capabilities,
    key_required,
    run_capability,
)
from hq.platform.application.command_target import TARGET_KINDS
from hq.platform.application.connections.reachable import ConnectionCatalog, describe_connections
from hq.platform.application.contracts import DOTTED_NAME, Effect
from hq.platform.application.describe import Describe
from hq.platform.application.findings.read import Findings, FindingsQuery, findings as application_findings
from hq.platform.application.held_answer import AwaitingApproval
from hq.platform.application.integration_specs import (
    CURRENT_API_VERSION,
    IDEMPOTENCY_FIELD,
    IDEMPOTENCY_HEADER,
    RESERVED_QUERY_FIELD,
    CapabilitySpec,
    answer_type,
)
from hq.platform.application.integrations import held_graph
from hq.platform.application.json_schemas import merged_definitions, sent_schema
from hq.platform.application.lists import split_list
from hq.platform.application.pages import page_refusal
from hq.platform.application.projection import QueryRefusal
from hq.platform.application.refusal_codes import Code, Door, answered_by
from hq.platform.application.refusal_status import Refusal, RefusalEnvelope, capability_doors, refusal_of, wants_scope
from hq.platform.application.request.identity import signed_in
from hq.platform.application.resources import (
    ResourceCatalog,
    describe_resources,
    get_resource as get_application_resource,
    list_resource as list_application_resource,
    resource_registry,
)
from hq.platform.application.routes import reverse
from hq.platform.application.security import API_INTERFACE, Capability, Principal, web_principal
from hq.platform.application.tokens import is_configured
from hq.platform.application.topology import TopologyQuery, topology as application_topology
from hq.platform.application.topology_answer import TopologyAnswer
from hq.platform.core import strict_json
from hq.platform.core.network import client_ip

lazy from . import urls
lazy from .openapi import document

REALM_NAME = "Severino HQ"
REALM = agent_admission.challenge(("realm", REALM_NAME))


class APIRequest(HttpRequest):
    """A request `_endpoint` has authenticated: who is calling, and with what."""

    principal: Principal


View = Callable[Concatenate[HttpRequest, ...], HttpResponse]
APIView = Callable[Concatenate[APIRequest, ...], HttpResponse]


# What these views answer, typed once: the OpenAPI document (hq_api/openapi.py)
# derives its schemas from these, and its contract tests hold real responses
# to them.
# The refusal envelope, under the name the document's schema carries.
class Failure(RefusalEnvelope):
    pass


class Ok[T](TypedDict):
    """Every success: ``ok``, and what the operation answers under ``data``."""

    ok: Annotated[Outcome, Pinned(value=True)]
    data: Annotated[T, Field(description="The operation's result, in its response schema.")]


# The success envelope, under the name the document's schema carries; each
# operation's draws its ``data`` from the view's declaration.
class Success(Ok[Any]):
    pass


def first_line(doc: str | None) -> str:
    """A docstring's summary: what its operation's description opens with."""

    return (doc or "").strip().split("\n", 1)[0]


def _linked() -> dict[str, URLPattern]:
    """The API's own reads the root links: each named route of the URLconf that takes no parameter, but the root."""

    return {
        pattern.name: pattern
        for pattern in urls.urlpatterns
        if pattern.name and pattern.name != "root" and not pattern.pattern.converters
    }


def root_links() -> Any:
    """``RootLinks``: one path for each read ``_linked`` finds, said in its view's summary."""

    # Called through Any: the keys are the URLconf's, which a checker cannot read.
    links = cast(Any, TypedDict)(
        "RootLinks",
        {
            name: Annotated[
                str, Field(description=first_line(pattern.callback.__doc__)), Pinned(value=reverse(f"hq_api:{name}"))
            ]
            for name, pattern in _linked().items()
        },
    )
    links.__doc__ = "The path of each of the API's reads on this host."
    return links


class RootData(TypedDict):
    """What this API is, and what your credential may do."""

    service: Annotated[str, Describe("Which service this is: always `severino-hq`.")]
    api_version: Annotated[
        int, Describe("The version of the API's contract this host serves, the number after `v` in each path.")
    ]
    resource: Annotated[str, Describe("The audience a token must be issued for to be accepted here.")]
    actor: Annotated[str, Describe("Who the credential acts as, by the name HQ's audit log records.")]
    granted: Annotated[list[str], Describe("The permissions the credential holds, sorted.")]
    # Typed by the URLconf, read once this module and it are both loaded.
    links: Annotated[dict[str, str], GetPydanticSchema(lambda _source, handler: handler(root_links()))]


class CapabilityEntry(CapabilityDescription):
    """One capability as the machine API describes it: with the body it is called by."""

    idempotency_key_required: Annotated[
        bool,
        Describe(
            "Whether you must send an idempotency key to run it: true for any change, except from the host's shell."
        ),
    ]
    request_schema: Annotated[dict[str, Any], Describe("The JSON Schema of the request body that runs it.")]


class CapabilityRequestCatalog(TypedDict):
    """The capability catalog as the machine API answers it: each entry with the body it is called by."""

    schema_version: SchemaVersion
    capabilities: Annotated[list[CapabilityEntry], Describe("Each capability asked for that you can run from here.")]


# Operational data reached with a bearer credential: correct nowhere but
# the client that asked for it.
ANSWER_CACHE_CONTROL = "private, no-store"


def _json(payload: Mapping[str, Any], *, status: int = 200) -> HttpResponse:
    # A response body, which no fingerprint compares, and which fails on a
    # value JSON has no form for rather than writing its str.
    response = HttpResponse(
        json.dumps(payload, separators=(",", ":"), sort_keys=True),
        content_type="application/json",
        status=status,
    )
    response["Cache-Control"] = ANSWER_CACHE_CONTROL
    return response


def _ok(data: Any, *, status: int = 200) -> HttpResponse:
    answer: Ok[Any] = {"ok": True, "data": data}
    return _json(answer, status=status)


def _answer(refusal: Refusal) -> HttpResponse:
    """A refusal, at the status its code has everywhere (``refusal_status``)."""

    response = _json(refusal.answer(), status=refusal.status)
    if refusal.status == 401:
        # A native client cannot use an HTML login page. Saying *how* to
        # authenticate is the difference between a retryable failure and a
        # Shortcut that silently shows a wall of markup.
        response["WWW-Authenticate"] = REALM
    elif refusal.scope:
        # RFC 6750 section 3.1: the permission a new sign-in has to carry.
        response["WWW-Authenticate"] = agent_admission.challenge(
            ("realm", REALM_NAME), ("error", refusal.code), ("scope", refusal.scope)
        )
    if refusal.retry_after is not None:
        response["Retry-After"] = str(refusal.retry_after)
    return response


def _fail(message: str, *, code: Code, details: Any = None) -> HttpResponse:
    return _answer(Refusal(code, message, details))


def no_such_address() -> HttpResponse:
    """What an address this API does not serve answers, in the one refusal shape."""

    return _fail("HQ's API has no such address.", code=Code.NOT_FOUND)


def _answering(principal: Principal, view: Callable[[], HttpResponse]) -> HttpResponse:
    """What ``view`` answers, or the refusal for what it raised, recorded when it is a denial.

    The one place an API view's failure becomes its answer, so none reaches
    the client as an HTML error page.
    """

    try:
        return view()
    except Exception as exc:  # noqa: BLE001 - every failure is answered in the one refusal shape
        return _answer(refusal_of(exc, principal=principal))


def _bearer(request: HttpRequest) -> str:
    """The token the Authorization header carries, or "" without one."""

    scheme, _, value = request.headers.get("Authorization", "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def _operator(request: HttpRequest) -> AbstractBaseUser | None:
    """The signed-in operator, for a request with a session and no token."""

    if "Authorization" in request.headers:
        return None
    user: AbstractBaseUser | None = signed_in(request)
    return user


def _target(kind: str, words: str) -> dict[str, Any]:
    """The target's schema for a capability whose target is of ``kind``, said in its own words."""

    # An id is the envelope's own (``RecordId``), whose definition the body's schema carries.
    number = ENVELOPE_SCHEMA["properties"]["target"]["anyOf"][0]
    pattern = TARGET_KINDS[kind].pattern
    text: dict[str, Any] = {"type": "string", **({"pattern": pattern} if pattern else {"minLength": 1})}
    schema: dict[str, Any] = (
        {"oneOf": [number, text], "examples": [42]}
        if kind == "integer"
        else {**text, "examples": [f"example-{kind.replace('_', '-')}"]}
    )
    return {
        **schema,
        "description": words,
    }


def _over_http(command: Mapping[str, Any]) -> dict[str, Any]:
    """``command``'s schema as this API takes it: its retry key in the header, never the payload."""

    if IDEMPOTENCY_FIELD not in command.get("properties", {}):
        return dict(command)
    properties = {name: field for name, field in command["properties"].items() if name != IDEMPOTENCY_FIELD}
    return {**command, "properties": properties}


def request_schema(spec: Mapping[str, Any]) -> dict[str, Any]:
    """The body one capability takes: ``CallEnvelope``, its command under ``payload`` and its target typed by kind."""

    # Pydantic emits local refs such as ``#/$defs/Record``. Once the command
    # schema is nested under ``payload`` those refs still resolve from the
    # document root, so hoist its definitions into the envelope root instead
    # of publishing a schema that only looks valid for flat commands.
    command = {key: value for key, value in _over_http(spec["input_schema"]).items() if key != "$defs"}
    properties = dict(ENVELOPE_SCHEMA["properties"])
    envelope_payload = properties["payload"]
    # The command's own words say more than the envelope's, where it has them.
    properties["payload"] = {
        **command,
        "description": command.get("description", envelope_payload["description"]),
    }
    required: list[str] = ["payload"] if command.get("required") else []
    if kind := spec.get("target"):
        properties["target"] = _target(kind, spec.get("target_help") or properties["target"]["description"])
        required.append("target")
    else:
        del properties["target"]
    schema: dict[str, Any] = {**ENVELOPE_SCHEMA, "properties": properties, "required": required}
    if definitions := merged_definitions(dict(ENVELOPE_SCHEMA.get("$defs", {})), spec["input_schema"].get("$defs", {})):
        schema["$defs"] = definitions
    return schema


def _unserved(request: HttpRequest, methods: tuple[str, ...], *, configured: bool) -> HttpResponse | None:
    """The refusal an endpoint answers before it asks who is calling, if any."""

    if not configured:
        return _fail(
            "The machine API is not configured on this deployment.",
            code=Code.NOT_CONFIGURED,
        )
    if request.method not in methods:
        response = _fail(
            f"{request.method} is not allowed here.",
            code=Code.METHOD_NOT_ALLOWED,
        )
        response["Allow"] = ", ".join(methods)
        return response
    return None


def _authenticated(request: HttpRequest, principal: Principal) -> APIRequest:
    # The one place this is set; every endpoint reads it.
    authenticated = cast(APIRequest, request)
    authenticated.principal = principal
    return authenticated


def _run_for_operator(
    request: HttpRequest, user: AbstractBaseUser, route: View, view: Callable[[APIRequest], HttpResponse]
) -> HttpResponse:
    """``view`` for a signed-in operator's request, while the rule every page opens by opens ``route`` to them."""

    refused = page_refusal(user, route)
    if refused is not None:
        return _answer(refused)
    operator = web_principal(user)
    return _answering(operator, lambda: view(_authenticated(request, operator)))


def _admit_token(request: HttpRequest) -> APIRequest | HttpResponse:
    """A bearer token's request, admitted as /mcp/ admits one, and refused at
    the door when a brake applies: an HTTP client has no tool result to carry it."""

    source = client_ip(request)
    admitted = agent_admission.admit(_bearer(request), interface=API_INTERFACE, source=source)
    if isinstance(admitted, agent_admission.Unadmitted):
        return _fail(
            admitted.reason, code=admitted.code, details=wants_scope(admitted.scope) if admitted.scope else None
        )
    refusal = agent_admission.refused(admitted, source=source)
    if refusal is not None:
        return _refused(refusal)
    with agent_admission.carrying(admitted) as principal:
        return _authenticated(request, principal)


def _refused(refusal: AgentRefusal | Limited) -> HttpResponse:
    """A brake, or asking too much, with when to ask again."""

    return _answer(refusal.refusal)


def _run_for_agent(request: HttpRequest, view: Callable[[APIRequest], HttpResponse]) -> HttpResponse:
    """``view`` for a bearer's request, while its agent holds one of its calls at once."""

    admitted = _admit_token(request)
    if isinstance(admitted, HttpResponse):
        return admitted
    with agent_admission.at_once(admitted.principal, source=client_ip(request)) as busy:
        return _answering(admitted.principal, lambda: view(admitted)) if busy is None else _refused(busy)


# What every endpoint can answer, admitting its caller or once its view fails.
ENDPOINT_CODES = answered_by(Door.ADMISSION, Door.ENDPOINT)

# What a change held for a person answers: accepted, and its effect not yet
# happened (RFC 9110, section 15.3.3).
HELD_STATUS = HTTPStatus.ACCEPTED


def _endpoint(
    methods: tuple[str, ...],
    *,
    title: str,
    requires: Access,
    data: Any,
    codes: Iterable[Code] = (),
    held: Any = None,
    operator_session: bool = False,
    page: str = "",
    query: Query | None = None,
) -> Callable[[APIView], View]:
    """Authenticate, then put every failure in the same envelope.

    Every argument is the endpoint's declaration, which ``openapi.py`` reads.
    ``requires`` refuses a call before the view runs, as an MCP tool's does, so
    the read behind it asks nobody again. ``query`` is the only way a view
    reads its query parameters, which it is handed as keyword arguments.
    """

    # ``operator_session`` lets a signed-in operator's session read a GET view
    # too, opened to them as a page is, and works while the token surface is
    # unconfigured.
    if operator_session and set(methods) - {"GET", "HEAD"}:
        raise ValueError("A session is accepted only on a safe method.")

    answered = ENDPOINT_CODES | frozenset(codes)
    # A model's schema is drawn once; a catalog's fields name what is registered when asked.
    modeled: QueryFields = sent_schema(query)["properties"] if isinstance(query, type) else {}

    def fields() -> QueryFields:
        if query is None:
            return {}
        return modeled if isinstance(query, type) else query()

    def decorate(view: APIView) -> View:
        # CSRF-exempt by construction rather than by concession: these views
        # read the Authorization header and never the session cookie, so a
        # browser cannot make an authenticated request to them at all; an
        # operator's session is accepted only on a safe method, above.
        @csrf_exempt
        def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
            operator = _operator(request) if operator_session else None
            # An operator's session does not depend on the token surface, so
            # whether that is configured is asked only without one.
            refused = _unserved(request, methods, configured=operator is not None or is_configured())
            if refused is not None:
                return refused

            def run(admitted: APIRequest) -> HttpResponse:
                requires.check(admitted.principal)
                narrowing = _narrowing(admitted, fields())
                return view(admitted, *args, **kwargs, **narrowing)

            if operator is not None:
                return _run_for_operator(request, operator, wrapper, run)
            return _run_for_agent(request, run)

        wrapper.__name__ = view.__name__
        wrapper.__doc__ = view.__doc__
        # A fact a test can read, rather than one a reviewer has to notice.
        # `/api/` is exempt from the login *redirect*, so a view added here
        # without this decorator is not merely unprotected by convention: it
        # is served to anyone who asks. `core.tests.test_security` walks these routes
        # and fails if one lacks the declaration of who may call it.
        wrapper.__dict__.update(
            __hq_requires__=requires,
            __hq_methods__=methods,
            __hq_title__=title,
            __hq_data__=data,
            __hq_codes__=answered,
            __hq_held__=held,
            __hq_operator_session__=operator_session,
            __hq_page__=page,
            __hq_query_fields__=fields,
        )
        return wrapper

    return decorate


@_endpoint(("GET",), title="API root", requires=ANYONE, data=RootData)
def root(request: APIRequest) -> HttpResponse:
    """What this API is, and what your credential may do."""

    # The reads root_links() types, so the document and the answer name the same ones.
    links = {name: reverse(f"hq_api:{name}") for name in _linked()}
    data: RootData = {
        "service": "severino-hq",
        "api_version": CURRENT_API_VERSION,
        "resource": settings.SEVERINO_API_RESOURCE,
        "actor": request.principal.actor,
        "granted": sorted(request.principal.granted),
        "links": links,
    }
    return _ok(data)


@_endpoint(("GET",), title="OpenAPI document", requires=ANYONE, data=None, operator_session=True)
def openapi(_request: APIRequest) -> HttpResponse:
    """This API as an OpenAPI 3.2 document, derived from its routes and registries.

    It needs a credential, since it names every capability, grant and type of
    resource. A signed-in operator's browser reads it too, at /api/docs/.
    """

    return _json(document())


def capability_query() -> QueryFields:
    """What the capability catalog narrows by: a dotted name or prefix, and a resource it acts on."""

    return {
        "name": {
            "type": "string",
            "pattern": DOTTED_NAME.pattern,
            "description": (
                "A capability's name, or a prefix of whole dotted segments: `infrastructure` matches every "
                "`infrastructure.*`. Absent, every capability."
            ),
        },
        "resource": {
            "type": "string",
            "enum": sorted(resource_registry()),
            "description": "Only the capabilities that act on this resource, by its name in /resources/.",
        },
    }


@_endpoint(
    ("GET",),
    title="List capabilities",
    requires=ANYONE,
    data=CapabilityRequestCatalog,
    codes=(Code.INVALID_INPUT,),
    query=capability_query,
)
def capabilities(request: APIRequest, **narrowing: str) -> HttpResponse:
    """Every capability, each flagged by whether your token may run it.

    The list includes the ones your token is not granted, so you can see which
    scope to add. Each adopted playbook runs as `automation.<id>.run`, which
    `?name=automation` lists; the `playbooks` resource names each one's
    command and the machines it can run on now.
    """

    # `?name=` narrows to a capability or a dotted prefix of whole segments,
    # and `?resource=` to the capabilities acting on that resource.
    described = describe_capabilities(principal=request.principal, **narrowing)
    specs: list[CapabilityDescription] = described["capabilities"]
    catalog: CapabilityRequestCatalog = {
        "schema_version": described["schema_version"],
        "capabilities": [
            {
                **spec,
                "input_schema": _over_http(spec["input_schema"]),
                "idempotency_key_required": key_required(Effect(spec["effect"]), request.principal),
                "request_schema": request_schema(spec),
            }
            for spec in specs
        ],
    }
    return _ok(catalog)


def _one_named(names: Iterable[str], description: str) -> QueryFields:
    """What a catalog narrows by: one of its entries, by its name."""

    return {"name": {"type": "string", "enum": sorted(names), "description": description}}


def resource_query() -> QueryFields:
    return _one_named(
        resource_registry(), "Only this resource, with its list's full query schema. Absent, every resource."
    )


@_endpoint(
    ("GET",),
    title="List resources",
    requires=ANYONE,
    data=ResourceCatalog,
    codes=(Code.INVALID_INPUT, Code.UNKNOWN_RESOURCE),
    query=resource_query,
)
def resources(request: APIRequest, **narrowing: str) -> HttpResponse:
    """Every readable resource, with the operations your token may use.

    Each list names the fields it filters by. `?name=` returns one resource
    with its list's whole query schema.
    """

    return _ok(describe_resources(principal=request.principal, **narrowing))


QueryFields = Mapping[str, Mapping[str, Any]]


class _UnreadableQuery(QueryRefusal):
    """A declared parameter sent more than once."""


# A count in ASCII digits, signed as a JSON integer may be, short enough that
# int() never meets its digit limit; a plus, a space, an underscore or another
# script's digits stays text.
_COUNT = re.compile(r"-?[0-9]{1,18}")


def _member(key: str) -> tuple[str, str] | None:
    """``field[member]``, the document's deepObject style, as its field and
    member; None for any other key. Read by partition, never a pattern a key
    could make backtrack."""

    field, opened, rest = key.partition("[")
    member, closed, after = rest.partition("]")
    if not (opened and closed) or after or not member or "[" in member:
        return None
    return (field, member) if field.isascii() and field.isidentifier() else None


def _counts(schema: Mapping[str, Any]) -> bool:
    """Whether a query field's schema takes an integer, alone or beside ``null``."""

    return any(said.get("type") == "integer" for said in (schema, *schema.get("anyOf", ())))


# What an endpoint's query declares: its fields, each with the schema the
# document gives it, or the model its read judges them by.
type Query = Callable[[], QueryFields] | type[BaseModel]


def _narrowing(request: APIRequest, fields: QueryFields) -> dict[str, Any]:
    """The declared query parameters, each sent at most once, an integer one in digits read as that integer.

    Anything but a count stays the text it was, an empty one included, which
    the read judges as the document declares it, in the words MCP's door gets
    for the same input: only a field left out takes the read's default. The
    web pages, whose forms send a field they leave empty, read their own
    queries.
    """

    values: dict[str, Any] = {}
    for field, schema in fields.items():
        sent = request.GET.getlist(field)
        if len(sent) > 1:
            raise _UnreadableQuery(f"Query field {field!r} may appear only once.")
        if not sent:
            continue
        (raw,) = sent
        values[field] = int(raw) if _counts(schema) and _COUNT.fullmatch(raw) else raw
    return values


def _projection(
    serve: Callable[..., Any],
    answers: Any,
    query: type[BaseModel],
    name: str,
    subject: str,
    title: str,
    doc: str,
    page: str,
    codes: tuple[Code, ...] = (Code.INVALID_INPUT,),
) -> View:
    """One principal-scoped projection, served with its query model's inputs.

    `topology` and `findings` are the same adapter, so it is written once.
    ``answers`` is the type ``serve`` returns, and ``query`` the model ``serve``
    judges its narrowing by, which MCP's tool takes as its arguments.
    ``subject`` opens the refusal of an input the model refuses: the read's MCP
    tool name, so both doors say it alike.
    """

    def view(request: APIRequest, **narrowing: Any) -> HttpResponse:
        # A repeat, or a focus that names nothing, is answered as
        # invalid_input in HQ's own words, never the value sent.
        try:
            return _ok(serve(principal=request.principal, **narrowing))
        except PydanticValidationError as exc:
            return _answer(refusal_of(exc, name=subject))

    # Named explicitly: `_endpoint` copies these onto its wrapper, and the
    # route-walking security test reads them.
    view.__name__ = name
    view.__doc__ = doc
    return _endpoint(
        ("GET",), title=title, requires=holding(Capability.READ), data=answers, codes=codes, page=page, query=query
    )(view)


topology: View = _projection(
    application_topology,
    TopologyAnswer,
    TopologyQuery,
    "topology",
    "get_topology",
    "Read the topology",
    """The live infrastructure graph your token may read, with each node's safe actions.

    `?lens=` narrows it to one predefined view. `?focus=`, with `direction`
    and a bounded `depth`, traces the dependencies around one node. With
    neither, it returns the counts and the lenses.
    """,
    "control_plane:topology",
    # A focus no node on the map has.
    (Code.INVALID_INPUT, Code.NOT_FOUND),
)

findings: View = _projection(
    application_findings,
    Findings,
    FindingsQuery,
    "findings",
    "get_findings",
    "List findings",
    """The open problems HQ found that your token can read, each with its evidence and a remedy.

    Each remedy is an existing capability. `?severity=` sets the lowest
    severity, and `?limit=` caps how many come back, most severe first. The
    summary still counts every finding.
    """,
    "control_plane:findings",
    # A rule no rule of the composition has.
    (Code.INVALID_INPUT, Code.NOT_FOUND),
)


def connection_query() -> QueryFields:
    return _one_named(
        held_graph().connections,
        "Only this connection type, with what each of its actions needs and acts on. Absent, every type.",
    )


@_endpoint(
    ("GET",),
    title="List connections",
    requires=ANYONE,
    data=ConnectionCatalog,
    codes=(Code.INVALID_INPUT, Code.NOT_FOUND),
    page="control_plane:connections",
    query=connection_query,
)
def connections(request: APIRequest, **narrowing: str) -> HttpResponse:
    """The connection contracts, and whether your token may use each.

    `?name=` returns one family with what each ability needs and acts on. A
    family's instances are the ``connections`` resource.
    """

    return _ok(describe_connections(principal=request.principal, **narrowing))


RESOURCE_CODES = answered_by(Door.RESOURCE)


def _selection(request: APIRequest) -> list[str] | None:
    """``?fields=a,b`` as the field mask it is (``FIELD_MASK``), or ``None`` without one; read by its exact
    name, so ``fields[member]`` meets the list's query model, which refuses it."""

    asked = request.GET.getlist(RESERVED_QUERY_FIELD)
    if len(asked) > 1:
        raise _UnreadableQuery(f"Query field {RESERVED_QUERY_FIELD!r} may appear only once.")
    return split_list(asked[0]) if asked else None


# What the generic list answers; each resource's own route names its page's keys.
@with_config(ConfigDict(extra="allow"))
class AnyPage(ResourceCollection):
    """One page of any list. A list with keys of its own answers those too, as its resource's own route in this document says."""


@_endpoint(("GET",), title="List a resource", requires=READS_A_LIST, data=AnyPage, codes=RESOURCE_CODES)
def resource_list(request: APIRequest, name: str) -> HttpResponse:
    """One resource's records, narrowed by the query its schema checks."""

    fields = _selection(request)
    filters: dict[str, Any] = {}
    for key, values in request.GET.lists():
        if key == RESERVED_QUERY_FIELD:
            continue
        # An object's member is sent as ``field[member]``, the document's deepObject style.
        found = _member(key)
        into, place = (filters.setdefault(found[0], {}), found[1]) if found else (filters, key)
        if len(values) != 1 or not isinstance(into, dict) or place in into:
            return _fail(
                f"Query field {key!r} may appear only once.",
                code=Code.INVALID_INPUT,
            )
        into[place] = values[0]
    return _ok(list_application_resource(name, filters, principal=request.principal, strict=False, fields=fields))


# What the generic read of one answers; each resource's own route names its record's shape.
type ResourceRecordAnswer = Annotated[
    dict[str, Any],
    Field(description="One record, in the schema of its resource's own route in this document."),
]


@_endpoint(
    ("GET",), title="Get a resource record", requires=READS_A_RECORD, data=ResourceRecordAnswer, codes=RESOURCE_CODES
)
def resource_detail(request: APIRequest, name: str, identifier: str) -> HttpResponse:
    """One record of a resource, by its identifier."""

    fields = _selection(request)
    return _ok(get_application_resource(name, identifier, principal=request.principal, strict=False, fields=fields))


class EnvelopeError(Exception):
    """A request body that never reaches a capability, and why."""

    def __init__(self, message: str, *, code: Code = Code.INVALID_INPUT) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


def _body_json(request: HttpRequest, limit: int) -> dict[str, Any]:
    """The request body as a JSON object of at most ``limit`` bytes, or an
    EnvelopeError saying why not.

    Read here rather than through ``request.body``, which holds every body to
    the one ``DATA_UPLOAD_MAX_MEMORY_SIZE``, since a call's limit is its
    capability's own (``uploads.call_body``).
    """

    if request.content_type != "application/json":
        raise EnvelopeError(
            "Content-Type must be application/json.",
            code=Code.UNSUPPORTED_MEDIA_TYPE,
        )
    declared = request.META.get("CONTENT_LENGTH") or ""
    # Refused on its stated length before a byte is read, and on what it sends
    # past the limit when it states none or too little.
    too_large = declared.isdigit() and int(declared) > limit
    body = b"" if too_large else request.read(limit + 1)
    if too_large or len(body) > limit:
        raise EnvelopeError(
            "Request body exceeds this deployment's safety limit.",
            code=Code.REQUEST_TOO_LARGE,
        )
    if not body:
        return {}
    try:
        payload = strict_json.loads(body)
    except ValueError, UnicodeDecodeError:
        raise EnvelopeError("Request body is not valid JSON.", code=Code.INVALID_JSON) from None
    if not isinstance(payload, dict):
        raise EnvelopeError("Request body must be a JSON object.", code=Code.INVALID_JSON)
    return payload


def execute_codes(spec: CapabilitySpec | None) -> frozenset[Code]:
    """Every code a call of ``spec`` can be answered with; for None, a call by any name."""

    return call_codes(capability_doors(spec))


def call_codes(doors: Iterable[Door]) -> frozenset[Code]:
    """Every code a capability call passing ``doors`` can be answered with: every
    endpoint's, the envelope's own and the call's."""

    return ENDPOINT_CODES | answered_by(Door.BODY, *doors)


def capability_data(spec: CapabilitySpec) -> Any | None:
    """What a call of ``spec`` that ran answers under ``data``: its result less
    the ``ok`` the envelope says beside it; None where its result names no
    shape (``answer_type``)."""

    answer = answer_type(spec.handler)
    if answer is None:
        return None
    members = tuple(_without_outcome(member) for member in get_args(answer) or (answer,))
    return members[0] if len(members) == 1 else Union[members]  # noqa: UP007 - built from a tuple of types


def capability_held(spec: CapabilitySpec) -> Any | None:
    """What a call of ``spec`` held for a person answers under ``data`` at
    HELD_STATUS; None for a read, which is never held
    (``capability_policy.set_rule``)."""

    return AwaitingApproval if spec.effect.changes else None


def _without_outcome(kind: Any) -> Any:
    """``kind`` without its ``ok`` field, under its own name and words, as ``execute`` sends it."""

    hints = get_type_hints(kind, include_extras=True)
    if "ok" not in hints:
        return kind
    data: Any = TypedDict(kind.__name__, {name: hint for name, hint in hints.items() if name != "ok"})  # type: ignore[misc]  # its name is the type it is built from
    data.__doc__, data.__module__ = kind.__doc__, kind.__module__
    return data


# What a command answers in its own shape, which its capability's own route
# names.
type CommandAnswer = Annotated[
    dict[str, Any],
    Field(description="The command's result, in the schema of its capability's own route in this document."),
]


@_endpoint(
    ("POST",),
    title="Run a capability",
    requires=RUNS_A_CAPABILITY,
    data=CommandAnswer,
    held=AwaitingApproval,
    codes=execute_codes(None),
)
def execute(request: APIRequest, name: str) -> HttpResponse:
    """Run one HQ capability. A retry with the same idempotency key returns the first answer."""

    try:
        body = _body_json(request, uploads.call_body(name))
    except EnvelopeError as exc:
        return _fail(exc.message, code=exc.code)
    envelope = read_body(name, body)
    if isinstance(envelope, Refusal):
        return _answer(envelope)

    result, replayed = run_capability(
        name,
        envelope.get("payload", {}),
        principal=request.principal,
        target=envelope.get("target"),
        expected_updated_at=envelope.get("expected_updated_at"),
        idempotency_key=request.headers.get(IDEMPOTENCY_HEADER),
        key_in_payload=False,
        instance=envelope.get("instance"),
    )
    if result.get("ok", False):
        data = {key: value for key, value in result.items() if key != "ok"}
        response = _ok(data, status=HELD_STATUS if is_held(result) else HTTPStatus.OK)
    else:
        response = _answer(refusal_of(result))
    if replayed:
        response["Idempotency-Replayed"] = "true"
    return response
