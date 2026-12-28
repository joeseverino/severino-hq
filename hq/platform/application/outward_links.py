"""Links out of HQ, as the dashboard offers them: each provider's own console
and each site this estate serves.
"""

lazy from urllib.parse import urlsplit

lazy from hq.config.networks import is_loopback
lazy from hq.domains.control_plane.providers import PROVIDERS
lazy from hq.platform.application.routes import reverse
lazy from hq.platform.core.network import host_of, split_endpoint

from .derivations import derivation
from .derived_inputs import ESTATE_READS, estate_variant
from .projection import projected
lazy from .connections.rows import connection_rows
lazy from .entity_links import provider_label
lazy from .pages import PageAction
lazy from .pins import DASHBOARD_LINK, pinned
lazy from .service_list import listed_service, listed_services
lazy from .services import Service
lazy from .web_addresses import web_url

# Where an offered link leads: a page HQ serves, or a web address elsewhere.
HQ_OWN = "hq"
OUTSIDE = "outside"


def consoles() -> tuple[tuple[str, str], ...]:
    """Connections that are a thing you can open, as (label, url).

    A console is reached at the host itself and an API at a path, so a proxy's
    web interface is offered and a DNS API is not, without a list naming either.
    A loopback address opens the reader's own machine, never the console.
    """

    found = []
    for connection in connection_rows():
        endpoint = web_url(connection.endpoint)
        if not endpoint or urlsplit(endpoint).path.strip("/") or is_loopback(host_of(endpoint)):
            continue
        found.append((provider_label(connection.provider) or connection.connection_ref, endpoint))
    return tuple(sorted(found))


def served_sites() -> tuple[tuple[str, str], ...]:
    """The listed services a browser can open, as (label, url).

    One is known to answer where a proxy forwards its name or its path ends at
    something HQ knows serves or redirects it. A DNS record alone says neither. A name HQ holds a socket to is
    where events arrive, not a page.
    """

    return tuple((service.hostname, href) for service in listed_services() if (href := site_of(service)))


def site_of(service: Service) -> str:
    """The address a browser opens a service at, "" for one it cannot open (``served_sites``)."""

    name, origin = service.hostname, service.origin
    public = service.served_by or any(PROVIDERS[claim.kind].public_effect for claim in service.claims)
    answered = service.path.serves_site or service.path.redirects_to
    answers = service.served_by or (origin and not origin.parked and (origin.routed or answered))
    if not answers or "*" in name or name in _sockets():
        return ""
    # A public name keeps https, which its provider may end in front of it.
    return web_url(f"{'http' if service.without_tls and not public else 'https'}://{name}")


def site_press(*hostnames: str) -> PageAction | None:
    """The press that opens the one site among ``hostnames``. Of several, each site's own page opens it."""

    sites = [(name, site) for name in hostnames if (site := site_of(listed_service(name)))]
    if len(sites) != 1:
        return None
    [(name, site)] = sites
    return PageAction("Open", site, title=f"Open {name}")


@projected
def _sockets() -> frozenset[str]:
    endpoints = (connection.endpoint for connection in connection_rows())
    return frozenset(host_of(endpoint) for endpoint in endpoints if endpoint.startswith(("ws://", "wss://")))


def _site(href: str) -> tuple[str, str]:
    """The site a web address opens, one over http and https on their own ports."""

    host, port = split_endpoint(href)
    return host, "" if port in ("80", "443") else port


def outward_links(user=None) -> tuple[list[dict[str, str]], bool]:
    """Everything HQ can open, and whether the operator has chosen a subset.

    Chosen rather than configured: which of these is worth a shortcut is a
    preference, and a preference belongs with the operator rather than in the
    deployment's environment. Nothing chosen means everything, because a panel
    that starts empty teaches nobody that it can be filled.
    """

    offered = offered_links()
    chosen = pinned(user, DASHBOARD_LINK)
    if not chosen:
        return offered, False
    return [item for item in offered if item["href"].lower() in chosen] or offered, True


@derivation("dashboard.links", reads=ESTATE_READS, vary=estate_variant)
def offered_links() -> list[dict[str, str]]:
    """Every link HQ can offer, derived once per change of what it is read from.

    The same for every reader: which of them a person chose is applied after.
    Each says whether it leads to a page of HQ's own (``where``), which opens
    in place, or outside, which only a web address can.
    """

    outside: dict[tuple[str, str], dict[str, str]] = {}
    for label, href in (*consoles(), *served_sites()):
        outside.setdefault(_site(href), {"label": label, "href": href, "where": OUTSIDE})
    return [
        {"label": "Health endpoint", "href": reverse("health_ready"), "where": HQ_OWN},
        *outside.values(),
    ]


def link_choices(user=None) -> list[tuple[dict[str, str], bool]]:
    """Every outward link, each with whether it has been chosen.

    The same list the panel shows, so the chooser cannot offer something the
    panel would not render or miss something it would.
    """

    chosen = pinned(user, DASHBOARD_LINK)
    offered = offered_links()
    return [(item, item["href"].lower() in chosen) for item in offered]
