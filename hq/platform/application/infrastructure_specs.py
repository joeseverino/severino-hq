"""The records HQ manages: their commands and their readable resource."""

from collections.abc import Callable
from functools import cache, partial
from typing import Any, override

from django.utils.text import get_text_list
from pydantic import Field, create_model

from hq.domains.control_plane.models import REFERENCE_COLUMNS, ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND, UPLOADED_CERTIFICATE_KIND
from hq.domains.control_plane.providers import PROVIDERS, spec_withheld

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
from .adoption import ADOPT_SERVICE, AdoptServiceCommand, adopt_service
from .answers.managed import ManagedResourceListed, ManagedResourceRecord, ManagedResourceRow
from .cadence import CONTROLLER_REFRESH
from .certificates import UPLOAD, UploadCertificateCommand, store_certificate
from .command_fields import named_records
from .contracts import Effect
from .entity_links import kind_label, page_url, record_name
from .integration_specs import CapabilitySpec, DetailRead, ListFilter, ListRead, ResourceSpec, refused_when, typed_keys
from .labels import adding, capfirst, lower_first, one
from .policy_fixes import allow_reach, remove_empty_groups, remove_loopback_ports
from .records.commands import EDIT
from .references import Reference
from .resource_capabilities import MACHINE_DETAILS, refused_by_verb
from .resource_refusals import INFRASTRUCTURE
from .resources import BoundedQuery, one_of
from .search_contracts import SearchDefinition, search_lines
from .security import Capability
from .tailnet import POLICY_KIND as TAILNET_POLICY_KIND, TAILNET_KIND
lazy from .topology_estate import machine_nodes, stood_for


def _verb[Handler: Callable[..., Any]](action: str, handler: Handler) -> Handler:
    """``handler``, the command that asks for a record's ``action``, refused
    where the record's page would draw it held back (``refused_by_verb``)."""

    return refused_when(refused_by_verb(action))(handler)


def _acting(action: str) -> tuple[str, ...]:
    """The kinds whose controller may run ``action``, as each declares."""

    return tuple(
        kind for kind, provider in PROVIDERS.items() if getattr(provider.actions.get(action), "mode", "") == "apply"
    )


