"""Seeing what the providers hold: what a sweep records, what a reading stands for, and what an observation is."""

import json
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.observations.portainer import ImageRecord
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import validate_spec
from hq.platform.core.testing import declare

from ..derivation_testing import frozen
from ..facts import readings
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

    def test_a_part_of_a_connection_refused_while_another_answers_keeps_its_last_records_alone(self):
        for kind, named in (
            ("portainer.image", lambda name, read: {"environment_id": 1, "host": name, "id": read}),
            ("cloudflare.edge_certificate", lambda name, read: {"zone": name, "id": read}),
            ("cloudflare.worker", lambda name, read: {"name": name, "subdomain": read}),
        ):

            def sweep(*records, kind=kind, **report):
                bridged("inventory", {kind: {"ok": True, "records": list(records), **report}})
                return ProviderInventory.objects.get(kind=kind).records

            with self.subTest(kind=kind):
                one, two, moved, cut_short = (
                    {"connection_ref": "example", **named(name, read)}
                    for name, read in (("one", "a"), ("two", "a"), ("one", "b"), ("two", "b"))
                )
                before = sweep(one, two)
                refused = refused_part("", connection_ref="example", scope="Two", reason="unreachable")
                self.assertEqual(sweep(moved, cut_short, refused_parts=[refused])[1:], before[1:])
                self.assertEqual(len(sweep(moved)), 1)

    def test_a_record_kept_through_refusals_says_when_it_was_read(self):
        kind, now = "portainer.image", timezone.now()
        passes = iter(range(1, 20))

        def sweep(*hosts, refused=(), **report):
            """One pass an hour after the last; how many hours in each record says it was read."""
            records = [
                {"connection_ref": ref, "environment_id": 1, "host": host, "id": host}
                for ref, host in (host.split("/") for host in hosts)
            ]
            parts = [refused_part("", connection_ref=ref, scope=scope) for ref, scope in refused]
            with frozen(now + timedelta(hours=next(passes))):
                bridged("inventory", {kind: {"ok": True, "records": records, "refused_parts": parts, **report}})
                found = readings().of(ImageRecord)
            return {each.record.host: round((each.observed_at - now) / timedelta(hours=1)) for each in found}

        everything = ("a/one", "a/two", "b/three")
        self.assertEqual(sweep(*everything), {"one": 1, "two": 1, "three": 1})
        two = [("a", "Two")]
        self.assertEqual(sweep("a/one", "b/three", refused=two), {"one": 2, "two": 1, "three": 2})
        self.assertEqual(sweep("a/one", "b/three", refused=two), {"one": 3, "two": 1, "three": 3})
        failed = {"ok": False, "error": "unreachable"}
        self.assertEqual(sweep(refused=[("a", ""), ("b", "")], **failed), {"one": 3, "two": 1, "three": 3})
        self.assertEqual(sweep("b/three", refused=[("a", "")]), {"one": 3, "two": 1, "three": 5})
        self.assertEqual(sweep("b/three", refused=[("a", "")]), {"one": 3, "two": 1, "three": 6})
        self.assertEqual(sweep("a/one", "b/three", refused=two), {"one": 7, "two": 1, "three": 7})
        self.assertEqual(sweep(*everything), dict.fromkeys(("one", "two", "three"), 8))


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
