"""What a page is made of, and what would fill it while it is empty.

A view names the things its page shows (``page_reads``) by their declared
names: a resource kind, a reading, or a connection provider for data that is
neither. Each one's declaration says which connection reads it, so an empty
page's remedy ("Connect Portainer"), the Connections page's order and whether
the install has anything to show there (``here``) follow from those names
alone, and none is written per page. A page that also shows something of HQ's
own names that too (``machine``), so it is always there.
"""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import KW_ONLY, dataclass
from typing import Any

from django.urls import URLResolver, resolve
lazy from django.utils.text import get_text_list

from hq.platform.application.url_query import with_query
lazy from hq.domains.control_plane.connection_kinds import CONNECTION_LABELS, connection_kinds
lazy from hq.domains.control_plane.models import ProviderConnection
lazy from hq.domains.control_plane.observations import OBSERVATIONS
lazy from hq.domains.control_plane.providers import PROVIDERS

from .derivations import derivation
from .process_caches import kept
from .routes import resolver_in_force, reverse, routed
lazy from .cadence import controller_possible
lazy from .connections.rows import connection_rows
lazy from .entity_links import NODE_KINDS
lazy from .facts import stored_snapshots


@dataclass(frozen=True, slots=True)
class Remedy:
    """What would fill an empty page: one line, a link when there is a page for it."""

    label: str
    url: str = ""
    _: KW_ONLY


def readers(names: Iterable[str]) -> tuple[str, ...]:
    """The connection providers that read these things, in the order named."""

    found: list[str] = []
    for name in names:
        declared, reading = PROVIDERS.get(name), OBSERVATIONS.get(name)
        found += [name, *(declared.connection_providers if declared else ()), *((reading.provider,) if reading else ())]
    return tuple(provider for provider in dict.fromkeys(found) if provider in connection_kinds())


def _tools(names: Iterable[str]) -> frozenset[str]:
    """The connection providers any one of which says the install has the tool
    of these things: those that read them, and the one a reading that takes
    no key names. None for a thing of HQ's own."""

    named = (OBSERVATIONS[name].tool for name in names if name in OBSERVATIONS)
    return frozenset((*readers(names), *filter(None, named)))


@derivation(
    "page_reads.held",
    reads=("control_plane.ProviderConnection", "control_plane.ProviderInventory"),
    compared=True,
)
def _held() -> tuple[str, ...]:
    """Each connection provider and each kind there is evidence of. A provider:
    a connection of it that HQ holds, one its controller no longer reports
    included, or a kind only it reads that something on the host answers for.
    A kind: something answers for it, or no connection is its tool and no sweep
    has said that nothing here answers. A read that failed is evidence too
    (``ProviderInventory.connected``)."""

    held = {row.provider for row in connection_rows()}
    stored = stored_snapshots()
    for kind in PROVIDERS.keys() | OBSERVATIONS.keys():
        rows, found = stored.get(kind, ()), readers((kind,))
        if any(row.connected for row in rows):
            held.add(kind)
            # A kind several providers read says only that one of them is here.
            if len(found) == 1:
                held.update(found)
        elif not rows and not _tools((kind,)):
            held.add(kind)
    return tuple(sorted(held))


def here(names: Iterable[str]) -> bool:
    """Whether the install has one of ``names``, each a connection provider
    or a kind, here where one that is its tool is; true of no names. It decides
    what HQ says and never who it lets in: admission stays on its settings."""

    asked = frozenset(names)
    if unknown := {name for name in asked - connection_kinds().keys() - OBSERVATIONS.keys() if name not in PROVIDERS}:
        raise LookupError(f"no connection is or reads a {', '.join(sorted(unknown))}")
    return not asked or not asked.union(_tools(asked)).isdisjoint(_held())


def unconnected(names: Iterable[str]) -> str:
    """The connections that would read ``names``, in words, where HQ holds none of them."""

    providers = readers(names)
    if not providers or not {row.provider for row in connection_rows()}.isdisjoint(providers):
        return ""
    return " or ".join(CONNECTION_LABELS[provider] for provider in providers)


def setup_part(provider: str) -> str:
    """The section of the Connections page on how to connect ``provider``, by its id."""

    return f"setup-{provider.replace('_', '-')}"


def setup_url(provider: str) -> str:
    """The Connections page, opened at how to connect ``provider``."""

    return with_query(reverse("control_plane:connections"), {"open": (part := setup_part(provider))}, fragment=part)


def remedy(names: Iterable[str]) -> Remedy | None:
    """The connection that would fill a page made of ``names``.

    The first that is already connected, at its row, since its state there says
    why nothing arrived; else how to connect one of those that read them, where
    this HQ can be given a connection.
    """

    providers = readers(names)
    if not providers:
        return None
    connected = dict(
        ProviderConnection.objects.filter(provider__in=providers)
        .order_by("connection_ref")
        .values_list("provider", "connection_ref")
    )
    page = NODE_KINDS["connection"].page
    for provider in providers:
        if provider in connected and page is not None:
            return Remedy(f"{CONNECTION_LABELS[provider]} connection", page(connected[provider]))
    if not controller_possible():
        return None
    named = f"Connect {get_text_list([CONNECTION_LABELS[each] for each in providers], 'or')}"
    if len(providers) == 1:
        return Remedy(named, setup_url(providers[0]))
    return Remedy(named, with_query(reverse("control_plane:connections"), {}, fragment="connection-setup-heading"))


@kept
def _pages(resolver: URLResolver) -> Mapping[str, Any]:
    """Each page of one URL configuration that names what it reads, by its route's name."""

    found: dict[str, Any] = {}
    for route in routed(resolver):
        found.setdefault(route.name, route.view)
    return {name: view for name, view in found.items() if getattr(view, "page_reads", ())}


def page_here(route: str) -> bool:
    """Whether the page ``route`` names shows a thing of HQ's own, or one of a
    tool this install has; true of one that names nothing it reads. What a
    reading holds takes no page away: one that is empty, refused or not made
    yet is the page's to say."""

    view = _pages(resolver_in_force()).get(route)
    return view is None or not all(_tools((name,)) for name in view.page_reads) or here(view.page_reads)


def pages_reading() -> tuple[Any, ...]:
    """Every routed page that names what it reads, once each."""

    return tuple(dict.fromkeys(_pages(resolver_in_force()).values()))


def need() -> dict[str, tuple[bool, int]]:
    """For each provider: whether the dashboard reads through it, and how many pages do."""

    found = resolve(reverse("dashboard")).func
    dashboard = getattr(found, "view_class", found)
    first = set(readers(getattr(dashboard, "page_reads", ())))
    counts = Counter(provider for view in pages_reading() for provider in readers(view.page_reads))
    return {provider: (provider in first, count) for provider, count in counts.items()}
