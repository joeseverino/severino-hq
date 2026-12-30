"""Operator discovery across HQ's declared resources and commands."""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from hq.domains.control_plane.names import normalized_hostname
from hq.platform.application.url_query import with_query

from .capabilities import CapabilitySpec, capability_registry
from .command_routes import command_url
from .command_targets import as_here, page_named, starting_page
from .connections.catalog import connection_catalog
from .connections.lifecycle import UNREADABLE
from .connections.reachable import ConnectionAbility, ConnectionSpec
from .contracts import route_url
from .effects import Effect
from .entity_links import entity_link
from .facts import in_zone
from .findings.rule_table import rule_url
from .findings.rules import finding_rules
from .integrations import held_graph
from .labels import dotted
from .machines import UNANSWERED
from .moments import when
from .page_reads import here
from .pages import Offering
from .security import Capability, Principal
from .tone import Toned
from .topology_lenses import topology_lenses
from .ui import counted
lazy from .estate import estate_reading
lazy from .instances import taken_by
lazy from .projection import projection_scope
lazy from .service_list import served_on

_MATCHING_ABILITY_BADGE_LIMIT = 3
_SEARCH_WORD = re.compile(r"[a-z0-9]+")
# An exact name or address outranks any number of partial word matches.
_EXACT = 1000


@dataclass(frozen=True, slots=True)
class DiscoveryItem:
    kind: str
    name: str
    label: str
    summary: str
    url: str
    destination_label: str
    badges: tuple[str, ...]
    search_terms: tuple[str, ...] = ()
    # What else it is asked for as whole: an address, or the state that sets it apart.
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Results:
    """One group of what a search found, best first: each match as the box
    offers it, and for records as the page draws it."""

    key: str
    label: str
    options: tuple[DiscoveryItem, ...]
    rows: Sequence[Any] = ()


def _matches(item: DiscoveryItem, query: str) -> bool:
    # An item is found by its own words. Its badges are its state and effect,
    # which many items share, so a search for one would find them all: only one
    # that does not answer is found by it (``_troubled``).
    return _holds_name(item, query) or _contains_all(
        (_own_name(item), item.label, item.summary, *item.search_terms, *item.aliases), query
    )


def _troubled(state: Toned) -> tuple[str, ...]:
    """The words a machine or connection that does not answer is looked for by."""

    return ("unreachable", state.label) if state in UNREADABLE or state in UNANSWERED else ()


def _holds_name(item: DiscoveryItem, query: str) -> bool:
    """A domain holds every hostname under it."""

    return item.kind == "zone" and in_zone(query, normalized_hostname(item.name))


def _exact(item: DiscoveryItem, query: str) -> bool:
    return normalized_hostname(query) in map(normalized_hostname, (_own_name(item), item.label, *item.aliases))


def _own_name(item: DiscoveryItem) -> str:
    """The name an item goes by: a connection's without the controller that
    holds it, which is where it is read and never what it is. Searching
    `example` finds `example-dns`, never every credential a controller
    named `example-host` holds."""

    return item.name.rpartition(":")[2] if item.kind == "connection" else item.name


def _contains_all(values: tuple[str, ...], query: str) -> bool:
    terms = _SEARCH_WORD.findall(query.casefold())
    words = _SEARCH_WORD.findall(" ".join(values).casefold())
    # Two-letter input is a person beginning a word, not permission to match
    # the same two characters in the middle of everything. `sp` should find
    # splits and spending; it should never find infrastructure.
    return all(any(word.startswith(term) if len(term) <= 2 else term in word for word in words) for term in terms)


def _term_score(value: str, term: str) -> int:
    words = _SEARCH_WORD.findall(value.casefold())
    if term in words:
        return 12
    if any(word.startswith(term) for word in words):
        return 8
    if len(term) > 2 and any(term in word for word in words):
        return 3
    return 0


