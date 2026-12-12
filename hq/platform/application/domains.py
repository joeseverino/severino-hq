"""One registry of every domain HQ composes: host sections and extensions alike.

A host section is declared in ``host_sections`` as an extension is by its
manifest, and nav and every surface that composes domains derive from this
registry; nothing downstream keeps a
list of its own. Group labels arrive from installed manifests at runtime, so
nothing here names an extension (``test_domains`` holds it).
"""

import itertools
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from functools import cache, partial
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.urls import URLResolver, get_resolver, get_urlconf

from . import host_sections
from .composed_providers import DERIVED_PROVIDERS, answered_by
from .derivations import derivation
from .derived_inputs import DASHBOARD_READS, QUEUE_READS, composed_variant
from .host_sections import HOST_ORDER_MACHINERY, Viewed
from .plugins import (
    NavigationGroup,
    NavigationItem,
    PluginIntegration,
    gather_attention,
    gather_cards,
    installed_integrations,
    source_cards,
)
from .process_caches import kept
from .records.declaration import Records
from .routes import reverse, routed
lazy from . import attention
lazy from .github_public import repository_key
lazy from .integrations import held_graph
lazy from .projection import read_once
lazy from .security import Capability, Principal, could_hold


# Runtime behavior is one typed, lazy ``PluginIntegration`` for both. The
# distribution facts (wheel, admission policy, source workflow, URL mount) stay
# the ``PluginManifest``'s alone, since an extension crosses a trust boundary
# and a host section crosses none and is never admitted.
@dataclass(frozen=True, slots=True)
class Domain:
    """A descriptor or a manifest, seen through one lens.

    ``origin`` exists for diagnostics and tests, not for behavior. A surface
    that renders domains differently depending on who supplied them would
    reintroduce exactly the host/extension asymmetry this registry removes.
    """

    id: str
    label: str
    origin: str
    navigation: tuple[NavigationItem, ...]
    integration: PluginIntegration = PluginIntegration()
    records: Records | None = None
    # A host section's ``DomainDescriptor.description``, or an extension manifest's.
    description: str = ""
    # What each nav group an extension's manifest adds is for; the host's own
    # say theirs in ``NAVIGATION_GROUPS``.
    groups: tuple[NavigationGroup, ...] = ()
    # What a reader of this domain holds: an extension's manifest's reads
    # (``mcp_read_capabilities``). Empty for a host section, whose items each
    # carry their own gate.
    read_capabilities: tuple[str, ...] = ()

    @property
    def bar_order(self) -> int:
        """Where this domain sits in the nav, for surfaces that follow the bar.

        A domain with no nav entry sorts last rather than first: it has no
        claim on a position the operator has learned.
        """

        return min((item.order for item in self.navigation), default=HOST_ORDER_MACHINERY)


def provided(provider: Callable[[], Any], principal: Principal) -> Any:
    """A dashboard or overview provider's answer, for ``principal`` when it reads one."""

    return provider.viewed(principal) if isinstance(provider, Viewed) else provider()


def reader_variant(principal: Principal) -> tuple[Any, ...]:
    """What a composition read for ``principal`` depends on: what they may read.

    The capabilities ``principal.permits`` honors, so readers who may read the
    same things share one answer whoever and wherever they are.
    """

    held = sorted(
        str(item.value if isinstance(item, Capability) else item)
        for item in principal.capabilities
        if could_hold(principal.interface, (item,))
    )
    return (tuple(held), *composed_variant())


@cache
def host_domains() -> tuple[Domain, ...]:
    return tuple(
        Domain(
            id=descriptor.id,
            label=descriptor.label,
            origin="host",
            navigation=descriptor.navigation,
            integration=descriptor.integration,
            records=descriptor.records,
            description=descriptor.description,
        )
        for descriptor in host_sections.HOST_DOMAINS
    )


def host_apps() -> list[str]:
    """The Django apps the host's domains own, for ``INSTALLED_APPS``."""

    return list(dict.fromkeys(app for descriptor in host_sections.HOST_DOMAINS for app in descriptor.apps))


def host_records() -> tuple[Records, ...]:
    return tuple(domain.records for domain in host_domains() if domain.records)


