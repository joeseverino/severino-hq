"""Thin MCP adapters over HQ's canonical application services and safe queries."""

from typing import Annotated, Any, cast

from pydantic import Field, SkipValidation

from hq.platform.application.access import ANYONE, READS_A_LIST, READS_A_RECORD, RUNS_A_CAPABILITY, holding
from hq.platform.application.answers.page import ResourceCollection
from hq.platform.application.call_envelope import InstanceName
from hq.platform.application.capabilities import Performed, run_capability
from hq.platform.application.connections.reachable import (
    ConnectionCatalog,
    describe_connections as describe_application_connections,
)
from hq.platform.application.contracts import effect_glossary
from hq.platform.application.dashboard_reads import NOTIFICATIONS_PAGE
from hq.platform.application.findings.read import FindingsQuery
from hq.platform.application.held_answer import HeldCall
from hq.platform.application.input_errors import unknown_field_errors
from hq.platform.application.integration_specs import FIELD_MASK, PAGE_FIELD
from hq.platform.application.projection import MAX_PAGE_SIZE
from hq.platform.application.record_errors import HostRefusal, Refused
from hq.platform.application.records.fields import MOST_INTEGER, RecordId
from hq.platform.application.resources import (
    PAGING,
    InvalidResourceInput,
    PageNumber,
    ResourceCatalog,
    describe_resources as describe_application_resources,
    get_resource as get_application_resource,
    list_resource as list_application_resource,
)
from hq.platform.application.security import Capability
from hq.platform.application.topology import TopologyQuery, topology as application_topology
from hq.platform.application.topology_answer import TopologyAnswer
from hq.platform.mcp.capability_answer import CapabilityDetail, CapabilityIndex, agent_capabilities
from hq.platform.mcp.finding_actions import AgentFindings, agent_findings
from hq.platform.mcp.identity import current_principal
from hq.platform.mcp.shapes import Budget, tool

# The kind whose first page this tool answers smaller than the kind's own default.
NOTIFICATIONS = "notifications"

# A page's size, beside the filters; the kind's own query holds it to its
# bounds, which differ by kind, so here it is held only to what an integer
# column holds.
type PageSize = Annotated[
    Annotated[int, Field(le=MOST_INTEGER)] | None,
    Field(
        description=(
            f"How many records a page holds: at most {MAX_PAGE_SIZE}, or the lower cap `describe_resources` "
            f"names for a kind. Without it, the kind's default, or {NOTIFICATIONS_PAGE} for `{NOTIFICATIONS}`."
        )
    ),
]


@tool("Capability catalog", requires=ANYONE, budget=Budget(15_800))
def describe_capabilities(name: str | None = None, resource: str | None = None) -> CapabilityIndex | CapabilityDetail:
    """The capabilities `execute_capability` runs. With no argument, an
    index without summaries or schemas. Narrowed by `name` or `resource`,
    each capability in full with its `input_schema`, whose `#/$defs/<name>`
    refer to the answer's root `$defs`.

    `name` is a capability's name or a prefix of whole dotted segments:
    `infrastructure` returns every `infrastructure.*`. `resource` keeps the
    capabilities that act on that resource, as `describe_resources` names it.
    """

    return agent_capabilities(principal=current_principal(), name=name, resource=resource)


# The meaning of each effect is declared once, beside the effects themselves.
describe_capabilities.__doc__ = f"{describe_capabilities.__doc__}\n{effect_glossary('effect')}\n"


@tool(
    "Run a capability",
    requires=RUNS_A_CAPABILITY,
    budget=Budget(540),
)
def execute_capability(
    name: Annotated[str, Field(examples=["project.create"])],
    # Absent means an empty one, as an answer's left-out field means its default.
    payload: Annotated[
        dict[str, Any] | None,
        Field(examples=[{"name": "Budget", "slug": "budget", "status": "active", "idempotency_key": "example-budget"}]),
    ] = None,
    # Read by the capability runner once the caller may run it, as every door's are.
    target: SkipValidation[str | RecordId | None] = None,
    expected_updated_at: SkipValidation[str | None] = None,
    instance: SkipValidation[InstanceName | None] = None,
) -> Performed | HeldCall:
    """Run one capability with a JSON payload its schema checks.

    A result with `status: "awaiting_approval"` is not a failure, and not
    one to retry. Nothing was written, and an operator approves or rejects
    it in HQ's web interface. Report `approval.id` to the user you act for,
    and stop.

    Every capability whose effect is not `read` requires an
    `idempotency_key` in its payload, new for each change. A retry with the
    same key returns the first result instead of acting twice.
    """

    ran = run_capability(
        name,
        payload or {},
        principal=current_principal(),
        target=target,
        expected_updated_at=expected_updated_at,
        instance=instance,
    )
    if isinstance(ran, Refused):
        raise HostRefusal(ran)
    return cast(Performed | HeldCall, ran.answer)


