"""The plugin check's share of ``test_rendered``: each host page that takes no
argument (where an extension's navigation, cards, search and registry entries
show), the extension's pages and what they link to, and its routes. The suites
discover none of it: the host's installs no extension, and the composed suite
crawls every page."""

from functools import cache

from django.urls import Resolver404, resolve

from ..pages import listed_routes
from ..plugins import installed_plugins
from ..routes import routed
from . import test_rendered


@cache
def _namespaces() -> frozenset[str]:
    urlconfs = {plugin.urlconf for plugin in installed_plugins()}
    return frozenset(
        route.mounts[0].namespace
        for route in routed()
        if route.mounts and getattr(route.mounts[0].urlconf_name, "__name__", None) in urlconfs
    )


def _mounted(route) -> bool:
    """Whether an installed extension routes it."""

    return bool(route.mounts) and route.mounts[0].namespace in _namespaces()


def _extensions(path: str) -> bool:
    try:
        namespaces = resolve(path).namespaces
    except Resolver404:
        return False
    return bool(namespaces) and namespaces[0] in _namespaces()


class InstalledPageTests(test_rendered.RenderedPageTests):
    def follows(self, at, to):
        return _extensions(at) or _extensions(to)

    def expects(self, route):
        return _mounted(route) and super().expects(route)

    def derived(self):
        """The host's own crawl runs the host's."""

        return set()

    def crawl(self, refused, asked=None):
        """Each page of the extension's that no menu lists also names the page it opens from."""

        for path, page in super().crawl(refused, asked):
            if _extensions(path) and not page.trail and resolve(path).view_name not in listed_routes():
                refused.append(f"{path}: no menu lists it, and it has no page_trail naming the page it opens from")
            yield path, page


class EmptyInstalledPageTests(test_rendered.EmptyPageTests, InstalledPageTests):
    """The extension's own pages before it holds anything, as a host that has just installed it shows them."""

    def starts(self):
        return set(filter(_extensions, super().starts()))

    def follows(self, at, to):
        return _extensions(to)


class InstalledRouteTests(test_rendered.GetHasNoEffectTests):
    def walked(self):
        walked = [(route, path) for route, path in super().walked() if _mounted(route)]
        self.assertTrue(walked, "The walk found no route of the installed extension.")
        return walked

    def assert_walked(self, actions):
        """An extension may route no action."""
