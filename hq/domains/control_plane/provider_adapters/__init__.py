"""The modules HQ admits, and every declaration and reading they emit.

Admission is this closed tuple, owned by HQ, and its order is the registries'
order: a module outside it contributes nothing. What each module declares, and
what admitting one takes, is docs/Architecture.md#providers.
"""

from collections.abc import Collection, Iterable, Mapping
from typing import Any

from hq.platform.application.switched_on import EVERY

from ..inbound_spec import InboundSpec
from ..observations import glance, public_registry
from ..observations.contract import ObservationSpec, registry
from ..provider_spec import ConnectionKind
from . import (
    adguard,
    automation,
    caddy,
    calendar,
    cloudflare,
    declarations,
    forgejo,
    github,
    host,
    pocket_id,
    portainer,
    r2,
    tailscale,
    tls,
)

# A provider is its adapter, which brings its readings module's OBSERVATIONS
# with it. A source HQ reads with no connection a person makes and declares
# nothing of (HQ's own requests, the keyless public registries) has no
# adapter, so its readings module is admitted alone.
ADMITTED = (
    tls,
    github,
    forgejo,
    portainer,
    tailscale,
    declarations,
    caddy,
    adguard,
    cloudflare,
    r2,
    automation,
    calendar,
    pocket_id,
    host,
    glance,
    public_registry,
)

DECLARATIONS = tuple(definition for module in ADMITTED for definition in getattr(module, "DEFINITIONS", ()))

OBSERVATIONS: Mapping[str, ObservationSpec] = registry(
    tuple(spec for module in ADMITTED for spec in getattr(module, "OBSERVATIONS", ()))
)


def admitted(modules: Iterable[object], declaration: str) -> dict[str, Any]:
    """What the modules declare under ``declaration``, by provider, each
    named once, in admission order: their connections (``CONNECTIONS``) or
    the events they tell HQ of (``INBOUND``)."""

    found: dict[str, Any] = {}
    for provider, declared in (item for module in modules for item in getattr(module, declaration, {}).items()):
        if provider in found:
            raise ValueError(f"Two modules declare the {declaration} of {provider!r}.")
        found[provider] = declared
    return found


def undeclared_connections(definitions: Iterable[Any], connections: Collection[str]) -> list[str]:
    """Connection providers a kind names that no admitted module declares."""

    return sorted(
        {
            provider
            for definition in definitions
            for provider in (*definition.connection_providers, definition.issued_by)
            if provider and provider not in connections
        }
    )


def connection_uses(
    definitions: Iterable[Any], connections: Mapping[str, ConnectionKind], observations: Mapping[str, ObservationSpec]
) -> dict[str, tuple[str, ...]]:
    """What HQ does through each connection provider, by the names of the
    abilities the Connections page gives it: each kind it acts on or issues
    through it, each thing it is carried to look at, and each reading it feeds."""

    uses: dict[str, list[str]] = {provider: [] for provider in connections}
    for definition in sorted(definitions, key=lambda each: each.kind):
        for provider in (*definition.connection_providers, definition.issued_by):
            if provider:
                uses.setdefault(provider, []).append(definition.kind)
    for provider, carried in connections.items():
        uses[provider].extend(observer.name for observer in carried.composed(EVERY).observes)
    for kind, reading in sorted(observations.items()):
        if reading.provider:
            uses.setdefault(reading.provider, []).append(kind)
    return {provider: tuple(names) for provider, names in uses.items()}


CONNECTIONS: dict[str, ConnectionKind] = admitted(ADMITTED, "CONNECTIONS")
INBOUND: dict[str, InboundSpec] = admitted(ADMITTED, "INBOUND")
# A connection HQ does nothing through would read on its page as a credential
# held for no reason, so every one admitted is used.
USES = connection_uses(DECLARATIONS, CONNECTIONS, OBSERVATIONS)

if undeclared := undeclared_connections(DECLARATIONS, CONNECTIONS):
    raise ValueError(f"A kind names connection providers no admitted module declares: {undeclared}.")
if unused := sorted(provider for provider in CONNECTIONS if not USES[provider]):
    raise ValueError(
        f"HQ does nothing through {unused}: name it as a kind's connection_providers or issued_by, "
        "a reading's provider, or what the connection observes."
    )

__all__ = [
    "ADMITTED",
    "CONNECTIONS",
    "DECLARATIONS",
    "INBOUND",
    "OBSERVATIONS",
    "USES",
    "admitted",
    "connection_uses",
    "undeclared_connections",
]
