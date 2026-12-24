"""Where a named route is, worked out once.

Every node of the topology, the queue and the catalogs carries links to its own
pages, so one queue asks for several hundred addresses, most of them the same
few dozen, and Django works each out afresh. The routes are fixed for the life
of the process, so ``reverse`` here is Django's, remembered, and ``routed_to``
remembers what an address opens the same way. ``routed`` is the
one walk of the URL configuration, for whatever lists its routes.
"""

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, NamedTuple

from django.urls import (
    Resolver404,
    URLPattern,
    URLResolver,
    get_resolver,
    get_script_prefix,
    get_urlconf,
    resolve,
    reverse as _reverse,  # noqa: TID251 - the one caller of Django's
)

from .projection import projected


# Keyed by everything Django's answer depends on, including the script prefix
# and the URL configuration in force.
@lru_cache(maxsize=4096)
def _resolved(
    urlconf: Any,
    prefix: str,
    current_app: Any,
    viewname: Any,
    args: tuple,
    kwargs: tuple,
) -> str:
    return _reverse(viewname, urlconf=urlconf, args=args or None, kwargs=dict(kwargs) or None, current_app=current_app)


@projected
def _in_force() -> tuple[Any, str]:
    """The URL configuration and script prefix this projection is served under.

    Fixed for one request, and dearer to ask Django for than the remembered
    lookup they key, so a projection asks once.
    """

    return (get_urlconf(), get_script_prefix())


def reverse(viewname, urlconf=None, args=None, kwargs=None, current_app=None) -> str:
    """Django's ``reverse``, with the same arguments and the same answer."""

    serving, prefix = _in_force()
    try:
        return _resolved(
            urlconf if urlconf is not None else serving,
            prefix,
            current_app,
            viewname,
            tuple(args or ()),
            tuple(sorted((kwargs or {}).items())),
        )
    except TypeError:
        # Something unhashable was passed (a view callable, a list argument),
        # which Django answers directly.
        return _reverse(viewname, urlconf=urlconf, args=args, kwargs=kwargs, current_app=current_app)


class Routed(NamedTuple):
    """The view an address opens and what the address names for it. It says
    nothing of who asks, so one answer is every reader's."""

    view: Callable[..., Any]
    named: Mapping[str, Any]


@lru_cache(maxsize=4096)
def _matched(urlconf: Any, path: str) -> Routed | None:
    try:
        found = resolve(path, urlconf)
    except Resolver404:
        return None
    return Routed(found.func, frozendict(found.kwargs))


def routed_to(path: str) -> Routed | None:
    """What HQ routes ``path`` to, or None where it routes nothing. Whether a
    reader may open it is the caller's to ask, each time (``pages.Offering``)."""

    return _matched(_in_force()[0], path)


def forget() -> None:
    """Forget every route worked out: a test that swaps the URL configuration
    asks this whenever a setting changes (hq.platform.core.signals)."""

    _resolved.cache_clear()
    _matched.cache_clear()


@dataclass(frozen=True, slots=True)
class RoutedView:
    """One routed view, as the URL configuration reaches it."""

    pattern: URLPattern
    # The resolvers it is mounted under, outermost first.
    mounts: tuple[URLResolver, ...] = ()

    @property
    def name(self) -> str:
        """``namespace:name`` as ``reverse`` takes it, or "" for an unnamed route."""

        if not self.pattern.name:
            return ""
        return ":".join([*(mount.namespace for mount in self.mounts if mount.namespace), self.pattern.name])

    @property
    def path(self) -> str:
        """The mounts' patterns and its own, joined: ``/control/machines/<str:name>/``."""

        return "/" + "".join(str(mount.pattern) for mount in self.mounts) + str(self.pattern.pattern)

    @property
    def captures(self) -> bool:
        """Whether its address takes a value: a converter in a mount's pattern or its own."""

        parts: tuple[URLResolver | URLPattern, ...] = (*self.mounts, self.pattern)
        return any(part.pattern.regex.groups for part in parts)

    @property
    def view(self) -> Any:
        """Its class, or a function view itself."""

        return getattr(self.pattern.callback, "view_class", self.pattern.callback)


def routed(
    entries: Iterable[URLPattern | URLResolver] | URLResolver | None = None,
    mounts: tuple[URLResolver, ...] = (),
) -> Iterator[RoutedView]:
    """Every routed view in the URL configuration in force, in its order."""

    if entries is None:
        entries = get_resolver()
    for entry in entries.url_patterns if isinstance(entries, URLResolver) else entries:
        if isinstance(entry, URLResolver):
            yield from routed(entry, (*mounts, entry))
        elif isinstance(entry, URLPattern):
            yield RoutedView(entry, mounts)
