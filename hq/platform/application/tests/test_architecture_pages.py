"""What every page and template says the one shared way: counts and reads."""

from importlib import import_module

from django.test import SimpleTestCase, TestCase

from hq.platform.application.pages import authorizes_itself, page_capabilities
from hq.platform.application.plugins import installed_plugins
from hq.platform.application.routes import routed

from .addresses import address


class CountedTests(SimpleTestCase):
    """One way to say how many, so a noun and its verb agree."""

    def test_a_phrase_without_its_plural_is_refused(self):
        from hq.platform.application.ui import counted

        with self.assertRaises(ValueError):
            counted(2, "needs output")


def _takes_post(view) -> bool:
    """Whether a routed class view takes a POST, as its route builds it. A
    function view's methods are its body's, which no declaration says."""

    owner = vars(view).get("view_class")
    if owner is None:
        return False
    built = owner(**getattr(view, "view_initkwargs", {}))
    return "post" in built.http_method_names and hasattr(built, "post")


def _runs_a_command(view) -> bool:
    """Whether a routed view can run a command: a class view that takes a
    POST, or a function view that declares one, whose methods are its body's."""

    from hq.platform.application.command_routes import _declared

    return _takes_post(view) if "view_class" in vars(view) else bool(_declared(view))


def _on_a_shared_write(view) -> bool:
    """Whether a routed view runs its commands through one of the shared
    command views, the one way a page's post reaches the runner. A function
    view is none of them."""

    from hq.platform.application.asks import AskMixin
    from hq.platform.core.command_views import CommandView
    from hq.platform.core.writes import CapabilityCommandMixin, CapabilityDeleteMixin, CapabilityFormMixin, PressEach

    owner = vars(view).get("view_class")
    shared = (AskMixin, CommandView, CapabilityCommandMixin, CapabilityDeleteMixin, CapabilityFormMixin, PressEach)
    return owner is not None and issubclass(owner, shared)


class PageReadCapabilityTests(TestCase):
    """Every page the URL configuration routes reads under one capability, refused before its view runs.

    Walked from the URL configuration in force, function views and every
    installed extension's included, so a page added anywhere is held.
    A route that answers without a session (``login_not_required``)
    authorizes its own requests and is read as declared.
    """

    def _pages(self):
        pages = [each for each in routed() if getattr(each.pattern.callback, "login_required", True)]
        self.assertTrue(pages, "No routed page was found")
        return pages

    def test_a_page_that_takes_a_post_names_the_commands_it_runs(self):
        """So every write a page takes runs a declared command, authorized in
        the shared layer. The host's routes, each installed extension's and the
        example plugin's; the plugin check runs it over the extension it
        installs. A route that answers without a session
        (``authorizes_itself``: sign-in, sign-out) has nobody to run a command
        as, so it is no page this holds."""

        from hq.platform.application.command_routes import _declared
        from tests.fixtures.example_hq_plugin.plugin import plugin as example

        example_pages = [
            each
            for each in routed(import_module(example.urlconf).urlpatterns)
            if getattr(each.pattern.callback, "login_required", True)
        ]
        silent = [
            f"{each.path} {each.view.__module__}.{each.view.__qualname__}"
            for each in (*self._pages(), *example_pages)
            if _takes_post(each.pattern.callback) and not _declared(each.pattern.callback)
        ]
        self.assertEqual(silent, [], "these take a POST and name no command they run")
        by_hand = [
            f"{each.path} {each.view.__module__}.{each.view.__qualname__}"
            for each in (*self._pages(), *example_pages)
            if _runs_a_command(each.pattern.callback) and not _on_a_shared_write(each.pattern.callback)
        ]
        self.assertEqual(
            by_hand,
            [],
            (
                "these run a command by hand; a view runs one through the shared command views, an extension's"
                " through hq_sdk.writes (CommandPress, CommandFormPage, CapabilityCommandMixin, CapabilityFormMixin)"
            ),
        )

    def test_an_extensions_page_reads_under_a_capability_of_its_own(self):
        """A view that names none reads under the host's READ alone, so it
        would show the extension's records to whoever holds no capability of
        the extension's. One that declares no capability has none to name."""

        for plugin in installed_plugins():
            own = {*plugin.operator_capabilities}
            pages = routed(import_module(plugin.urlconf).urlpatterns) if own and plugin.urlconf else ()
            for each in pages:
                view = each.pattern.callback
                if authorizes_itself(view):
                    continue
                named = each.pattern.pattern.match(address(each.path).removeprefix("/"))[2]
                with self.subTest(page=each.path, plugin=plugin.id):
                    self.assertTrue(own.intersection(page_capabilities(view, named)), "names none of its own")
