"""The read permissions an observer credential needs, per connection provider.

A registered reading states its own ``requires``; the reads below run through
a credential but are not registered readings yet, and each entry leaves this
list when its read becomes one. Each name is a member of its provider's table
in ``permissions``.
"""

from collections.abc import Mapping

from .permissions import Cloudflare, Permission, PocketID, Tailscale
lazy from .connection_kinds import CONNECTION_KINDS
lazy from .providers import provider_reads

# Reads an observer credential needs that neither a registered reading nor a
# resource kind's declared parts state: what the sweep asks for on the way to
# them. Everything else is derived from those declarations.
UNREGISTERED_READS: Mapping[str, tuple[tuple[Permission, str], ...]] = frozendict(
    {
        "cloudflare_api": ((Cloudflare.ACCOUNT_SETTINGS_READ, "The account and its analytics sites"),),
        # HQ's API and its clients' grants, read before each write, and the
        # clients, groups and claim mappings the Agents page reads them beside.
        "pocket_id": (
            (PocketID.APIS_READ, "HQ's API and its grants"),
            (PocketID.CLIENTS_READ, "Agent clients"),
            (PocketID.GROUPS_READ, "Who may sign an agent in"),
            (PocketID.CLAIM_MAPPING_POLICIES_READ, "What a token says of its person"),
        ),
        "tailscale": (
            (Tailscale.DEVICES_CORE_READ, "Tailnet devices"),
            (Tailscale.DEVICES_ROUTES_READ, "Advertised and approved routes"),
            (Tailscale.POLICY_FILE_READ, "Tailnet policy"),
            # The policy read needs it beside devices:core:read, the scopes table says.
            (Tailscale.DEVICES_POSTURE_ATTRIBUTES_READ, "Tailnet policy"),
        ),
    }
)


def observer_permissions(provider: str) -> tuple[Permission, ...]:
    """Every read permission this provider's observer credential needs, sorted:
    what each of its reads requires (``providers.provider_reads``), and the
    reads none declares."""

    found = {name for read in provider_reads().get(provider, ()) for name in read.permissions}
    found.update(name for name, _ in UNREGISTERED_READS.get(provider, ()))
    if kind := CONNECTION_KINDS.get(provider):
        found.update(name for observer in kind.observes for name in observer.requires)
    return tuple(sorted(found))


def credential_permissions(provider: str) -> tuple[Permission, ...]:
    """Every permission a scoped credential for ``provider`` is issued with,
    sorted: what its observer reads need and the writes its kind declares.
    Setup asks for these, and a replacement is minted with them."""

    kind = CONNECTION_KINDS.get(provider)
    return tuple(sorted({*observer_permissions(provider), *(kind.writes if kind else ())}))