@tool("Resource catalog", requires=ANYONE, budget=Budget(12_800))
def describe_resources(name: str | None = None) -> ResourceCatalog:
    """Every resource HQ can read, the operations each supports, and whether you may use each.

    Each list names the `filters` it takes. Pass a kind as `name` to get the
    `required_capabilities` it takes, its `fields`, the `all_fields` a list and
    a record hold, its `query_schema` (each filter's type and values) and its
    `paging`: the largest `limit`, and `page` where the list pages.
    """

    return describe_application_resources(principal=current_principal(), name=name)


@tool("Connection catalog", requires=ANYONE, budget=Budget(16_000))
def describe_connections(name: str | None = None) -> ConnectionCatalog:
    """The installed connection families, with their routes, what each of their abilities is, and whether you may
    use each.

    Pass a family as `name` to get, for each ability, its `summary`, the
    `required_scopes` its credential needs, how HQ checks them (`grant`), the
    `capability` that uses it and what it acts on.
    """

    return describe_application_connections(principal=current_principal(), name=name)


@tool("Open findings", requires=holding(Capability.READ), arguments=FindingsQuery, budget=Budget(5_000))
def get_findings(**narrowing: Any) -> AgentFindings:
    """The open problems HQ found, most severe first, each with its evidence and what to do about it.

    `list_resource` of `health` says only whether HQ answers. The
    `status-brief` prompt asks for health and problems together.

    Every action a finding carries (a press, its check, an offer, an
    investigation) is a tool call: send its `arguments` to its `tool`, with
    a new `idempotency_key` in the payload of one whose `effect` is not
    `read`. A finding lists only the presses you may make.

    `severity` is a floor: `attention` also returns `serious`. `limit` caps
    how many come back, and without it only the few most severe do.
    `summary` counts them all and says whether any were left out; a higher
    `limit` or a `rule` reads those.
    """

    return agent_findings(principal=current_principal(), **narrowing)


@tool("Infrastructure topology", requires=holding(Capability.READ), arguments=TopologyQuery, budget=Budget(1_300))
def get_topology(**narrowing: Any) -> TopologyAnswer:
    """The live infrastructure graph, each node with the safe actions it offers.

    With no lens and no focus, it returns the counts by kind and the lenses
    you can pass. A lens answers one standing question. A node id as `focus`
    traces `inbound`, `outbound` or `both`, up to five hops. An unknown
    focus or depth is refused with the valid choices.
    """

    return application_topology(principal=current_principal(), **narrowing)


@tool(
    "List records",
    requires=READS_A_LIST,
    budget=Budget(1_700),
)
def list_resource(
    name: Annotated[str, Field(examples=[NOTIFICATIONS])],
    filters: dict[str, Any] | None = None,
    fields: Annotated[list[str] | None, Field(description=FIELD_MASK)] = None,
    limit: PageSize = None,
    page: PageNumber | None = None,
) -> ResourceCollection:
    """One page of records of a kind, narrowed by the filters its schema checks.

    `name` is one of the kinds the schema lists. `filters` are the ones that
    kind takes, named for each kind below. `describe_resources` says what
    each kind holds, with each filter's type and choices.

    Each item holds the fields `describe_resources` lists for its kind, or
    every field where it lists none. `fields` picks others.

    `limit` bounds the page. `truncated` says more follow, and `total` says
    how many matched, where HQ counts them. Send `next` back as `page`,
    with the same filters, for the next page, and `previous` for the one
    before. `next` is null on the last page, and on a list that does not
    page.
    """

    query = dict(filters or {})
    if paging := sorted(PAGING & query.keys()):
        # Paging is an argument of its own, as on every tool that pages.
        raise InvalidResourceInput.of(name, unknown_field_errors([f"filters.{field}" for field in paging]))
    # Notifications' page is this tool's own; the kind's query still bounds a limit sent.
    if limit is None and name == NOTIFICATIONS:
        limit = NOTIFICATIONS_PAGE
    query |= {field: value for field, value in (("limit", limit), (PAGE_FIELD, page)) if value is not None}
    return list_application_resource(name, query, principal=current_principal(), strict=True, fields=fields)


# One record of its kind, with the fields describe_resources names for it.
@tool("Read one record", requires=READS_A_RECORD, budget=Budget(800))
def get_resource(
    name: Annotated[str, Field(examples=["projects"])],
    identifier: Annotated[str | RecordId, Field(examples=["hq"])],
    fields: Annotated[list[str] | None, Field(description=FIELD_MASK)] = None,
) -> dict[str, Any]:
    """One record of a kind, by its identifier.

    `name` is one of the kinds the schema lists, and `describe_resources`
    says what each holds. `identifier` is the record's value of the field
    its kind is found by, listed below.
    """

    return get_application_resource(name, identifier, principal=current_principal(), strict=True, fields=fields)