def _acted_on(action: str) -> str:
    """What ``action`` acts on, in words: the labels of the kinds that run it."""

    return get_text_list([lower_first(PROVIDERS[kind].label) for kind in _acting(action)], "or")


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            "infrastructure.resource.create",
            "",
            Effect.REMOTE_WRITE,
            Capability.MANAGE_INFRASTRUCTURE,
            infrastructure.ManagedResourceCommand,
            infrastructure.save_managed_resource,
            subject_resource="infrastructure",
            label=adding("record"),
            # A machine page's own create: details for a machine the tailnet's
            # declaration names, or a machine declared from nothing. A service
            # page offers each kind that could supply one of its parts.
            variants=(
                (MACHINE_DETAILS, "Add machine details"),
                (MACHINE_KIND, "Add this machine to HQ"),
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
            "key",
            "infrastructure",
            target_label="Record",
            target_help="The record to change.",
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
            subject_resource="infrastructure",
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
            "key",
            "infrastructure",
            target_label="Record",
            target_help="The record whose live version to keep.",
            label="Keep the live version",
            wants="keep the live version of {target}",
        ),
        CapabilitySpec(
            operations.ALLOW_UPLOADS,
            "Set a proxy in front of HQ to let through the largest upload HQ takes, then apply it.",
            Effect.REMOTE_WRITE,
            Capability.MANAGE_INFRASTRUCTURE,
            operations.OperationCommand,
            operations.allow_uploads,
            "key",
            "infrastructure",
            target_label="Record",
            target_help="The proxy record to change.",
            label="Let HQ's uploads through",
            wants="let HQ's uploads through {target}",
        ),
        CapabilitySpec(
            operations.ACTION_CAPABILITY[OperationRequest.Action.RECONCILE],
            "",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            operations.OperationCommand,
            _verb(OperationRequest.Action.RECONCILE, operations.request_reconcile),
            "key",
            "infrastructure",
            target_label="Record",
            target_help="The record to apply.",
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
            "key",
            "infrastructure",
            target_label="Record",
            target_help="The record to remove.",
            label="Remove a record",
            verb=OperationRequest.Action.DELETE.label,
            # A record HQ only watches is forgotten, and nothing live is touched.
            variants=(("forget", "Stop tracking"),),
        ),
        *(
            CapabilitySpec(
                operations.ACTION_CAPABILITY[action],
                summary,
                effect,
                Capability.MANAGE_INFRASTRUCTURE,
                operations.OperationCommand,
                _verb(action, partial(operations.request_lifecycle, action=action)),
                "key",
                "infrastructure",
                target_label=capfirst(_acted_on(action)),
                target_help=f"The {_acted_on(action)} to act on.",
                target_query=(("kinds", ",".join(_acting(action))),),
                execution_notes=(
                    "Refuse a record switched off in HQ, or one its kind cannot do this to.",
                    "Queue it once for the controller, which does it outside this request.",
                ),
                label=said.format(one(_acted_on(action))),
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
        ),
        CapabilitySpec(
            operations.ACTION_CAPABILITY[OperationRequest.Action.APPROVE_ROUTES],
            "Approve the routes a tailnet device already offers.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            operations.OperationCommand,
            _verb(OperationRequest.Action.APPROVE_ROUTES, operations.request_route_approval),
            "key",
            "infrastructure",
            target_label="Device",
            target_help="The tailnet device whose routes to approve.",
            target_query=(("kind", TAILNET_KIND),),
            execution_notes=(
                "Read what the device currently advertises and what is already approved.",
                "Queue one approval for the controller; the API call runs outside this request.",
                "Approve exactly the advertised set, so no other route is withdrawn.",
            ),
            label="Approve subnet routes",
            verb=OperationRequest.Action.APPROVE_ROUTES.label,
            wants="approve the subnet routes {target} offers",
        ),
        CapabilitySpec(
            "tailnet.reach.allow",
            "Allow a connection Tailscale blocks that a reading needs.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            operations.OperationCommand,
            allow_reach,
            "key",
            "infrastructure",
            target_label="Certificate",
            target_help="The certificate used by a machine HQ could not reach.",
            # Scoped to what it acts on, not to what it changes. The amendment
            # lands on the tailnet policy, but the thing an operator selects is the
            # certificate whose consumer went unread: the same split that keeps
            # `certificate.renew` off the tailnet ability.
            target_query=(("kind", CERTIFICATE_KIND),),
            execution_notes=(
                "Read the addresses and ports the last reading could not reach.",
                "Ask the policy whether it refuses each one, and keep only those it does.",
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
            remove_empty_groups,
            "key",
            "infrastructure",
            target_label="Tailscale policy",
            target_help="The Tailscale policy to change.",
            target_query=(("kind", TAILNET_POLICY_KIND),),
            execution_notes=(
                "Read HQ's copy of the policy and find the groups with no members that a rule names.",
                "Refuse when such a group is named anywhere else, since removing it would change what the policy means.",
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
            remove_loopback_ports,
            "key",
            "infrastructure",
            target_label="Tailscale policy",
            target_help="The Tailscale policy to change.",
            target_query=(("kind", TAILNET_POLICY_KIND),),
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
            _verb(OperationRequest.Action.RENEW, operations.request_certificate_renewal),
            "key",
            "infrastructure",
            target_label="Certificate",
            target_help="The certificate to renew.",
            target_query=(("kind", CERTIFICATE_KIND),),
            execution_notes=(
                "Read the certificate's settings and check its renewal rules.",
                "Queue one renewal for the controller, which does the work outside this request.",
                "Return what was queued and why, recorded under the caller's name.",
            ),
            label="Renew a certificate",
            verb=OperationRequest.Action.RENEW.label,
        ),
        CapabilitySpec(
            UPLOAD,
            "Hold a certificate and key you generated elsewhere, for HQ to install.",
            Effect.INFRASTRUCTURE_CHANGE,
            # Held only by an operator in the browser or at the host: a private key
            # never arrives with a token (security.HELD_ONLY_AT).
            Capability.UPLOAD_CERTIFICATE,
            UploadCertificateCommand,
            store_certificate,
            "key",
            "infrastructure",
            target_label="Certificate",
            target_help="The uploaded certificate record to hold it for.",
            target_query=(("kind", UPLOADED_CERTIFICATE_KIND),),
            execution_notes=(
                "Refuse a certificate that has expired or a key that does not match it.",
                "Seal the key to the controller, refusing when HQ has no sealing key.",
                "Record the names it covers and queue its install.",
            ),
            label="Upload a certificate",
            variants=(("replace", "Replace certificate"),),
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
        entity = Reference.parse(stood_for(instance, machine_nodes()))
        return page_url(entity.kind, entity.identity) if entity else services.home_url(instance)

    @override
    def listed(self, instance: Any) -> bool:
        provider = PROVIDERS.get(instance.kind)
        return provider is None or not provider.retired(instance)

    @override
    def title(self, instance: Any) -> str:
        return record_name(instance.kind, instance.spec or {}, instance.key)

    @override
    def columns(self, instance: Any) -> dict[str, str]:
        # A field that names another record holds HQ's filing of it, so it
        # is found and never shown.
        columns = super().columns(instance)
        return {**columns, "identifiers": "\n".join((columns["identifiers"], *search_lines(_filed(instance))))}

    @override
    def body(self, instance: Any) -> str:
        """The indexed text: each declared field once, as its record's form
        labels it. The status says only what it adds to the spec it
        reproduces."""

        titles, _named = _spec_fields(instance.kind)
        status = instance.status if isinstance(instance.status, dict) else {}
        spec = instance.spec if isinstance(instance.spec, dict) else {}
        fields = {**_declared(instance), **{name: value for name, value in status.items() if name not in spec}}
        filed = _filed(instance)
        return "\n".join(
            (
                *search_lines({name: value for name, value in fields.items() if name not in filed}, titles),
                *search_lines(instance.conditions),
            )
        )


def _filed(instance: Any) -> dict[str, Any]:
    """The fields of a record that name another one: the spec's (``Names``),
    and a reference its reading carries beside the spec (``REFERENCE_COLUMNS``),
    such as the connection a domain was read through."""

    _titles, named = _spec_fields(instance.kind)
    spec = _declared(instance)
    status = instance.status if isinstance(instance.status, dict) else {}
    return {
        **{name: value for name, value in spec.items() if name in named},
        **{name: value for name, value in status.items() if name in REFERENCE_COLUMNS and name not in spec},
    }


def _declared(instance: Any) -> dict[str, Any]:
    """The spec a record's index may hold; none for a withheld kind's (``ProviderSpec.withheld``)."""

    return instance.spec if isinstance(instance.spec, dict) and not spec_withheld(instance.kind) else {}


@cache
def _spec_fields(kind: str) -> tuple[dict[str, str], frozenset[str]]:
    """The titles a kind's spec gives its fields, which its record's form
    labels them by, and the fields that name other records (``Names``)."""

    provider = PROVIDERS.get(kind)
    said = provider.schema().get("properties", {}) if provider is not None else {}
    titles = {name: field["title"] for name, field in said.items() if "title" in field}
    filed = frozenset(
        name for name, field in said.items() if named_records(field) or named_records(field.get("items", {}))
    )
    return titles, filed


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
    ("spec", "status", "conditions"),
    # Found by its key, and titled by the name it stands for.
    identifiers=("kind", "key"),
    badge_field="kind_label",
)
FIELDS = typed_keys(ManagedResourceRow)


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            INFRASTRUCTURE,
            "Records",
            "Everything HQ manages: what HQ expects and what is live.",
            Capability.READ,
            listing=ListRead(
                resource_context.list_managed_resources,
                InfrastructureResourceQuery,
                ManagedResourceListed,
                fields=FIELDS,
                filters=(
                    ListFilter("kinds", "Type", [(kind, each.label) for kind, each in PROVIDERS.items()], "kind"),
                ),
            ),
            detail=DetailRead(resource_context.get_managed_resource, ManagedResourceRecord, example="hq-dns"),
            identifier="key",
            search=SEARCH,
            web_route="control_plane:list",
        ),
    )
