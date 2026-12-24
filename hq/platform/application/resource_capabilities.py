"""What HQ can do with one managed resource, computed from what it knows.

Built from the controller's action policy, the settings gates and the resource
itself, with the same functions the operations enforce. Pages, the topology and
the resource list read this instead of testing kinds.
"""

import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import NamedTuple

lazy from django.conf import settings

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.observations.host import UNIT_KIND, HostUnitRecord
from hq.domains.control_plane.provider_spec import ControllerActionPolicy
from hq.domains.control_plane.providers import (
    PROVIDERS,
    controller_capability_registry,
    resource_home,
)

from .adoption import manages_through, observes_only as observes_through
from .checks import broken
from .derived_inputs import removals_pending
from .findings.steps import ByHand, Why
from .record_needs import LIFECYCLE_VERBS, acting
lazy from . import resource_operations
lazy from .action_links import Press
lazy from .capabilities import capability_words
lazy from .facts import records_of
lazy from .machines import connections_inside, container_context
lazy from .pages import PageAction

# Actions a person starts from a resource's page, in the order they lead.
PAGE_VERBS = (
    OperationRequest.Action.START,
    OperationRequest.Action.STOP,
    OperationRequest.Action.RESTART,
    OperationRequest.Action.RESET_FAILED,
    OperationRequest.Action.ENABLE,
    OperationRequest.Action.RECONCILE,
    OperationRequest.Action.RENEW,
)
CREATE_CAPABILITY = "infrastructure.resource.create"
# The create's mode on a machine the tailnet's device declaration already names.
MACHINE_DETAILS = "machine_details"
REMOVAL_CAPABILITY = "infrastructure.resource.remove"
UPDATE_CAPABILITY = "infrastructure.resource.update"
# The update's mode on a domain's mail page: a policy composed from its choices.
MAIL_POLICY = "mail_policy"
# Why a record HQ holds no declaration of offers no verb.


@dataclass(frozen=True, slots=True, kw_only=True)
class Allowed:
    enabled: bool
    reason: str = ""
    automatic: bool = False


class Offered(NamedTuple):
    """Whether a declaration's edit and its removal are offered.

    Decided once, so every page a declaration is shown on (its own, a
    domain's, a service's, the map's panel) offers the same. Each control is
    its command's (``PageAction.of`` its ``Press``), which says
    its words, address and method and leaves it out for a reader who may not
    run it.
    """

    edits: bool = False
    # As ``ResourceCapabilities.removal`` names it; empty when none is offered.
    removes: str = ""

    def edit(self, key: str, **query: str) -> PageAction | None:
        """The control that edits the declaration ``key``, where its edit is offered."""

        return PageAction.of(Press(UPDATE_CAPABILITY, key, query)) if self.edits else None

    def edit_in_row(self, key: str, here: str) -> PageAction | None:
        """The edit a list's row ends with, which comes back to ``here``. A refused
        one is left to the declaration's own page, which says why once."""

        found = self.edit(key, **({"next": here} if here else {}))
        return found if found is not None and not found.refusal else None

    def remove(self, key: str) -> PageAction | None:
        """The control that removes the declaration ``key``, in the words of how it is removed."""

        press = Press(REMOVAL_CAPABILITY, key, variant=_removal_variant(self.removes))
        return PageAction.of(press) if self.removes else None


def _removal_variant(removal: str) -> str:
    """Which of the removal command's words its button says: forgetting a
    record HQ only watches is its "forget" variant."""

    return "forget" if removal == "forget" else ""


