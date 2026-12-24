"""Seeing what the providers hold: what a sweep records, what a reading stands for, and what an observation is."""

import json
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import validate_spec
from hq.platform.core.testing import declare

from ..findings.derived import estate_findings
from ..inventory import confirm_observed
from ..report_testing import bridged, refused_part
from ..security import cli_principal
from .inventory_records import A_REWRITE, ANOTHER
from .test_findings import observed


class RecordingTests(TestCase):
    def test_a_kind_this_hq_does_not_know_is_ignored_not_rejected(self):
        """A controller ahead of this HQ must not take the whole sweep down."""
        result = bridged(
            "inventory",
            {
                "invented.kind": {"ok": True, "records": [{}]},
                "adguard.rewrite": {"ok": True, "records": [A_REWRITE]},
            },
        )

        self.assertEqual(result["recorded"], ["adguard.rewrite"])

    def test_a_connection_refused_keeps_its_last_records_beside_what_the_others_gave(self):
        def sweep(*records, **report):
            bridged("inventory", {"adguard.rewrite": {"ok": True, "records": list(records), **report}})
            return ProviderInventory.objects.get(kind="adguard.rewrite").records

        mine, theirs = A_REWRITE | {"connection_ref": "example-a"}, ANOTHER | {"connection_ref": "example-b"}
        sweep(mine, theirs)
        seen_before = timezone.now() - timedelta(hours=6)
        for name, record in (("mine", mine), ("theirs", theirs)):
            spec = {"domain": record["domain"], "answer": record["answer"]}
            observed(declare(name, "adguard.rewrite", spec), seen_before if name == "theirs" else timezone.now())
        moved = mine | {"answer": "10.0.0.12"}

        partly = sweep(moved, refused_parts=[refused_part("", connection_ref="example-b", reason="Timed out")])
        self.assertEqual([record["answer"] for record in partly], ["10.0.0.12", theirs["answer"]])
        # What it declares is unread there, not missing.
        self.assertEqual(estate_findings(principal=cli_principal(), rule="skipped-by-a-sweep"), ())
        # The same connection answering without it says the record is gone.
        self.assertEqual([record["domain"] for record in sweep(moved)], [mine["domain"]])
        missing = estate_findings(principal=cli_principal(), rule="skipped-by-a-sweep")
        self.assertEqual([finding.claim for finding in missing], ["Missing from HQ's last read"])

    def test_a_machine_refused_while_another_answers_keeps_its_records(self):
        def sweep(*hosts, **report):
            records = [
                {"connection_ref": "example", "environment_id": 1, "host": host, "id": f"sha256:{host}"}
                for host in hosts
            ]
            bridged("inventory", {"portainer.image": {"ok": True, "records": records, **report}})
            return [each["host"] for each in ProviderInventory.objects.get(kind="portainer.image").records]

        sweep("Example-a", "Example-b")
        refused = refused_part("", connection_ref="example", scope="Example-b", reason="unreachable")
        self.assertEqual(sweep("Example-a", refused_parts=[refused]), ["Example-a", "Example-b"])
        self.assertEqual(sweep("Example-a"), ["Example-a"])


class DriftTests(TestCase):
    """What a declaration and its provider's record differ in, as HQ says it."""

    POLICY = {
        "groups": {"group:admins": ["a@example.com"]},
        "grants": [{"src": ["group:admins"], "dst": ["tag:server"], "ip": ["443"]}],
        "tests": [{"src": "a@example.com", "accept": ["tag:server:443"]}],
    }

    def test_a_document_saved_with_a_form_s_line_endings_is_stored_with_the_provider_s(self):
        document = '{\n  "grants": [],\n  "groups": {}\n}'
        spec = validate_spec("tailscale.policy", {"connection_ref": "", "document": document.replace("\n", "\r\n")})
        self.assertEqual(spec["document"], document)

    def test_a_record_read_through_another_connection_is_observed_as_declared(self):
        spec = {"connection_ref": "a-portainer", "host": "a-host", "name": "app"}
        resource = declare("a-container", "portainer.container", spec)
        found = {**spec, "connection_ref": "another-portainer", "stack": "app"}

        confirm_observed({"portainer.container": {"ok": True, "records": [found]}})

        resource.refresh_from_db()
        self.assertEqual([condition["type"] for condition in resource.conditions], ["Ready"])

    def test_a_changed_document_is_said_by_each_place_inside_it_that_changed_and_never_pasted(self):
        policy = self.POLICY
        grant = {**policy["grants"][0], "ip": ["443", "22"]}
        many = {f"h{n}": f"192.0.2.{n}" for n in range(200)}
        cases = (
            (
                json.dumps({**policy, "grants": [grant], "hosts": {"nas": "192.0.2.4"}}, indent=2),
                ("Grants › group:admins › Ip changed", "Hosts › Nas added"),
                "Tests",
            ),
            (json.dumps({**policy, "hosts": many}), ("more",), "192.0.2.199"),
            # One that no longer parses says nothing of its parts.
            ("// a note\n" + json.dumps(policy, indent=2), (), "a note"),
        )
        resource = declare("a-policy", "tailscale.policy", {"document": json.dumps(policy)})
        for live, said, unsaid in cases:
            with self.subTest(unsaid=unsaid):
                confirm_observed({"tailscale.policy": {"ok": True, "records": [{"document": live}]}})
                resource.refresh_from_db()
                (condition,) = resource.conditions
                for part in said:
                    self.assertIn(part, condition["message"])
                self.assertNotIn(unsaid, condition["message"])
                self.assertNotIn("removed", condition["message"])
                self.assertLess(len(condition["message"]), 400)
