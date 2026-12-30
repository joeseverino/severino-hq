"""The records HQ manages: their commands and their readable resource."""

from collections.abc import Mapping
from functools import cache, partial
from typing import Any, override

from django.db.models import QuerySet
from pydantic import Field, create_model

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND
from hq.domains.control_plane.provider_spec import ReadoutRow
from hq.domains.control_plane.providers import PROVIDERS, readout_rows, shown_spec

from . import (
    app_update_approval,
    app_update_open,
    cloudflare_fixes,
    infrastructure,
    resource_context,
    resource_operations as operations,
    services,
    zone_fixes,
)
from .adoption import (
    ADOPT_SERVICE,
    FOUND_SERVICE,
    SERVICE_MANAGED,
    AdoptServiceCommand,
    adopt_service,
    adopting_service,
)
from .answers.managed import ManagedResourceListed, ManagedResourceRow
from .cadence import CONTROLLER_REFRESH
from .command_fields import named_records
from .container_stop import stopping
from .contracts import Effect
from .entity_links import kind_label, page_url, record_name
from .infrastructure import managed
from .integration_specs import CapabilitySpec, DetailRead, Kept, ListFilter, ListRead, ResourceSpec, typed_keys
from .json_schemas import fields as whole_fields
from .labels import adding, lower_first, one
from .payload_words import field_words, value_words
from .policy_fixes import amends, opened_paths, without_empty_groups, without_loopback_ports
from .record_needs import EDITED_HERE, REMOVABLE, acting
from .records.commands import EDIT
from .records.saves import as_sent
from .references import Reference
from .resource_capabilities import MACHINE_DETAILS
from .resource_refusals import RECORDS
from .resources import BoundedQuery, one_of
from .search_contracts import SearchDefinition, search_lines
from .security import Capability, Principal
from .tailnet import POLICY_KIND as TAILNET_POLICY_KIND, ROUTES_WAITING, TAILNET_KIND
from .tailnet_routes import APPROVE_ROUTES, ApproveRoutesCommand, approve_routes, approving
lazy from .topology_estate import stood_for

RECORD = managed()