def _match_score(item: DiscoveryItem, query: str) -> int:
    """Prefer what an operator named over incidental supporting evidence, its whole name over all."""

    terms = _SEARCH_WORD.findall(query.casefold())
    return _EXACT * _exact(item, query) + sum(
        max(
            *(_term_score(value, term) * 4 for value in (item.label, _own_name(item))),
            _term_score(item.summary, term) * 2,
            *(_term_score(value, term) for value in (*item.search_terms, *item.aliases)),
        )
        for term in terms
    )


def _ranked(items: tuple[DiscoveryItem, ...], query: str) -> tuple[DiscoveryItem, ...]:
    """The items best match first, or as declared when nothing was asked."""

    if not query:
        return items
    return tuple(sorted(items, key=lambda item: _match_score(item, query), reverse=True))


def ranked_results(groups: Iterable[Results], query: str) -> tuple[Results, ...]:
    """The groups that found something, the one holding the best match first:
    the one order the search page, its box and the API list what they find in."""

    found = [group for group in groups if group.options]
    if query:
        found.sort(key=lambda group: max(_match_score(item, query) for item in group.options), reverse=True)
    return tuple(found)


def record_results(found: Mapping[str, Any]) -> tuple[Results, ...]:
    """The records ``global_search`` found, a group for each scope. One with no
    page of its own, an audit entry, opens the log at the same search."""

    log = with_query(route_url("core:audit_list"), {"q": found["query"]})
    return tuple(
        Results(
            f"scope-{group['scope']}",
            group["label"],
            tuple(
                DiscoveryItem(
                    kind=group["scope"],
                    name=str(row["id"]),
                    label=row["title"],
                    summary="".join(text for text, _matched in row["snippet"]),
                    url=row["url"] or log,
                    destination_label=when(row["timestamp"]) if row["timestamp"] else "",
                    badges=(row["badge"],),
                )
                for row in group["items"]
            ),
            group["items"],
        )
        for group in found["groups"]
    )


def _matching(items: tuple[DiscoveryItem, ...], query: str) -> tuple[DiscoveryItem, ...]:
    return _ranked(tuple(item for item in items if _matches(item, query)), query)


def _ability_contains_any(ability: ConnectionAbility, query: str) -> bool:
    return any(
        _contains_all((ability.name, ability.label, ability.summary), term)
        for term in _SEARCH_WORD.findall(query.casefold())
    )


def _matching_ability_labels(spec: ConnectionSpec, query: str) -> tuple[str, ...]:
    """Name why a connection matched instead of showing an opaque family hit."""

    terms = query.casefold().split()
    if not terms:
        return ()
    labels = tuple(ability.label for ability in spec.abilities if _ability_contains_any(ability, query))
    visible = labels[:_MATCHING_ABILITY_BADGE_LIMIT]
    hidden = len(labels) - len(visible)
    if not hidden:
        return visible
    return (*visible, f"+{hidden} more")


def _command_item(spec: CapabilitySpec, executors: tuple[str, ...]) -> DiscoveryItem | None:
    """A command as search offers it: its form, or the page a person starts
    it from (``reached_from``), Notifications for the press of a workflow's step
    (``instances.taken_by``), whose form opens only from an instance;
    ``None`` for one only its own page sends."""

    url, destination = command_url(spec.name), ""
    if spec.reached_from or taken_by(spec.name):
        start = starting_page(spec) if spec.reached_from else page_named("notifications")
        if start is None:
            return None
        destination, url = start
    return DiscoveryItem(
        kind="command",
        name=spec.name,
        label=spec.title,
        summary=spec.summary if spec.effect is Effect.DESTRUCTIVE else "",
        url=url,
        destination_label=destination,
        badges=(spec.effect.label, *(f"via {label}" for label in executors)),
        search_terms=(spec.summary,),
    )


def _offered(item: DiscoveryItem, principal: Principal) -> tuple[DiscoveryItem, ...]:
    """Each instance offering ``principal`` the press of a workflow's step
    ``item`` is, named by what it is of; else ``item``."""

    if (way := taken_by(item.name)) is None:
        return (item,)
    of = way.by_instance()
    return tuple(
        replace(item, url=way.press_url(key, item.name, offer.on), summary=way.about(of[key][1]))
        for key, offers in way.offers(item.name, principal).items()
        for offer in offers
        if key in of
    ) or (item,)


