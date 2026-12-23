from django.conf import settings
lazy from django.utils.functional import SimpleLazyObject

from hq.platform.application.domains import domain_navigation
from hq.platform.core import source
lazy from hq.platform.application.agent_access import pause_drawn
lazy from hq.platform.application.appearance import THEME_CHOICES, theme_for
lazy from hq.platform.application.page_reads import page_here
lazy from hq.platform.application.pages import offering_for
lazy from hq.platform.application.posture import TAILNET_TOOLS, asked
lazy from hq.platform.application.request.channel import channel_for_request
lazy from hq.platform.application.request.identity import signed_in
lazy from hq.platform.application.ui import button_classes


def site(_request):
    return {
        "SITE_NAME": settings.SEVERINO_SITE_NAME,
        "SITE_HOST": settings.SEVERINO_SITE_HOST,
        "HQ_REPOSITORY": source.REPOSITORY,
    }


def nav(request):
    """Primary-nav entries, grouped, with the active section flagged.

    A flat ordered sequence of links (``kind="item"``) and dropdowns
    (``kind="group"``), so the bar stays a fixed handful of controls however
    many sections exist. The entries derive from ``application.domains``, where
    a section declares itself once; this decides only which is active, and
    leaves out a section its reader may not open (``pages.offering_for``) or
    that shows only what a tool the install lacks reads (``page_reads.page_here``).
    """
    match = request.resolver_match
    # None on a page no route answered.
    namespace = match.namespace if match is not None else ""
    url_name = (match.url_name if match is not None else "") or ""
    current_route = f"{namespace}:{url_name}" if namespace else url_name

    entries: list[dict] = []
    groups: dict[str, dict] = {}
    exact = sectioned = ""
    offers = offering_for(request)
    for nav_item in domain_navigation():
        if not (offers.route(nav_item.route) and page_here(nav_item.route)):
            continue
        item = {
            "label": nav_item.label,
            # The route's name: the bar reverses it.
            "url": nav_item.route,
            # The exact route, not its namespace. A section with more than one
            # entry shares one namespace, so matching on that would light every
            # entry in the dropdown at once. An item with no namespace (the dashboard,
            # which lives at the root) matches on the bare url_name.
            "active": (
                (not namespace and url_name == nav_item.route)
                if not nav_item.namespace
                else current_route == nav_item.route
            ),
        }
        # An item with no group renders inline in the bar; a named group
        # collects its items into one dropdown.
        if not nav_item.group:
            entries.append({"kind": "item", "order": nav_item.order, **item})
            continue
        if nav_item.group not in groups:
            groups[nav_item.group] = {
                "kind": "group",
                "label": nav_item.group,
                "items": [],
                "active": False,
                "order": nav_item.order,
            }
            entries.append(groups[nav_item.group])
        groups[nav_item.group]["items"].append(item)
        if item["active"]:
            exact = nav_item.group
        # The first group a namespace's entries stand in is the section of its
        # pages that have no nav entry of their own, otherwise opening one makes
        # the current section vanish from the bar. An item with no namespace
        # shares one with every root page, so it can only light its group by
        # being the page itself.
        if nav_item.namespace and namespace == nav_item.namespace:
            sectioned = sectioned or nav_item.group
    # The page's own entry lights its group alone, wherever else its namespace stands.
    if lit := exact or sectioned:
        groups[lit]["active"] = True

    # The bar's controls are buttons of the bar look, though each holds markup
    # of its own (a mark, a count, a picture) that the button tag cannot.
    return {"nav_entries": entries, "bar_button": button_classes("bar")}


def auth_config(_request):
    return {"OIDC_ENABLED": settings.SEVERINO_OIDC_ENABLED}


def connection(request):
    """Which network this request came over, for the header badge.

    Address arithmetic and the configured proxy ranges, then whether the
    install has a tailnet, which the sections above already asked: no query of
    its own. The badge is on every page, so anything it costs is a cost every
    page pays; the panel behind it does the expensive part, and only when
    somebody opens it. Applying the proxy rule here keeps an opaque chain from
    being mislabeled as a local caller before the panel opens.
    """

    return {"CONNECTION_CHANNEL": SimpleLazyObject(lambda: _channel(request))}


def _channel(request) -> dict[str, str]:
    channel = channel_for_request(request)
    return {"label": channel.label, "tone": channel.tone(tailnet_here=asked(TAILNET_TOOLS))}


def agent_access(request):
    """Whether agents are paused, read lazily so templates without the menu cost nothing."""

    if signed_in(request) is None:
        return {}

    return {"agents_paused": SimpleLazyObject(pause_drawn)}


def appearance(request):
    """The theme `<html>` is drawn in, and the choices the menu offers.

    Lazy, so a fragment that never draws `<html>` never asks; anybody signed
    out follows the system without a query.
    """

    user = signed_in(request)
    return {
        "THEME": SimpleLazyObject(lambda: theme_for(user)),
        "THEME_CHOICES": THEME_CHOICES,
    }