@dataclass(frozen=True, slots=True)
class ResourceCapabilities:
    # Every verb the controller implements for this kind, except delete.
    actions: Mapping[str, Allowed]
    # "delete" at the provider, "forget" the declaration, or "unavailable".
    removal: str
    removal_reason: str
    observed_at: datetime | None
    unobserved_reason: str
    home: str
    offered: Offered
    removal_pending: bool = False

    @property
    def removal_variant(self) -> str:
        return _removal_variant(self.removal)

    @property
    def removal_words(self) -> str:
        return capability_words(REMOVAL_CAPABILITY, self.removal_variant)

    @property
    def page_verbs(self) -> tuple[OperationRequest.Action, ...]:
        """The verbs its page offers, in the order they lead; each press says
        why where it is held back (``CapabilitySpec.needs``)."""

        return tuple(verb for verb in PAGE_VERBS if verb in self.actions)


def _offered(resource: ManagedResource, provider, removal: str) -> Offered:
    # A record its source names now is that source's to write, by hand neither.
    if provider is not None and provider.sourced is not None and provider.sourced(resource):
        return Offered()
    # A withheld kind's form would print its spec; the domain that owns it
    # changes it. A kind with nothing an edit can change offers none.
    editable = provider is None or not (provider.withheld or not provider.editable)
    # With public DNS changes off, nothing live is deleted; forgetting a
    # declaration leaves it live, so stays.
    held = provider is not None and provider.public_effect and not settings.SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS
    removable = removal == "forget" or (removal != "unavailable" and not held)
    return Offered(editable, removal if removable else "")


def offered_changes(resources: Iterable[ManagedResource]) -> dict[str, Offered]:
    """What each declaration offers, by key, in one query however many there are."""

    resources = list(resources)
    if not resources:
        return {}
    pending = removals_pending()
    manages = manages_through()
    registry = controller_capability_registry().capabilities
    offered = {}
    for resource in resources:
        provider = PROVIDERS.get(resource.kind)
        capability = registry.get(resource.kind)
        removal_pending = resource.key in pending
        removal, _reason = _removal(
            provider,
            dict(capability.actions) if capability else {},
            removal_pending,
            observes_through(resource.kind, resource.spec, manages),
        )
        offered[resource.key] = _offered(resource, provider, removal)
    return offered


def kind_converges(kind: str) -> ControllerActionPolicy | None:
    """How the controller applies HQ's config for resources of this kind (its
    ``automatic`` says whether unasked), or None when it applies none."""
    capability = controller_capability_registry().capabilities.get(kind)
    policy = capability.actions.get("reconcile") if capability else None
    return policy if policy is not None and policy.mode == "apply" else None


def resource_capabilities(
    resource: ManagedResource,
    *,
    running: tuple[str, ...] | None = None,
    removal_pending: bool | None = None,
    manages=None,
) -> ResourceCapabilities:
    """``running`` is the lifecycle verbs the resource's state allows; left as
    None it is read from the latest sweep, and () leaves lifecycle verbs out.
    ``removal_pending`` left as None is read from the resource's operations.
    ``manages`` is an ``adoption.manages_through()`` test, shared by a caller
    asking about many resources; left as None it is built here."""
    provider = PROVIDERS.get(resource.kind)
    if removal_pending is None:
        removal_pending = resource.key in removals_pending()
    capability = controller_capability_registry().capabilities.get(resource.kind)
    policies = dict(capability.actions) if capability else {}
    if running is None:
        running = _running_verbs(resource) if LIFECYCLE_VERBS & policies.keys() else ()

    actions = {
        verb: _allowed(verb, policy, resource)
        for verb, policy in policies.items()
        if verb != "delete" and policy.mode == "apply" and (verb not in LIFECYCLE_VERBS or verb in running)
    }
    observes = observes_through(resource.kind, resource.spec, manages)
    removal, removal_reason = _removal(provider, policies, removal_pending, observes)

    return ResourceCapabilities(
        actions=actions,
        removal=removal,
        removal_reason=removal_reason,
        observed_at=resource.last_observed_at,
        unobserved_reason=provider.unobserved_reason if provider is not None else "",
        home=resource_home(resource),
        removal_pending=removal_pending,
        offered=_offered(resource, provider, removal),
    )


