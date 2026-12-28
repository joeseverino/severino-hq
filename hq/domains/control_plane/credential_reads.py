"""The read permissions an observer credential needs, per connection provider.

A registered reading states its own ``requires``; the reads below run through
a credential but are not registered readings yet, and each entry leaves this
list when its read becomes one. Each name is a member of its provider's table
in ``permissions``.
"""

from collections.abc import Iterable, Mapping
from typing import Any

from hq.platform.application.switched_on import EVERY, SwitchedOn, held

from .permissions import Cloudflare, Permission
lazy from .connection_kinds import CONNECTIONS, kinds_with
lazy from .providers import reads_with

# Reads an observer credential needs that neither a registered reading nor a
# resource kind's ``requires`` and parts state: what the sweep asks for on the way to
# them. Everything else is derived from those declarations.
UNREGISTERED_READS: Mapping[str, tuple[tuple[Permission, str], ...]] = frozendict(
    {
        "cloudflare_api": ((Cloudflare.ACCOUNT_SETTINGS_READ, "The account and its analytics sites"),),
    }
)


def reads_alone(names: Iterable[Any]) -> tuple[Permission, ...]:
    """What a connection that manages nothing is asked for of the permissions
    ``names``: each that only reads, and for a write the read it includes."""

    return tuple(dict.fromkeys(read for name in names if (read := name.reading)))


def credential_permissions(provider: str, *, manages: bool) -> tuple[Permission, ...]:
    """Every permission a scoped credential for ``provider`` is issued with now,
    for the sections that are enabled. Setup asks for these, and a replacement
    is minted with them."""

    return permissions_with(held(), provider, manages=manages)


def permissions_with(on: SwitchedOn, provider: str, *, manages: bool) -> tuple[Permission, ...]:
    """The same with the menu groups ``on`` enabled, sorted: what each of its
    reads requires (``providers.reads_with``), the reads none declares, and the
    writes its kind declares. A connection that ``manages`` nothing is asked for
    its reads alone (``reads_alone``)."""

    asked = {name for read in reads_with(on).get(provider, ()) for name in read.permissions}
    asked.update(name for name, _ in UNREGISTERED_READS.get(provider, ()))
    if kind := kinds_with(on).get(provider):
        asked.update(kind.writes, *(observer.requires for observer in kind.observes))
    return tuple(sorted(asked if manages else reads_alone(asked)))


def for_sections(provider: str, *, manages: bool) -> dict[Permission, str]:
    """Each permission a credential for ``provider`` is asked for only while a
    menu group's sections are enabled, with that group."""

    groups = CONNECTIONS[provider].sections.keys()
    every = permissions_with(EVERY, provider, manages=manages)
    return {
        name: group
        for group in groups
        for name in every
        if name not in permissions_with(frozenset(groups - {group}), provider, manages=manages)
    }


def without(provider: str, *, manages: bool) -> tuple[str, ...]:
    """The flags that have a mint task leave out what only a section disabled
    now uses: it runs in a checkout, which knows nothing of this HQ's choice."""

    asked = credential_permissions(provider, manages=manages)
    left = {group for name, group in for_sections(provider, manages=manages).items() if name not in asked}
    return tuple(word for group in sorted(left) for word in ("--without", group))
