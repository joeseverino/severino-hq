"""What each kind of connection is called, how its credential can be held,
and the renderer's registry of the shapes they arrive in."""

from collections.abc import Mapping
from functools import cache
from typing import Any, get_args

from hq.platform.application.connections.contracts import UNKNOWN_CREDENTIAL
from hq.platform.application.switched_on import SwitchedOn, held

from .connection_shapes import RegistryVersion
from .provider_adapters import CONNECTIONS
from .provider_spec import ConnectionKind, ConnectionShape, Setting


@cache
def kinds_with(on: SwitchedOn) -> Mapping[str, ConnectionKind]:
    """Every connection provider as HQ uses it with the menu groups ``on`` enabled."""

    return frozendict({provider: kind.composed(on) for provider, kind in CONNECTIONS.items()})


def connection_kinds() -> Mapping[str, ConnectionKind]:
    """Every connection provider, declared by the provider module that uses it,
    as the sections enabled now use it."""

    return kinds_with(held())


@cache
def unread_with(on: SwitchedOn) -> frozenset[str]:
    """The readings and resource kinds only sections outside ``on`` show, which nothing reads."""

    parts = ((group, part) for kind in CONNECTIONS.values() for group, part in kind.sections.items())
    return frozenset(name for group, part in parts if on is not None and group not in on for name in part.kinds)


def unread_kinds() -> frozenset[str]:
    """Those of the sections disabled now."""

    return unread_with(held())


def _shapes() -> Mapping[str, ConnectionShape]:
    found: dict[str, ConnectionShape] = {}
    for kind in CONNECTIONS.values():
        if found.setdefault(kind.shape.name, kind.shape) is not kind.shape:
            raise ValueError(f"Two connection shapes are named {kind.shape.name!r}.")
    return frozendict(dict(sorted(found.items())))


# Every shape a connection arrives in, by name.
SHAPES = _shapes()

# The two facts most callers want, derived so neither can name a provider the
# other does not.
CONNECTION_CREDENTIALS: Mapping[str, str] = frozendict(
    {provider: kind.credential for provider, kind in CONNECTIONS.items()}
)
CONNECTION_LABELS: Mapping[str, str] = frozendict({provider: kind.label for provider, kind in CONNECTIONS.items()})
# The providers whose connection logs in to one machine (``ConnectionKind.logs_in``).
LOGS_IN = frozenset(provider for provider, kind in CONNECTIONS.items() if kind.logs_in)


def connection_credential(provider: str) -> str:
    """The credential model of one connection provider; unknown for a provider
    HQ does not model, whose credential it still holds."""

    return CONNECTION_CREDENTIALS.get(provider, UNKNOWN_CREDENTIAL)


def _entry(setting: Setting) -> dict[str, Any]:
    entry: dict[str, Any]
    if setting.url is not None:
        entry = {"source": "url", "index": setting.url}
    elif setting.item_field:
        entry = {"source": "field", "id": setting.item_field}
    else:
        entry = {"source": "field", "label": setting.label}
    for flag, stated in (("optional", setting.optional), ("secret", setting.secret), ("key", setting.names_key)):
        if stated:
            entry[flag] = True
    return entry


def _projection(shape: ConnectionShape) -> dict[str, dict[str, Any]]:
    provider: dict[str, Any] = {"source": "field", "label": "provider", "optional": True}
    if shape.default_provider:
        provider["default"] = shape.default_provider
    entries: dict[str, dict[str, Any]] = {
        "CONNECTION_REF": {"source": "connection_ref"},
        "MANAGES": {"source": "field", "label": "manages", "optional": True},
        "PROVIDER": provider,
        **{setting.name: _entry(setting) for setting in shape.settings},
    }
    return dict(sorted(entries.items()))


def projections() -> dict[str, dict[str, dict[str, Any]]]:
    """Every shape as the renderer's registry states it: each variable and
    where on the vault item it comes from."""

    return {name: _projection(shape) for name, shape in SHAPES.items()}


def _provider(kind: ConnectionKind) -> dict[str, str]:
    """What a connection that names only its provider is: the shape it arrives
    in, and its address where the provider has one."""

    found = {"label": kind.label, "projection": kind.shape.name}
    return found | {"address": kind.address} if kind.address else found


def renderer_registry() -> dict[str, Any]:
    """``hq/config/controller-connections.json``, which the renderer reads."""

    return {
        "schema_version": get_args(RegistryVersion)[0],
        "projections": projections(),
        "providers": {provider: _provider(kind) for provider, kind in sorted(CONNECTIONS.items())},
    }
