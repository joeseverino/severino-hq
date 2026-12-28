"""The read permissions an observer credential needs, per connection provider.

A registered reading states its own ``requires``; the reads below run through
a credential but are not registered readings yet, and each entry leaves this
list when its read becomes one. Each name is a member of its provider's table
in ``permissions``.
"""

from collections.abc import Iterable, Mapping
from typing import Any

from .permissions import Cloudflare, Permission
lazy from .connection_kinds import CONNECTION_KINDS
lazy from .providers import provider_reads

# Reads an observer credential needs that neither a registered reading nor a
# resource kind's ``requires`` and parts state: what the sweep asks for on the way to
# them. Everything else is derived from those declarations.
UNREGISTERED_READS: Mapping[str, tuple[tuple[Permission, str], ...]] = frozendict(
    {
        "cloudflare_api": ((Cloudflare.ACCOUNT_SETTINGS_READ, "The account and its analytics sites"),),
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


def reads_alone(names: Iterable[Any]) -> tuple[Permission, ...]:
    """What a connection that manages nothing is asked for of the permissions
    ``names``: each that only reads, and for a write the read it includes."""

    return tuple(dict.fromkeys(read for name in names if (read := name.reading)))


def credential_permissions(provider: str, *, manages: bool) -> tuple[Permission, ...]:
    """Every permission a scoped credential for ``provider`` is issued with,
    sorted: what its observer reads need and the writes its kind declares. A
    connection that ``manages`` nothing is asked for its reads alone
    (``reads_alone``). Setup asks for these, and a replacement is minted with
    them."""

    kind = CONNECTION_KINDS.get(provider)
    asked = {*observer_permissions(provider), *(kind.writes if kind else ())}
    return tuple(sorted(asked if manages else reads_alone(asked)))
