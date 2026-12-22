"""Which route runs which command: the one whose view declares it ``runs``
the command, where every control for that command is addressed."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit
from weakref import WeakKeyDictionary

from django.core.exceptions import ImproperlyConfigured
from django.urls import NoReverseMatch, Resolver404, get_resolver, resolve
from django.utils.functional import Promise

from .url_query import with_query
lazy from .routes import reverse, routed

# The route of every command's own page, by its name.
COMMAND_ROUTE = "command"


def command_url(name: str, target: str = "", *, kinds: Iterable[str] = (), **query: str | tuple[str, ...]) -> str:
    """The one way to link to a command's form: its page, its target, encoded.

    So a target is encoded as the form reads it back, and an unmounted command
    yields "" rather than a dead link.
    """

    try:
        url = reverse(COMMAND_ROUTE, kwargs={"name": name})
    except NoReverseMatch:
        return ""
    params = [("target", target)] if target else []
    params += [("kind", kind) for kind in kinds]
    params += [
        (key, each)
        for key, value in query.items()
        for each in (value if isinstance(value, tuple) else (value,))
        if each
    ]
    return with_query(url, params)


@dataclass(frozen=True, slots=True)
class CommandRoute:
    """The route a command's control reaches: the one whose view declares it ``runs`` the command."""

    name: str
    # Whether its view draws a page (a form, a confirmation) or only takes a post.
    answers_get: bool

    def address(self, target: str | int | Mapping[str, str]) -> str:
        """Its address for ``target``: the route's one argument, or its
        arguments by name; a route that takes none leaves the target to what
        the control sends."""

        if isinstance(target, Mapping):
            return str(reverse(self.name, kwargs=dict(target)))
        if target == "":
            return str(reverse(self.name))
        try:
            return str(reverse(self.name, args=[target]))
        except NoReverseMatch:
            return str(reverse(self.name))


@dataclass(frozen=True, slots=True)
class RouteNamed:
    """What a view ``runs`` when its route names the command: the one its URL
    argument ``argument`` names (the command's own page, an ask for declared
    work). No control is addressed to it by command, since it holds none."""

    argument: str = "name"


# What a view ``runs``: a command's name, or the name and one mode of it where
# a route of its own runs only that mode (linking a receipt to an expense
# beside editing it, one of its declared variants, ``capability_words``;
# pinning a service beside a domain); or the command its route names.
type Runs = tuple[str | tuple[str, str], ...] | RouteNamed


def declared_runs(view: Callable[..., Any]) -> tuple[tuple[str, str], ...]:
    """The commands the routed ``view`` declares it ``runs``, the one way a view
    says it, each as its name and variant ("" for the command as a whole).
    One whose route names the command (``RouteNamed``) holds none of its own.
    """

    declared = _declared(view)
    if isinstance(declared, RouteNamed):
        return ()
    return tuple((each, "") if isinstance(each, str) else each for each in declared)


def _declared(view: Callable[..., Any]) -> Runs:
    """``runs`` as the routed ``view`` declares it. A class view's is read from
    it as its route builds it (``as_view``'s arguments), so one class can run a
    command per route; a function view's is its own attribute."""

    built = _built_view(view)
    return getattr(view if built is None else built, "runs", ())


def _built_view(view: Callable[..., Any]) -> Any:
    """A class view as its route builds it, or None for a function view, or
    for one that runs no command."""

    owner = vars(view).get("view_class")
    if owner is None or not hasattr(owner, "runs"):
        return None
    return owner(**getattr(view, "view_initkwargs", {}))


def _answers_get(view: Callable[..., Any]) -> bool:
    """Whether ``view`` draws a page by GET, by the methods it declares. A
    function view answers every method."""

    built = _built_view(view)
    return built is None or ("get" in built.http_method_names and hasattr(built, "get"))


# The route each command's control reaches, by the resolver that holds them:
# Django makes a new resolver whenever its URL caches are cleared.
_COMMAND_ROUTES: WeakKeyDictionary[Any, dict[tuple[str, str], CommandRoute]] = WeakKeyDictionary()


def command_route(name: str, variant: str = "") -> CommandRoute | None:
    """The route whose view runs the command ``name`` (in its mode
    ``variant``, else as a whole), or None where none does, which leaves it to
    the command's own page."""

    resolver = get_resolver()
    found = _COMMAND_ROUTES.get(resolver)
    if found is None:
        found = _COMMAND_ROUTES[resolver] = _commands_routed()
    return found.get((name, variant)) or found.get((name, ""))


def command_reach(name: str, target: str | int | Mapping[str, str] = "", variant: str = "") -> tuple[str, bool]:
    """Where a control for the command ``name`` on ``target`` goes, and
    whether it opens a page there by GET: the route whose view declares it
    ``runs`` the command (``command_route``), else the command's own page, ""
    where that is not mounted. Every control for a command, a page's and a
    projection's, is addressed here."""

    found = command_route(name, variant)
    if found is not None and (address := _reached(found, target)):
        return address, found.answers_get
    return command_url(name, "" if isinstance(target, Mapping) else str(target)), True


def _reached(route: CommandRoute, target: str | int | Mapping[str, str]) -> str:
    """``route``'s address for ``target``, or "" where its route names the
    record it runs on and none is given, which the command's own page asks for."""

    try:
        return route.address(target)
    except NoReverseMatch:
        return ""


def _commands_routed() -> dict[tuple[str, str], CommandRoute]:
    found: dict[tuple[str, str], CommandRoute] = {}
    for each in routed():
        if not each.name:
            continue
        route = CommandRoute(each.name, _answers_get(each.pattern.callback))
        for command in declared_runs(each.pattern.callback):
            kept = found.setdefault(command, route)
            if kept.name != route.name:
                raise ImproperlyConfigured(
                    f"{command!r} is run at {kept.name!r} and at {route.name!r}; a command's control reaches one route."
                )
    return found


def named_at(url: str) -> dict[str, Any]:
    """What the address ``url`` names of the command its route runs: its
    query, each name's values as a tuple, under the route's own arguments and
    what its view fixes; the query's alone for an address no route answers."""

    parts = urlsplit(url)
    query = {name: tuple(values) for name, values in parse_qs(parts.query).items()}
    try:
        match = resolve(parts.path)
    except Resolver404:
        return query
    return {**query, **match.kwargs, **getattr(_built_view(match.func), "fixed", {})}


def runs_at(url: str | Promise) -> str | None:
    """The command the page at ``url`` runs, or None for a page that runs
    none: the command's own page, or a route whose view declares it."""

    parts = urlsplit(str(url))
    if parts.scheme or parts.netloc:
        return None
    try:
        match = resolve(parts.path)
    except Resolver404:
        return None
    declared = _declared(match.func)
    if isinstance(declared, RouteNamed):
        return str(match.kwargs[declared.argument])
    runs = declared_runs(match.func)
    return runs[0][0] if runs else None
