"""A playbook is offered where the runner reaches, and a connection's changes
come from its own reads, never its provider's."""

from django.test import TestCase
from django.urls import reverse

from hq.platform.core import seeds
from hq.platform.core.example_estate.names import MACHINE, SSH
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.testing import OPERATOR

from ..automation_adoption import operation_registry
from ..automation_runs import asks_nothing, capability_name
from ..capabilities import enveloped, run_capability
from ..connections.context import get_connection_standing
from ..playbook_reads import get_playbook

# The machine the seed's playbook worker has no login to, and the shell into
# a web host whose sweep reads no Caddy route, as the "unreached" seed names them.
PRINTER = "office-printer"
WEB_HOST = "web-host"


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
        refused = enveloped(
            run_capability(
                capability_name(runnable.id),
                {"hosts": [PRINTER], "parameters": {}},
                principal=OPERATOR,
                idempotency_key="example-run-printer",
            )
        )
        self.assertFalse(refused["ok"], refused)

    def test_a_connection_changes_only_what_its_own_sweep_reads_of_its_provider(self):
        def changes(ref: str) -> set[str]:
            return {each["name"] for each in get_connection_standing(ref, principal=OPERATOR)["changes"]}

        edge, web_host = changes(SSH), changes(WEB_HOST)
        self.assertIn("caddy.route", edge)
        self.assertNotIn("caddy.route", web_host)
        self.assertIn("tls.uploaded_certificate", web_host)
