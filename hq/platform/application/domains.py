"""One registry of every domain HQ composes: host sections and extensions alike.

A host section is declared in ``host_sections`` as an extension is by its
manifest, and one a person disabled is not here, as an extension that is
not installed is not. Nav and every surface that composes domains derive from
this registry; nothing downstream keeps a list of its own. Group labels arrive from installed manifests at runtime, so
nothing here names an extension (``test_domains`` holds it).
"""

import itertools
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any, cast

from django.core.exceptions import ImproperlyConfigured
from django.db.models import Manager, Model, QuerySet
from django.urls import URLResolver

from .composed_providers import DERIVED_PROVIDERS, answered_by
from .derivations import derivation
from .derived_inputs import DASHBOARD_READS, QUEUE_READS, composed_variant
from .plugins import (
    Composition,
    DashboardCard,
    NavigationGroup,
    NavigationItem,
    PluginIntegration,
    gather_attention,
    gather_cards,
    installed_integrations,
    source_cards,
)
from .process_caches import kept
from .projection import projected
from .record_errors import Sentence, worded
from .records.declaration import Records
from .routes import resolver_in_force, reverse, routed
from .section_declarations import HOST_ORDER_MACHINERY, Viewed, load
lazy from . import attention, plugins
lazy from .github_public import RepositoryKey, repository_key
lazy from .integrations import held_graph
lazy from .page_body import Section
lazy from .security import Principal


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

    return (tuple(sorted(map(str, principal.held))), *composed_variant())


def host_domains() -> tuple[Domain, ...]:
    """The host's sections that are enabled, seen as domains."""

    return _host_domains(plugins.composition())


@kept
def _host_domains(composed: Composition) -> tuple[Domain, ...]:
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
        for descriptor in composed.sections
    )


def host_records() -> tuple[Records, ...]:
    return tuple(domain.records for domain in host_domains() if domain.records)


def is_on(section: str) -> bool:
    """Whether the host's section ``section`` is there."""

    return any(domain.id == section for domain in host_domains())


def is_there(model: type[Model]) -> bool:
    """Whether ``model``'s section is enabled."""

    return model._meta.label_lower not in plugins.composition().absent_models


def there[M: Model](rows: QuerySet[M] | Manager[M]) -> QuerySet[M]:
    """``rows`` as another section reads them: none while theirs is disabled."""

    return rows.all() if is_there(rows.model) else rows.none()


def disabled_with(capability: str) -> Sentence:
    """The menu group the command ``capability`` is disabled with, or "" where no disabled section declares it."""

    for each in plugins.composition().off:
        declared = each.integration.capabilities() if each.integration.capabilities else ()
        of_records = each.records is not None and capability.startswith(f"{each.records.noun}.")
        if of_records or any(spec.name == capability for spec in declared):
            # A menu group HQ declares, never text a record carried.
            return cast(Sentence, each.switch)
    return worded("")


def disabled_resources() -> frozenset[str]:
    """The resources of the sections that are disabled, by name."""

    providers = (section.integration.resources for section in plugins.composition().off)
    return frozenset(spec.name for provider in providers if provider is not None for spec in provider())


def records_of(resource: str) -> Records:
    """The record declaration for one resource; a typo fails at first use.

    One of a disabled section still answers, since a module that names it may
    be loaded while the section is disabled and used once it is enabled.
    """

    composed = plugins.composition()
    for section in (*composed.sections, *composed.off):
        if section.records and section.records.resource == resource:
            return section.records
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
    for descriptor in plugins.composition().sections:
        if descriptor.traffic:
            served |= load(descriptor.traffic)(set(hosts), days=HOST_TRAFFIC_DAYS)
    return served


@projected
def by_repository() -> dict[RepositoryKey, Any]:
    """Every record that names a GitHub repository, by its ``repository_key``.

    Read once per projection. Look one up with ``repository_key`` of the other
    side's URL or name.
    """

    named = {}
    for records in host_records():
        if field := records.repository:
            for record in load(records.model).objects.exclude(**{field: ""}):
                if key := repository_key(getattr(record, field)):
                    named[key] = record
    return named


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

    Sorted by ``(order, page_name)`` so a tie between a host section and an
    extension resolves the same way every render rather than by registry
    ordering, which would make the bar depend on which extensions are
    installed.
    """

    declarations = tuple((domain.origin, domain.navigation) for domain in all_domains())
    return _navigation(resolver_in_force(), declarations)


@kept
def _navigation(
    resolver: URLResolver, declarations: tuple[tuple[str, tuple[NavigationItem, ...]], ...]
) -> tuple[NavigationItem, ...]:
    """Placement for one resolver and set of domain declarations."""

    # An extension placing a host page moves it. The first placement in
    # presentation order wins if several extensions place the same page.
    placed = {item.route for origin, items in declarations if origin == "extension" for item in items}
    titles = _titles(resolver)
    ordered = sorted(
        (item for origin, items in declarations for item in items if origin != "host" or item.route not in placed),
        key=lambda item: (item.order, titles.get(item.route, "")),
    )
    entries: dict[str, NavigationItem] = {}
    for item in ordered:
        entries.setdefault(item.route, item)
    return tuple(entries.values())


@kept
def _titles(resolver: URLResolver) -> Mapping[str, str]:
    """What each routed page calls itself, by its route's name; "" where the page says so only once it is drawn."""

    titles: dict[str, str] = {}
    for found in routed(resolver):
        # The first route of a name answers for it, titled or not.
        titles.setdefault(found.name, getattr(found.view, "page_tab", "") or getattr(found.view, "page_title", ""))
    return titles


def page_name(route: str) -> str:
    """What the page at ``route`` calls itself: the name wherever HQ lists it."""

    return _titles(resolver_in_force()).get(route, "")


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


def resources_of(domain: str) -> tuple[str, ...]:
    """The resources a domain declares, by name: what a reader of its records reads."""

    return held_graph().sections.get(domain, ())


def queue_sources() -> tuple[str, ...]:
    """Every domain that raises items on the queue, by id."""

    raising = attention.raising_domains()
    return tuple(domain.id for domain in all_domains() if domain.id in raising)


def _queue_of(domain: str) -> Callable[[], tuple[Any, ...]]:
    if domain == attention.APPROVALS:
        return attention.rows
    return partial(attention.raised, domain)


def domain_dashboard_cards(principal: Principal) -> tuple[DashboardCard, ...]:
    """Every domain's headline reading as ``principal`` may read it, host
    sections and extensions alike, in nav order so the row reads in the same
    sequence as the sections above it. A domain reporting nothing takes no
    tile on the page an operator reads every day.
    """

    return tuple(card for section in domain_dashboard_sections(principal) for card in section["cards"])


def dashboard_panels(principal: Principal) -> tuple[Section | None, ...]:
    """What each host section draws of its own on the dashboard, in the roster's order."""

    return tuple(load(each.panel)(principal=principal) for each in plugins.composition().sections if each.panel)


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