def _acting(action: str) -> tuple[str, ...]:
    """The kinds whose controller may run ``action``, as each declares."""

    return tuple(
        kind for kind, provider in PROVIDERS.items() if getattr(provider.actions.get(action), "mode", "") == "apply"
    )


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            "infrastructure.resource.create",
            "",
            Effect.REMOTE_WRITE,
            Capability.MANAGE_INFRASTRUCTURE,
            infrastructure.ManagedResourceCommand,
            infrastructure.save_managed_resource,
            subject_resource="records",
            change=infrastructure.saved,
            label=adding("record"),
            # A machine page's own create: its role and place on the dashboard,
            # which HQ reads nowhere. A service page offers each kind that
            # could supply one of its parts.
            variants=(
                (MACHINE_DETAILS, "Add machine details"),
                *(
                    (kind, adding(lower_first(kind_label(kind))))
                    for kind, provider in PROVIDERS.items()
                    if provider.facet and provider.seed is not None and kind != MACHINE_KIND
                ),
            ),
        ),
        CapabilitySpec(
            "infrastructure.resource.update",
            "Change HQ's copy of a record. HQ then applies it to the live system.",
            Effect.REMOTE_WRITE,
            Capability.MANAGE_INFRASTRUCTURE,
            infrastructure.ManagedResourceCommand,
            infrastructure.save_managed_resource,
            RECORD,
            keeps=Kept(partial(as_sent, command=infrastructure.ManagedResourceCommand)),
            needs=(EDITED_HERE,),
            change=infrastructure.saved,
            target_initial_fields=("key", "kind", "spec", "enabled"),
            label=f"{EDIT} a record",
            verb=EDIT,
            wants="change the expected settings of {target}",
        ),
        CapabilitySpec(
            ADOPT_SERVICE,
            "Manage every record HQ found live behind one hostname, or none of them.",
            Effect.REMOTE_WRITE,
            Capability.MANAGE_INFRASTRUCTURE,
            AdoptServiceCommand,
            adopt_service,
            subject_resource="records",
            addressed=FOUND_SERVICE,
            needs=(SERVICE_MANAGED,),
            change=adopting_service,
            copies_live=True,
            execution_notes=(
                "Find the hostname's records that HQ does not manage yet.",
                "Adopt each one through a connection that manages, in one transaction.",
            ),
            label="Manage a service in HQ",
            verb="Manage in HQ",
        ),
        CapabilitySpec(
            "infrastructure.resource.accept_observed",
            "Copy what is live into HQ's copy, keeping a change made outside HQ.",
            Effect.REMOTE_WRITE,
            Capability.MANAGE_INFRASTRUCTURE,
            operations.OperationCommand,
            operations.accept_observed,
            RECORD,
            change=operations.kept_live,
            label="Keep the live version",
            wants="keep the live version of {target}",
        ),
        CapabilitySpec(
            operations.ACTION_CAPABILITY[OperationRequest.Action.RECONCILE],
            "",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            operations.OperationCommand,
            partial(operations.request_lifecycle, action=OperationRequest.Action.RECONCILE),
            RECORD,
            needs=acting(OperationRequest.Action.RECONCILE),
            change=infrastructure.applied,
            label=OperationRequest.Action.RECONCILE.label,
            # Applying a record that only reports on itself reads it again.
            variants=((operations.READS_AGAIN, CONTROLLER_REFRESH.words()),),
            wants="apply HQ's config to {target}",
        ),
        CapabilitySpec(
            operations.ACTION_CAPABILITY[OperationRequest.Action.DELETE],
            "Delete what this record describes where it runs, then the record in HQ.",
            Effect.DESTRUCTIVE,
            Capability.MANAGE_INFRASTRUCTURE,
            operations.OperationCommand,
            operations.request_removal,
            RECORD,
            needs=REMOVABLE,
            change=infrastructure.removed,
            label="Remove a record",
            verb=OperationRequest.Action.DELETE.label,
            # A record HQ only watches is forgotten, and nothing live is touched.
            variants=(("forget", "Stop tracking"),),
            milder=frozendict(forget=Effect.REMOTE_WRITE),
        ),
        *(
            CapabilitySpec(
                operations.ACTION_CAPABILITY[action],
                summary,
                effect,
                Capability.MANAGE_INFRASTRUCTURE,
                operations.OperationCommand,
                partial(operations.request_lifecycle, action=action),
                target,
                needs=acting(action),
                change=stopping if action == OperationRequest.Action.STOP else None,
                execution_notes=("Queue it once for the controller, which does it outside this request.",),
                label=said.format(one(target.noun)),
                verb=action.label,
            )
            # Each command's label is a sentence about what it acts on (``{}``).
            for action, said, summary, effect in (
                (
                    OperationRequest.Action.RESTART,
                    "Restart {}",
                    "",
                    Effect.INFRASTRUCTURE_CHANGE,
                ),
                (
                    OperationRequest.Action.START,
                    "Start {}",
                    "",
                    Effect.INFRASTRUCTURE_CHANGE,
                ),
                # A stop takes the thing away from whoever uses it until someone
                # starts it again: an agent's waits for a person by default, and a
                # person's is confirmed on a page of its own.
                (
                    OperationRequest.Action.STOP,
                    "Stop {}",
                    "Stop the container through Portainer; it stays down until it is started.",
                    Effect.DESTRUCTIVE,
                ),
                (
                    OperationRequest.Action.RESET_FAILED,
                    "Clear the failure of {}",
                    "Clear systemd's failed state on one of HQ's units.",
                    Effect.INFRASTRUCTURE_CHANGE,
                ),
                (
                    OperationRequest.Action.ENABLE,
                    "Enable {}",
                    "Have one of HQ's units start at boot.",
                    Effect.INFRASTRUCTURE_CHANGE,
                ),
            )
            for target in (managed(*_acting(action)),)
        ),
        CapabilitySpec(
            APPROVE_ROUTES,
            "Approve the routes a tailnet device already offers.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            ApproveRoutesCommand,
            approve_routes,
            managed(TAILNET_KIND),
            change=approving,
            approves=True,
            needs=(*acting(OperationRequest.Action.APPROVE_ROUTES), ROUTES_WAITING),
            execution_notes=(
                "Queue one approval of the routes named; the API call runs outside this request.",
                "Read what the device advertises now, and refuse a route it no longer does.",
                "Approve those routes beside the ones approved already, and no other.",
            ),
            label=OperationRequest.Action.APPROVE_ROUTES.label,
            wants="approve routes {target} offers",
        ),
        CapabilitySpec(
            "tailnet.reach.allow",
            "Allow a connection Tailscale blocks that a reading needs.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            operations.OperationCommand,
            operations.declare,
            # Scoped to what it acts on, not to what it changes. The amendment
            # lands on the tailnet policy, but the thing an operator selects is the
            # certificate whose consumer went unread: the same split that keeps
            # `certificate.renew` off the tailnet ability.
            managed(CERTIFICATE_KIND),
            change=amends(opened_paths),
            execution_notes=(
                "Read the addresses and ports the last reading could not reach.",
                "Open only those the policy itself refuses.",
                "Propose the change to the Tailscale policy. Nothing reaches the tailnet until an operator approves it.",
            ),
            label="Allow a blocked Tailscale connection",
            verb="Allow in policy",
            wants="allow the connections Tailscale blocks for {target}",
        ),
        CapabilitySpec(
            "tailnet.policy.remove_empty_groups",
            "Remove the groups with no members that the tailnet policy still grants.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            operations.OperationCommand,
            operations.declare,
            managed(TAILNET_POLICY_KIND),
            change=amends(without_empty_groups),
            execution_notes=(
                "Read HQ's copy of the policy and find the groups with no members that a rule names.",
                (
                    "Strike them from their rules, drop any rule left empty, and propose the "
                    "changed policy for an operator to approve."
                ),
            ),
            label="Remove empty groups",
            wants="remove the empty groups from {target}",
        ),
        CapabilitySpec(
            "tailnet.policy.loopback_ports.remove",
            "Remove the grant ports that only loopback listens on from the tailnet policy, and deny them in its tests.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            operations.OperationCommand,
            operations.declare,
            managed(TAILNET_POLICY_KIND),
            change=amends(without_loopback_ports),
            execution_notes=(
                "Read HQ's copy of the policy, and each grant port every machine it names binds only to loopback.",
                "Strike those ports from their grants and drop any grant left with none.",
                (
                    "Move each policy test that accepts one of them to deny it, and propose the "
                    "changed policy for an operator to approve."
                ),
            ),
            label="Remove loopback ports",
            wants="remove the ports only loopback listens on from {target}",
        ),
        CapabilitySpec(
            operations.ACTION_CAPABILITY[OperationRequest.Action.RENEW],
            "Ask for a certificate to be renewed, where its renewal rules allow it.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.REQUEST_CERTIFICATE_RENEWAL,
            operations.OperationCommand,
            partial(operations.request_lifecycle, action=OperationRequest.Action.RENEW),
            managed(CERTIFICATE_KIND),
            needs=acting(OperationRequest.Action.RENEW),
            execution_notes=(
                "Read the certificate's settings and check its renewal rules.",
                "Queue one renewal for the controller, which does the work outside this request.",
                "Return what was queued and why, recorded under the caller's name.",
            ),
            label="Renew a certificate",
            verb=OperationRequest.Action.RENEW.label,
        ),
        *app_update_approval.capabilities(),
        *app_update_open.capabilities(),
        *zone_fixes.capabilities(),
        *cloudflare_fixes.capabilities(),
    )