def declaration_actions(resource: ManagedResource | None) -> tuple[PageAction, ...]:
    """Edit and removal of the declaration ``resource``, as the page of what it
    declares (a machine, a domain) offers them; none when HQ keeps none."""

    if resource is None:
        return ()
    key = resource.key
    offered = resource_capabilities(resource).offered
    return tuple(filter(None, (offered.edit(key), offered.remove(key))))


def _allowed(verb: str, policy: ControllerActionPolicy, resource: ManagedResource) -> Allowed:
    found = broken(acting(verb), resource)
    return Allowed(enabled=found is None, reason=found.said if found else "", automatic=policy.automatic)


def _removal(provider, policies, removal_pending, observes_only) -> tuple[str, str]:
    if removal_pending:
        return "unavailable", "A removal is in progress."
    if provider is not None and provider.declaration_only:
        return "forget", ""
    if observes_only:
        # HQ can still stop managing it; it cannot delete it at the provider.
        return "forget", ""
    delete = policies.get("delete")
    if delete and delete.mode == "apply":
        return "delete", ""
    return "unavailable", (
        (provider.removal_gap if provider is not None else "")
        or (delete.reason if delete else "")
        or "HQ cannot remove this."
    )


def _running_verbs(resource: ManagedResource) -> tuple[str, ...]:
    spec = resource.spec or {}
    if resource.kind == UNIT_KIND:
        return next((_unit_verbs(unit) for unit in records_of(HostUnitRecord) if unit.unit == spec.get("unit")), ())
    running = container_context(spec.get("host", ""), spec.get("name", ""))["running"]
    return tuple(running.verbs) if running else ()


def _unit_verbs(record: HostUnitRecord) -> tuple[str, ...]:
    """The lifecycle verbs a unit's state, as last read, allows."""

    active = record.active
    return (
        *(("start",) if active in ("inactive", "failed") else ()),
        *(("restart",) if active == "active" else ()),
        # Clearing a failure also clears the count of systemd's own restarts.
        *(("reset-failed",) if active == "failed" or record.restarts else ()),
        *(("enable",) if record.file_state == "disabled" else ()),
    )


@dataclass(frozen=True, slots=True)
class ConnectionInside:
    """A connection HQ reaches machines through that runs inside one container.

    Stopping that container cuts the connection, and when the container's own
    verbs travel through it (``carries_its_verbs``), HQ cannot start it again.
    """

    connection_ref: str
    machines: tuple[str, ...]
    carries_its_verbs: bool
    # How the owner starts it again on its machine; None when no command can
    # be written for that machine's name.
    start: ByHand | None


def channels_inside(resource: ManagedResource) -> tuple[ConnectionInside, ...]:
    """The connections whose endpoint is this container (``machines.connections_inside``)."""

    spec = resource.spec or {}
    host = str(spec.get("host", "")).strip()
    name = str(spec.get("name", "")).strip()
    if not host or not name:
        return ()
    provider = PROVIDERS.get(resource.kind)
    acts_through = provider.connection_providers if provider is not None else ()
    own_ref = str(spec.get("connection_ref", "")).strip()
    # A container its unit runs is started by starting the unit, which also
    # starts what the unit runs first.
    supervised = resource_operations.supervision(resource)
    start = next(
        iter(
            ByHand.on(
                host,
                "Start container",
                f"systemctl start {shlex.quote(supervised.unit)}"
                if supervised is not None
                else f"docker start {shlex.quote(name)}",
                Why.CHANNEL,
            )
        ),
        None,
    )
    inside = (rows for (on, named), rows in connections_inside().items() if (on.lower(), named) == (host.lower(), name))
    return tuple(
        ConnectionInside(
            connection_ref=row.connection_ref,
            machines=tuple(dict.fromkeys(str(item) for item in row.reaches or () if item)),
            carries_its_verbs=row.provider in acts_through and own_ref in ("", row.connection_ref),
            start=start,
        )
        for rows in inside
        for row in rows
    )
