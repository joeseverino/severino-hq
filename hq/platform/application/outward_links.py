"""Links out of HQ.

Each provider's own console and the operator's declared links, as the
navigation offers them.
"""

lazy import json
lazy from urllib.parse import urlsplit

lazy from django.conf import settings

lazy from hq.platform.application.routes import reverse

from .derivations import derivation
from .derived_inputs import repositories_told
lazy from .connections.rows import connection_rows
lazy from .entity_links import provider_label
lazy from .pins import DASHBOARD_LINK, pinned
lazy from .published_sites import public_sites
lazy from .web_addresses import web_url

# Declared next to the domains that emit them, so a gateway can import the
# record without importing this reader. Re-exported here as the one name
# callers already use.

# Where an offered link leads: a page HQ serves, or a web address elsewhere.
HQ_OWN = "hq"
OUTSIDE = "outside"


def consoles() -> tuple[tuple[str, str, str], ...]:
    """Connections that are a thing you can open, as (label, sub, url).

    A console is reached at the host itself and an API at a path, so a proxy's
    web interface is offered and a DNS API is not, without a list naming either.
    None is hand-authored: a URL written into this repository is one
    deployment's address published to everyone who clones it, and stale for
    the deployment it belonged to.
    """

    found = []
    for connection in connection_rows():
        endpoint = connection.endpoint.strip()
        if not endpoint or "://" not in endpoint:
            continue
        parsed = urlsplit(endpoint)
        if parsed.path.strip("/"):
            continue
        found.append(
            (
                provider_label(connection.provider) or connection.connection_ref,
                connection.connection_ref,
                endpoint,
            )
        )
    return tuple(sorted(found))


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


@derivation(
    "dashboard.links",
    reads=(
        "control_plane.ManagedResource",
        "control_plane.ProviderConnection",
        # Where a certificate's names are installed is placed from what was swept.
        "control_plane.ProviderInventory",
        repositories_told,
        "projects.Project",
    ),
)
def offered_links() -> list[dict[str, str]]:
    """Every link HQ can offer, derived once per change of what it is read from.

    The same for every reader: which of them a person chose is applied after.
    Each says whether it leads to a page of HQ's own (``where``), which opens
    in place, or outside, which only a web address can.
    """

    outside = (
        *({"label": label, "sub": sub or "admin console", "href": href} for label, sub, href in consoles()),
        *({"label": hostname, "sub": sub or "public site", "href": href} for hostname, sub, href in public_sites()),
        *operator_links(),
    )
    return [
        {"label": "Health endpoint", "sub": "HQ's own health check", "href": reverse("health_ready"), "where": HQ_OWN},
        *({**link, "where": OUTSIDE} for link in outside),
    ]


def link_choices(user=None) -> list[tuple[dict[str, str], bool]]:
    """Every outward link, each with whether it has been chosen.

    The same list the panel shows, so the chooser cannot offer something the
    panel would not render or miss something it would.
    """

    chosen = pinned(user, DASHBOARD_LINK)
    offered = offered_links()
    return [(item, item["href"].lower() in chosen) for item in offered]


def operator_links() -> list[dict[str, str]]:
    """Extra dashboard links this deployment wants, from its own environment.

    A status page or a public site is a fact about one installation and belongs
    with its other deployment facts. Malformed input is ignored rather than
    fatal: a dashboard is where an operator goes to fix things, and refusing to
    render it over a bad link is the least useful moment to fail.
    """

    raw = settings.SEVERINO_DASHBOARD_LINKS.strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    return [
        {"label": str(item.get("label", ""))[:80], "sub": str(item.get("sub", ""))[:80], "href": href}
        for item in parsed
        if isinstance(item, dict) and (href := web_url(str(item.get("href", ""))[:500]))
    ]