class ResourceSearchDefinition(SearchDefinition):
    """A declaration's result opens the real thing it is a record of, else
    the machine, service or domain it belongs to."""

    @override
    def url(self, instance: Any) -> str:
        entity = Reference.parse(stood_for(instance))
        return page_url(entity.kind, entity.identity) if entity else services.home_url(instance)

    @override
    def untold(self, principal: Principal) -> QuerySet[ManagedResource] | None:
        return resource_context.untold_resources(principal)

    @override
    def listed(self, instance: Any) -> bool:
        provider = PROVIDERS.get(instance.kind)
        return provider is None or not provider.retired(instance)

    @override
    def title(self, instance: Any) -> str:
        return record_name(instance.kind, instance.spec or {}, instance.key)

    @override
    def columns(self, instance: Any) -> dict[str, str]:
        columns = super().columns(instance)
        return {**columns, "identifiers": "\n".join((columns["identifiers"], *search_lines(_filed(instance))))}

    @override
    def body(self, instance: Any) -> str:
        """What the record's page would say first: its readout's first row,
        then each setting its form shows, in the words the readout or the form
        says it in, and nothing its title already says."""

        spec, fields = shown_spec(instance.kind, instance.spec or {}), _spec_fields(instance.kind)
        shown = {name: value for name, value in spec.items() if name in fields and not _files(name, fields[name])}
        first, *rest = readout_rows(instance) or (ReadoutRow("", "", ""),)
        rows = (first, *(row for row in rest if shown.keys() & {*row.covers}))
        covered = {name for row in rows for name in row.covers}
        said = (
            *((row.label, row.desired or row.observed) for row in rows),
            *(
                (field_words(name, fields[name]), value_words(value, fields[name]))
                for name, value in shown.items()
                if name not in covered
            ),
        )
        title = self.title(instance)
        lines = ((label, " ".join(words.split())) for label, words in said)
        return "\n".join(f"{label}: {words}" for label, words in lines if words and words not in title)