def records_of(resource: str) -> Records:
    """The record declaration for one resource; a typo fails at first use."""

    for records in host_records():
        if records.resource == resource:
            return records
    raise LookupError(f"No host domain declares records for {resource!r}.")


# What a whole host means by "recent". A week, so a quiet Tuesday does not read
# as a site nobody visits: long enough to be a shape, short enough to still be
# news. A writeup earns its traffic over months (analytics' own content window);
# a host is either serving this week or it is not. Every page asks
# ``host_traffic``, which passes it, so the pages and the graph mean one week.
HOST_TRAFFIC_DAYS = 7


def host_traffic(hosts: Collection[str]) -> dict[str, dict[str, int]]:
    """What each of ``hosts`` served over ``HOST_TRAFFIC_DAYS``, by its
    normalized name, from every host section that measures one."""

    served: dict[str, dict[str, int]] = {}
    for descriptor in host_sections.HOST_DOMAINS:
        if descriptor.traffic:
            served |= host_sections.load(descriptor.traffic)(set(hosts), days=HOST_TRAFFIC_DAYS)
    return served


def by_repository() -> dict[str, Any]:
    """Every record that names a GitHub repository, by its ``repository_key``.

    Read once per projection. Look one up with ``repository_key`` of the other
    side's URL or name.
    """

    def found() -> dict[str, Any]:
        named = {}
        for records in host_records():
            if field := records.repository:
                for record in host_sections.load(records.model).objects.exclude(**{field: ""}):
                    if key := repository_key(getattr(record, field)):
                        named[key] = record
        return named

    return read_once("records.by_repository", found)


def extension_domains() -> tuple[Domain, ...]:
    """Installed extensions, seen as domains.

    Not cached here: ``installed_plugins`` already is, and caching the derived
    view as well would mean two places to invalidate.
    """

    return tuple(
        Domain(
            id=plugin.id,
            label=plugin.name,
            origin="extension",
            navigation=plugin.navigation,
            integration=integration,
            description=plugin.description,
            groups=plugin.navigation_groups,
            read_capabilities=plugin.mcp_read_capabilities,
        )
        for plugin, integration in installed_integrations()
    )


def all_domains() -> tuple[Domain, ...]:
    """Every domain HQ composes, host and extension, in id order.

    Id order rather than nav order: this is the registry, and a caller wanting
    presentation order asks ``domain_navigation`` for it.
    """

    domains = tuple(sorted((*host_domains(), *extension_domains()), key=lambda domain: domain.id))
    # An id keys attribution on every surface that composes the two.
    shared = sorted({a.id for a, b in itertools.pairwise(domains) if a.id == b.id})
    if shared:
        raise ImproperlyConfigured(f"Two domains declare the id {', '.join(shared)}.")
    return domains


def composition() -> tuple[tuple[str, str, str], ...]:
    """Which function answers for each extension's part of a shared composition.

    A derivation that composes every domain varies by this: the same rows
    composed by other providers are another answer.
    """

    extensions = [domain for domain in all_domains() if domain.origin != "host"]
    return (
        *(
            (domain.id, field, answered_by(provider))
            for domain in extensions
            for field in DERIVED_PROVIDERS
            if (provider := getattr(domain.integration, field)) is not None
        ),
        *(
            (domain.id, rule.name, answered_by(rule.detect))
            for domain in extensions
            if domain.integration.findings is not None
            for rule in domain.integration.findings()
        ),
    )


def host_specs(kind: str) -> tuple[Any, ...]:
    """What the host's domains declare of one kind: connections, capabilities, resources, outbound work.

    Each is declared once beside its domain, in the provider shape an
    extension's integration has; no central list names any of them.
    """

    return tuple(
        spec
        for domain in host_domains()
        if (provider := getattr(domain.integration, kind)) is not None
        for spec in provider()
    )


def domain_navigation() -> tuple[NavigationItem, ...]:
    """The active URL configuration's navigation, in presentation order,
    before each request filters it by permission.

    Sorted by ``(order, label)`` so a tie between a host section and an
    extension resolves the same way every render rather than by registry
    ordering, which would make the bar depend on which extensions are
    installed.
    """

    declarations = tuple((domain.origin, domain.navigation) for domain in all_domains())
    return _navigation(get_resolver(get_urlconf()), declarations)