def _executors(connections: tuple[ConnectionSpec, ...]) -> dict[str, tuple[str, ...]]:
    """Each command a connection's ability runs (``ConnectionAbility.capability``),
    to the labels of those abilities: what the command runs through."""

    found: dict[str, dict[str, None]] = {}
    for connection in connections:
        for ability in connection.abilities:
            if ability.capability:
                found.setdefault(ability.capability, {}).setdefault(ability.label, None)
    return {name: tuple(labels) for name, labels in found.items()}


def _lens_url(name: str) -> str:
    base = route_url("control_plane:topology")
    return with_query(base, {"lens": name}) if base else ""


def _live_connection_item(group, connection) -> DiscoveryItem:
    instance = connection.instance
    abilities = tuple(state.ability for state in connection.abilities)
    link = entity_link("connection", instance.label)
    named = link.label
    return DiscoveryItem(
        kind="connection",
        name=instance.id,
        label=named,
        # What kind of connection it is. Its address and its identifiers are
        # searched, and shown on its own page.
        summary=group.spec.label if group.spec.label != named else "",
        url=link.url or route_url(group.spec.web_route),
        destination_label="",
        badges=(connection.lifecycle.label,),
        aliases=_troubled(connection.lifecycle),
        search_terms=(
            instance.label,
            group.spec.label,
            group.spec.summary,
            instance.kind,
            instance.detail,
            instance.endpoint,
            *(fact.label for fact in instance.facts),
            *(fact.value for fact in instance.facts),
            *(target.label for target in instance.targets),
            *(dependency.label for dependency in instance.dependencies),
            *(ability.name for ability in abilities),
            *(ability.label for ability in abilities),
            *(ability.summary for ability in abilities),
            *connection.missing_scopes,
        ),
    )


def _estate_items() -> tuple[DiscoveryItem, ...]:
    """Machines, services and domains, in that order among equal matches, from the catalogs their pages read."""

    estate = estate_reading()
    machines = tuple(
        DiscoveryItem(
            kind="machine",
            name=machine.name,
            label=machine.name,
            summary=str(
                dotted(
                    ", ".join(role.label for role in machine.roles),
                    machine.role,
                    counted(len(serves), "service") if (serves := served_on(machine.name)) else "",
                )
            ),
            url=machine.url,
            destination_label="Machine",
            badges=(machine.state.label,),
            aliases=tuple(
                term
                for term in (
                    *machine.aliases,
                    *_troubled(machine.state),
                    machine.declaration,
                    *((machine.presence.name, machine.presence.dns_name) if machine.presence else ()),
                    *machine.addresses,
                    *machine.public_addresses,
                )
                if term
            ),
        )
        for machine in estate.machines
    )
    services = tuple(
        DiscoveryItem(
            kind="service",
            name=service.hostname,
            label=service.hostname,
            summary=service.origin.headline if service.origin else "",
            url=service.url,
            destination_label="Service",
            badges=(),
            aliases=tuple(service.aliases),
        )
        for service in estate.services
    )
    domains = tuple(
        DiscoveryItem(
            kind="zone",
            name=domain,
            label=domain,
            summary="Domain",
            url=entity_link("zone", domain).url,
            destination_label="Domain",
            badges=(),
        )
        for domain in estate.domains
    )
    return (*machines, *services, *domains)


def estate_search(query: str, *, principal: Principal) -> tuple[DiscoveryItem, ...]:
    """Machines, services and domains matching ``query``, best first."""

    if not query.strip() or not principal.permits(Capability.READ):
        return ()
    return _matching(_estate_items(), query)


def command_center(query: str, *, principal: Principal) -> dict[str, tuple[DiscoveryItem, ...]]:
    """Every page, command and place ``principal`` may open that matches ``query``, of the tools the install has.

    With nothing asked they are what HQ declares: the machines, the connections
    and each workflow under way are read once there is something to find among
    them.
    """

    with projection_scope():
        return _command_center(query, principal=principal)


