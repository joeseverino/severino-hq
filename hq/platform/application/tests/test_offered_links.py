"""HQ offers a link, an action or a change only where what it leads to lets it through.

The nav, a page's head and a remedy each ask ``pages.offered``, which asks the
rule the page gate serves by; a playbook is offered where the runner reaches,
and a connection's changes come from its own reads, never its provider's.
"""

import os
from unittest import mock

from django.test import TestCase, modify_settings, override_settings
from django.urls import include, path, resolve, reverse

from hq.config.urls import urlpatterns as root_urlpatterns
from hq.platform.application import roles
from hq.platform.application.pages import authorizes_itself, offered, page_refusal
from hq.platform.application.role_choices import Role
from hq.platform.application.routes import routed
from hq.platform.core import seeds
from hq.platform.core.example_estate.names import MACHINE, SSH
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.testing import OPERATOR, person

from ..automation_runs import asks_nothing, capability_name, operation_registry
from ..capabilities import run_capability
from ..connections.context import get_connection_standing
from ..playbook_reads import get_playbook
from .addresses import address

EXAMPLE = "tests.fixtures.example_hq_plugin"
# The machine the seed's playbook worker has no login to, and the shell into
# a web host whose sweep reads no Caddy route, as the "unreached" seed names them.
PRINTER = "office-printer"
WEB_HOST = "web-host"

urlpatterns = [*root_urlpatterns, path("examples/notes/", include(f"{EXAMPLE}.urls"))]


def _person(username: str, role: str):
    user = person(username=username)
    if role:
        roles.assign(user, role)
    return user


def _opens(user, view) -> bool:
    """What the page gate answers ``user`` at ``view``: let through, or refused."""

    return authorizes_itself(view) or page_refusal(user, view) is None


@override_settings(ROOT_URLCONF=__name__)
@modify_settings(INSTALLED_APPS={"append": EXAMPLE})
class OfferedAsServedTests(TestCase):
    """Every link HQ offers by route, the host's and an extension's, follows the gate."""

    def setUp(self):
        installed = os.environ.get("SEVERINO_HQ_PLUGINS", "")
        composed = mock.patch.dict(
            os.environ,
            {
                "SEVERINO_HQ_PLUGINS": ",".join(part for part in (installed, f"{EXAMPLE}.plugin:plugin") if part),
                # A fixture has no signed approval to be admitted by.
                "SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION": "0",
            },
        )
        composed.start()
        self.addCleanup(composed.stop)
        self.people = [_person(role or "nobody", role) for role in (*Role.values, "")]

    def test_a_link_to_any_routed_page_is_offered_exactly_when_it_opens(self):
        routes = [route for route in routed() if route.name]
        self.assertIn("example_plugin:index", {route.name for route in routes}, "the example plugin is not routed")
        for route in routes:
            url = address(route.path)
            view = resolve(url).func
            for user in self.people:
                with self.subTest(person=str(user), route=route.name):
                    self.assertEqual(offered(user, url), _opens(user, view))


class OfferedReachTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("unreached") as owner:
            cls.owner = owner

    def setUp(self):
        self.client.force_login(self.owner)

    def test_a_machine_the_runner_has_no_login_to_is_offered_no_playbook_and_named_by_none(self):
        offered = self.client.get(reverse("control_plane:machine", kwargs={"name": PRINTER})).context
        self.assertEqual(tuple(offered["view"].playbooks_here), ())
        self.assertTrue(
            self.client.get(reverse("control_plane:machine", kwargs={"name": MACHINE})).context["view"].playbooks_here
        )

        manifests = [each for each in operation_registry().values() if "machine" in each.target_kinds]
        self.assertTrue(manifests)
        for manifest in manifests:
            read = get_playbook(manifest.id, principal=OPERATOR)
            runs_on = {
                name for fact in read["facts"] if fact["label"] == "Runs on" for name in fact["value"].split(", ")
            }
            self.assertNotIn(PRINTER, read["reachable"], manifest.id)
            self.assertEqual(runs_on, set(read["reachable"]), manifest.id)

        runnable = next(each for each in manifests if asks_nothing(each) and not each.hosts)
        refused = run_capability(
            capability_name(runnable.id),
            {"hosts": [PRINTER], "parameters": {}},
            principal=OPERATOR,
            idempotency_key="example-run-printer",
        ).answer
        self.assertFalse(refused["ok"], refused)

    def test_a_connection_changes_only_what_its_own_sweep_reads_of_its_provider(self):
        def changes(ref: str) -> set[str]:
            return {each["name"] for each in get_connection_standing(ref, principal=OPERATOR)["changes"]}

        edge, web_host = changes(SSH), changes(WEB_HOST)
        self.assertIn("caddy.route", edge)
        self.assertNotIn("caddy.route", web_host)
        self.assertIn("tls.uploaded_certificate", web_host)