@kept
def _navigation(
    resolver: URLResolver, declarations: tuple[tuple[str, tuple[NavigationItem, ...]], ...]
) -> tuple[NavigationItem, ...]:
    """Static labels and placement for one resolver and set of domain declarations."""

    # An extension placing a host page moves it. The first placement in
    # presentation order wins if several extensions place the same page.
    placed = {item.route for origin, items in declarations if origin == "extension" for item in items}
    ordered = sorted(
        (item for origin, items in declarations for item in items if origin != "host" or item.route not in placed),
        key=lambda item: (item.order, item.label),
    )
    entries: dict[str, NavigationItem] = {}
    for item in ordered:
        entries.setdefault(item.route, item)

    # Resolve the first match even when it has no static title. A later
    # route of the same name must never supply its title instead.
    pending = set(entries)
    for view in routed(resolver):
        name = view.name
        if name in pending:
            pending.remove(name)
            if title := getattr(getattr(view.pattern.callback, "view_class", None), "page_title", ""):
                entries[name] = replace(entries[name], label=title)
            if not pending:
                break
    return tuple(entries.values())


@derivation("attention.queue", reads=QUEUE_READS, vary=composed_variant)
def domain_attention_items() -> tuple[dict[str, Any], ...]:
    """Everything, anywhere in HQ, that needs a decision: most urgent first.

    The composed queue, derived once per change of what it reads: each
    domain's finding rules' findings, host sections and extensions alike,
    raised under the domain (``FindingRule.domain``), and the held requests,
    each entry attributed to its source and carrying its own url
    (``gather_attention``).
    """

    raising = attention.raising_domains()
    return gather_attention(
        (domain.id, domain.label, _queue_of(domain.id), domain.read_capabilities)
        for domain in all_domains()
        if domain.id in raising
    )


def attention_urls() -> dict[str, str]:
    """Each domain that declares one, by id: the page its queue items are decided on together."""

    return {
        domain.id: domain.integration.attention_url()
        for domain in all_domains()
        if domain.integration.attention_url is not None
    }


def resources_of(domain: str) -> tuple[str, ...]:
    """The resources a domain declares, by name: what a reader of its records reads."""

    return held_graph().sections.get(domain, ())


def queue_sources() -> tuple[str, ...]:
    """Every domain that raises items on the queue, by id."""

    raising = attention.raising_domains()
    return tuple(domain.id for domain in all_domains() if domain.id in raising)


def _queue_of(domain: str) -> Callable[[], tuple[Any, ...]]:
    if domain == attention.APPROVALS:
        return attention.waiting_for_approval
    return partial(attention.raised, domain)


def domain_dashboard_cards(principal: Principal) -> tuple[dict[str, Any], ...]:
    """Every domain's headline reading as ``principal`` may read it, host
    sections and extensions alike, in nav order so the row reads in the same
    sequence as the sections above it. A domain reporting nothing takes no
    tile on the page an operator reads every day.
    """

    return tuple(card for section in domain_dashboard_sections(principal) for card in section["cards"])


def _given(cards: tuple[dict[str, Any], ...]) -> Callable[[], tuple[dict[str, Any], ...]]:
    return lambda: cards


@derivation("dashboard.sections", reads=DASHBOARD_READS, vary=reader_variant)
def domain_dashboard_sections(principal: Principal) -> tuple[dict[str, Any], ...]:
    """Keep each contributor's metrics together without naming its domain.

    Derived once per change of what the host's sections read, for each set of
    capabilities a reader holds; each extension's cards are a derivation of
    their own.
    """

    sections: list[dict[str, Any]] = []
    for domain in sorted(all_domains(), key=lambda domain: domain.bar_order):
        if domain.integration.dashboard is None:
            continue
        dashboard = domain.integration.dashboard
        home = reverse(domain.navigation[0].route) if domain.navigation else ""
        cards = source_cards(domain.id, domain.label, home, partial(provided, dashboard, principal), principal)
        if cards:
            sections.append({"id": domain.id, "label": domain.label, "cards": cards})
    # One validation still catches collisions across contributors.
    gather_cards((section["id"], _given(section["cards"])) for section in sections)
    return tuple(sections)