def _command_center(query: str, *, principal: Principal) -> dict[str, tuple[DiscoveryItem, ...]]:
    connections = tuple(spec for spec in held_graph().connections.values() if spec.permitted_to(principal))
    commands = _matching(_command_items(connections, principal), query)
    views, checks = _questions(principal)
    return {
        "estate": estate_search(query, principal=principal),
        "pages": _matching(_page_items(principal), query),
        "commands": tuple(each for item in commands for each in _offered(item, principal)) if query else commands,
        "connections": _matching(
            (*(connected(principal) if query else ()), *_connection_items(connections, query)), query
        ),
        "views": _matching(views, query),
        "checks": _matching(checks, query),
    }


def connected(principal: Principal) -> tuple[DiscoveryItem, ...]:
    """Each connection the install holds that ``principal`` may read, by its own name."""

    return tuple(
        _live_connection_item(group, connection)
        for group in connection_catalog(principal=principal)
        for connection in group.connections
    )


def _page_items(principal: Principal) -> tuple[DiscoveryItem, ...]:
    """Each page HQ lists for ``principal``: the navigation's, then any other a
    resource is read on. One says the menu it is in, which tells two of a name
    apart, and is found by the words of every resource it shows."""

    offers = Offering(None, principal)
    menus = {item.route: item.group for item in offers.menu}
    words: dict[str, tuple[str, ...]] = dict.fromkeys(menus, ())
    for spec in held_graph().resources.values():
        route = spec.web_route
        if spec.permitted_to(principal) and route_url(route) and (route in words or offers.lists(route)):
            words[route] = (*words.get(route, ()), spec.name, spec.label, spec.summary)
    return tuple(
        DiscoveryItem(
            kind="page",
            name=name,
            label=name,
            summary=menu if (menu := menus.get(route, "")) != name else "",
            url=url,
            destination_label="",
            badges=(),
            search_terms=terms,
        )
        for route, terms in words.items()
        for name, url in (page_named(route),)
    )


def _command_items(connections: tuple[ConnectionSpec, ...], principal: Principal) -> tuple[DiscoveryItem, ...]:
    """The commands ``principal`` may run that search can open."""

    executors = _executors(connections)
    return tuple(
        item
        for spec in capability_registry()
        if spec.permitted_to(principal) and all(map(here, spec.about_tools))
        if (item := _command_item(as_here(spec), executors.get(spec.name, ()))) is not None
    )


def _connection_items(permitted: tuple[ConnectionSpec, ...], query: str) -> tuple[DiscoveryItem, ...]:
    return tuple(
        DiscoveryItem(
            kind="connection",
            name=spec.name,
            label=spec.label,
            summary="",
            url=route_url(spec.web_route),
            destination_label="",
            badges=_matching_ability_labels(spec, query),
            search_terms=(
                spec.summary,
                *(term for ability in spec.abilities for term in (ability.name, ability.label, ability.summary)),
            ),
        )
        for spec in permitted
    )


def _questions(principal: Principal) -> tuple[tuple[DiscoveryItem, ...], tuple[DiscoveryItem, ...]]:
    """The topology lenses and the finding rules a reader may open.

    Each is a question about the graph rather than a thing in it, so it costs
    no query to offer: the declarations are static and the projection is
    derived only once the operator opens one. A rule is offered, not the claims
    it would make, which would derive the whole projection on every keystroke.
    """

    if not principal.permits(Capability.READ):
        return (), ()
    views = tuple(
        DiscoveryItem(
            kind="view",
            name=lens.name,
            label=lens.label,
            summary="",
            url=_lens_url(lens.name),
            destination_label="",
            badges=(),
            search_terms=(lens.summary,),
        )
        for lens in topology_lenses()
    )
    checks = tuple(
        DiscoveryItem(
            kind="check",
            name=rule.name,
            label=rule.title,
            summary="",
            url=rule_url(rule.name),
            destination_label="",
            badges=(rule.severity.urgency,),
        )
        for rule in finding_rules()
        if here(rule.tools)
    )
    return views, checks
