"""When a declaration and what a provider holds differ, and how HQ says so."""

import json

from django.test import TestCase

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import validate_spec
from hq.platform.core.testing import declare

from ..infrastructure import managed
from ..record_errors import RecordNotFound
from ..security import cli_principal


class LineEndingsAreNotDriftTests(TestCase):
    """A document saved through a form is the same document the API returns.

    HTML submits a textarea as CRLF and every provider returns LF, so the two
    differ byte for byte while saying exactly the same thing. Compared raw, a
    policy reads as drifted seconds after a reconcile the provider accepted.
    """

    DOCUMENT = '{\n  "grants": [],\n  "groups": {}\n}'

    def test_a_spec_saved_with_crlf_is_stored_with_one_newline(self):
        """Normalized on the way in as well, so the stored value is comparable
        to anything, not only to what this one comparison normalizes.
        """

        spec = validate_spec(
            "tailscale.policy",
            {"connection_ref": "", "document": self.DOCUMENT.replace("\n", "\r\n")},
        )

        self.assertEqual(spec["document"], self.DOCUMENT)


class ConnectionIsNotDriftTests(TestCase):
    """Which connection HQ reads a record through is HQ's choice, never a change
    made outside HQ."""

    def test_a_record_read_through_another_connection_is_observed_as_declared(self):
        from ..findings.derived import derive_findings
        from ..inventory import confirm_observed
        from ..topology import derive_topology

        resource = declare(
            "a-container", "portainer.container", {"connection_ref": "a-portainer", "host": "a-host", "name": "app"}
        )
        found = {"connection_ref": "another-portainer", "host": "a-host", "name": "app", "stack": "app"}

        confirm_observed({"portainer.container": {"ok": True, "records": [found]}})

        resource.refresh_from_db()
        self.assertEqual([condition["type"] for condition in resource.conditions], ["Ready"])
        principal = cli_principal()
        rules = [
            finding.rule
            for finding in derive_findings(derive_topology(principal=principal), principal=principal)
            if finding.subject == "resource:a-container"
        ]
        self.assertNotIn("reporting-a-fault", rules)


class AcceptObservedTests(TestCase):
    """Keeping a change made at the provider, instead of reconciling it away."""

    def setUp(self):
        from ..inventory_testing import store

        self.resource = declare(
            "a-device", "tailscale.device", {"connection_ref": "", "name": "a-box", "key_expiry_disabled": False}
        )
        # The provider says the key never expires: it was changed there.
        store("tailscale.device", {"name": "a-box", "key_expires": "", "tags": []})

    def accept(self):
        from ..resource_operations import OperationCommand, accept_observed
        from .consent import consented

        return accept_observed(
            OperationCommand(reason="changed on purpose"),
            consented=consented(cli_principal()),
            current=managed().record("a-device"),
        )

    def test_nothing_seen_is_nothing_to_accept(self):
        ProviderInventory.objects.filter(kind="tailscale.device").delete()

        with self.assertRaises(RecordNotFound):
            self.accept()


class DriftPhraseTests(TestCase):
    """A drift is said so a person can see what changed, not pasted whole."""

    POLICY = {
        "groups": {"group:admins": ["a@example.com"]},
        "grants": [{"src": ["group:admins"], "dst": ["tag:server"], "ip": ["443"]}],
        "tests": [{"src": "a@example.com", "accept": ["tag:server:443"]}],
    }

    def said(self, live: str) -> str:
        """What the sweep that finds ``live`` says of the policy HQ holds."""

        from ..inventory import confirm_observed

        resource = declare("a-policy", "tailscale.policy", {"document": json.dumps(self.POLICY)})
        confirm_observed({"tailscale.policy": {"ok": True, "records": [{"document": live}]}})
        resource.refresh_from_db()
        [condition] = resource.conditions
        return condition["message"]

    def test_a_document_is_named_by_each_place_inside_it_that_changed(self):
        grant = {**self.POLICY["grants"][0], "ip": ["443", "22"]}
        said = self.said(json.dumps({**self.POLICY, "grants": [grant], "hosts": {"nas": "192.0.2.4"}}, indent=2))

        self.assertIn("Grants › group:admins › Ip changed", said)
        self.assertIn("Hosts › Nas added", said)
        self.assertNotIn("Tests", said)

    def test_a_document_changed_throughout_stays_short(self):
        said = self.said(json.dumps({**self.POLICY, "hosts": {f"h{n}": f"192.0.2.{n}" for n in range(200)}}))

        self.assertLess(len(said), 400)
        self.assertIn("more", said)

    def test_a_document_that_no_longer_parses_is_neither_pasted_nor_said_to_lose_its_parts(self):
        said = self.said("// a note\n" + json.dumps(self.POLICY, indent=2))

        self.assertNotIn("a note", said)
        self.assertNotIn("removed", said)
