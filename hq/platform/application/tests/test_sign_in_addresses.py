"""The callback URLs HQ declares for a sign-in proxy's client: each guarded
site's, and the ones declared before while any of what says them is unread."""

from django.db.models import F
from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND, API_RECORD
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core import seeds
from hq.platform.core.bindings import audit_operation
from hq.platform.core.example_estate import loopback
from hq.platform.core.example_estate.names import EDGE, SSH
from hq.platform.core.example_estate.sweep import amend
from hq.platform.core.example_estate.work import APPS
from hq.platform.core.testing import OPERATOR, declare, thrown_away

from .. import agent_access
from ..controller import claim_next_operation, schedule_automatic_operations
from ..report_testing import refused_part
from ..sign_in_addresses import declare_api

CLIENT = "example-sites"
LEFT = "https://left.example.com/oauth2/callback"


def _callback(name):
    return f"https://{name}/oauth2/callback"


@override_settings(OIDC_ISSUER="https://id.example.com", SEVERINO_API_RESOURCE="https://hq.example.com/api/v2")
class SignInAddressTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with seeds.built("host-network"):
            amend("caddy.server", *({"connection_ref": ref, "running": True} for ref in (EDGE, SSH)))

    def declared(self):
        """What HQ declares now, over a declaration that held one address since gone."""

        record = agent_access.declared() or declare(API_RECORD, API_KIND, {})
        record.callbacks = {CLIENT: [LEFT]}
        record.save()
        with audit_operation(operation=agent_access.DECLARE, principal=OPERATOR):
            declare_api((), principal=OPERATOR)
        return agent_access.declared().callbacks

    def test_each_guarded_site_is_declared_and_one_no_longer_served_is_not(self):
        both = {CLIENT: sorted(map(_callback, (loopback.TWIN_NAME, loopback.GATE_NAME)))}
        self.assertEqual(self.declared(), both)
        with self.settings(OIDC_RP_CLIENT_ID=CLIENT):
            self.assertEqual(self.declared(), {}, "HQ's own client holds addresses of its own")
        amend("caddy.route", change=lambda _record: None, domain=loopback.TWIN_NAME)
        self.assertEqual(self.declared(), {CLIENT: [_callback(loopback.GATE_NAME)]})
        # A name that leads to the proxy itself signs in there too.
        amend("caddy.route", change={"upstream": f"127.0.0.1:{loopback.GATE_PORT}"}, domain=loopback.DOWN_NAME)
        self.assertIn(_callback(loopback.DOWN_NAME), self.declared()[CLIENT])

    def test_a_changed_list_is_applied_with_nothing_else_of_the_api_changed(self):
        """The controller is handed it beside the spec, on its next pass and no clock."""

        both = self.declared()
        ManagedResource.objects.filter(kind=API_KIND).update(observed_generation=F("generation"))
        schedule_automatic_operations("example")
        self.assertFalse(OperationRequest.objects.filter(resource__kind=API_KIND).exists())
        amend("caddy.route", change=lambda _record: None, domain=loopback.TWIN_NAME)
        with audit_operation(operation=agent_access.DECLARE, principal=OPERATOR):
            declare_api((), principal=OPERATOR)
        schedule_automatic_operations("example")
        claim = claim_next_operation("example", capabilities=((API_KIND, "reconcile"),))
        self.assertEqual(claim["callbacks"], {CLIENT: [_callback(loopback.GATE_NAME)]})
        self.assertNotEqual(claim["callbacks"], both)

    def test_what_was_declared_stands_while_any_of_it_is_unread(self):
        def refused(kind, ref):
            part = refused_part("", connection_ref=ref, refusal="network", reason="", detail="", read_at="")
            ProviderInventory.objects.filter(kind=kind).update(refused_parts=[part])

        def unread(kind):
            ProviderInventory.objects.filter(kind=kind).update(reachable=False)

        def proxy(**said):
            def change(record):
                images = [
                    {**each, **said} if each["service"] == loopback.GATE else each for each in record["compose_images"]
                ]
                return {**record, "compose_images": images}

            amend("github.repository", change=change, repository=f"example/{APPS}")

        for case, happens in {
            "a server's routes were refused": lambda: refused("caddy.route", SSH),
            "no route was read": lambda: unread("caddy.route"),
            "the containers were not read": lambda: unread("portainer.container"),
            "the repository was not read": lambda: unread("github.repository"),
            "a server's Caddy is stopped": lambda: amend("caddy.server", change={"running": False}),
            "a server's routes are not there": lambda: amend(
                "caddy.route", change=lambda _record: None, connection_ref=SSH
            ),
            "no connection is said to be a server's": lambda: amend("caddy.server", change=lambda _record: None),
            "a site signs in through something HQ does not place": lambda: amend(
                "caddy.route", change={"sign_ins": ["192.0.2.77:9091"]}, domain=loopback.TWIN_NAME
            ),
            "the host fills the client in": lambda: proxy(sign_in_client=""),
        }.items():
            with self.subTest(case), thrown_away():
                happens()
                self.assertEqual(self.declared(), {CLIENT: [LEFT]})