def _filed(instance: Any) -> list[Any]:
    """What a record is found by and never shown: each field of its spec and
    its reading that holds an id, a hash or another record's name."""

    fields = _spec_fields(instance.kind)
    held = shown_spec(instance.kind, {**(instance.status or {}), **(instance.spec or {})})
    return [value for name, value in held.items() if _files(name, fields.get(name, {}))]


def _files(name: str, field: Mapping[str, Any]) -> bool:
    """Whether the field ``name`` holds an id, a hash (its declared pattern is
    hexadecimal), or the record another is filed under (``Names``)."""

    return (
        name.endswith(("_id", "_sha", "_sha256", "_ref"))
        or str(field.get("pattern", "")).startswith("^[0-9a-f")
        or bool(named_records(field) or named_records(field.get("items", {})))
    )


@cache
def _spec_fields(kind: str) -> dict[str, dict[str, Any]]:
    """The schema of each field a record of ``kind`` declares."""

    provider = PROVIDERS.get(kind)
    return whole_fields(provider.schema()) if provider is not None else {}


InfrastructureResourceQuery = create_model(
    "InfrastructureResourceQuery",
    __base__=BoundedQuery,
    kind=(
        one_of(PROVIDERS) | None,
        Field(default=None, description="Only the records of this type."),
    ),
)

SEARCH = ResourceSearchDefinition.of(
    ManagedResource,
    "key",
    ("spec", "status"),
    # Found by its key, and titled by the name it stands for.
    identifiers=("kind", "key"),
    badge_field="kind_label",
)
FIELDS = typed_keys(ManagedResourceRow)


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            RECORDS,
            "Records",
            "Everything HQ manages: what HQ expects and what is live.",
            Capability.READ,
            listing=ListRead(
                resource_context.list_managed_resources,
                InfrastructureResourceQuery,
                ManagedResourceListed,
                fields=FIELDS,
                filters=(
                    ListFilter(
                        "kinds", "Type", [(kind, each.label) for kind, each in PROVIDERS.items()], lookup="kind"
                    ),
                ),
            ),
            detail=DetailRead(resource_context.get_managed_resource, example="hq-dns"),
            identifier="key",
            search=SEARCH,
            web_route="control_plane:list",
            pass_principal=True,
        ),
    )
