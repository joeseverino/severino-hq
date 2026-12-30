"""The callback URLs of the sites a sign-in proxy guards, which HQ declares
beside its API in Pocket ID (``ManagedResource.callbacks``)."""

from collections import defaultdict
from collections.abc import Iterable

from django.db import transaction

from hq.domains.control_plane.desired_state import write_desired
from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.observations.caddy import SERVER_KIND, CaddyRouteRecord, CaddyServerRecord
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND, RUNTIME_KIND
from hq.domains.control_plane.provider_adapters.pocket_id import API_RECORD, Callbacks
from hq.domains.control_plane.provider_spec import adapter

from . import agent_access
from .command_fields import REGISTERED
from .facts import records_of
from .paths import reads_whole
from .projection import projection_scope
from .security import Principal
from .site_servers import ROUTE_KIND, folders, reached_through
from .whereabouts import locate, signs_in_as


@transaction.atomic
def declare_api(_kinds: Iterable[str], *, principal: Principal) -> None:
    """HQ's API in Pocket ID, as the catalog this release composes says, and
    each sign-in proxy's callback URLs, as the readings a sweep stored say:
    those declared before stand while ``callbacks`` cannot tell."""

    if not agent_access.declare(principal=principal) or (found := callbacks()) is None:
        return
    api = ManagedResource.objects.select_for_update().get(key=API_RECORD)
    # HQ's own clients hold addresses of their own.
    guarded = {
        client: urls for client, urls in found.items() if client not in (api.spec["sign_in"], api.spec["manager"])
    }
    if guarded != (api.callbacks or {}):
        write_desired(api, callbacks=adapter(Callbacks).validate_python(guarded))


def callbacks() -> dict[str, list[str]] | None:
    """Where a sign-in proxy has each site it guards signed in to, by the
    client it signs people in as. None while any of it is unread: a server, a
    guarded site or a proxy's client HQ cannot tell. A list written from the
    rest would lock people out of what it leaves out."""

    with projection_scope():
        reached, servers = reached_through(), records_of(CaddyServerRecord)
        asked = folders() | {reached.get(each.connection_ref, "") for each in servers}
        routes = [(reached.get(each.connection_ref, ""), each) for each in records_of(CaddyRouteRecord)]
        if not servers or not all(each.running for each in servers) or asked - {on for on, _route in routes}:
            return None
        if not reads_whole((ROUTE_KIND, SERVER_KIND, CONTAINER_KIND, RUNTIME_KIND, REPOSITORY_KIND)):
            return None
        found: dict[str, set[str]] = defaultdict(set)
        for on, route in routes:
            proxies = [locate(address, on=on) for address in route.sign_ins]
            clients = {signs_in_as(proxy.host, proxy.container) for proxy in proxies}
            if not all(map(REGISTERED.fullmatch, clients)):
                return None
            # A name that leads to the proxy itself signs in there too.
            if not proxies and route.forwards_to:
                app = locate(route.forwards_to, on=on)
                clients = {signs_in_as(app.host, app.container)} - {""}
            for client in clients:
                found[client].add(f"https://{normalized_hostname(route.domain)}/oauth2/callback")
        return {client: sorted(addresses) for client, addresses in sorted(found.items())}
