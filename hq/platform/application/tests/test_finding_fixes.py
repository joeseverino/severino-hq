"""What each press that amends the tailnet policy writes, and what a findings page with none says."""

import json
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource
from hq.platform.application.markup_testing import links
from hq.platform.core.testing import SignedInTestCase, connection, declare, managing_everything
from hq_sdk.testing import plain

from .. import hq_self
from ..absence import NotRead
from ..cadence import WorkerStanding
from ..capabilities import execute_capability
from ..findings.rules import finding_rules
from ..inventory_testing import store
from ..policy_fixes import without_empty_groups
from ..record_errors import PolicyError
from ..report_testing import certificate_served
from ..security import cli_principal, mcp_principal
from ..tailnet import POLICY_KIND
from .consent import pressed
from .finding_examples.connections.findings import TAILNET
from .finding_examples.tailnet_findings import GRANT, PROXY, TEST, loopback
from .test_approvals import POLICY_KEY, declare_policy


def document(**parts) -> str:
    return json.dumps(
        {
            "groups": {"group:empty": [], "group:admins": ["someone@example.com"]},
            "grants": [
                {"src": ["group:empty", "group:admins"], "dst": ["tag:server"], "ip": ["tcp:22"]},
                {"src": ["group:empty"], "dst": ["tag:server"], "ip": ["tcp:443"]},
            ],
            "ssh": [
                {"action": "check", "src": ["group:empty"], "dst": ["tag:server"], "users": ["root"]},
            ],
            **parts,
        }
    )


class PolicyAmendmentTests(TestCase):
    def amended(self, command: str, document: str, *read: tuple[str, dict]) -> dict:
        """The policy HQ declares once ``command`` is pressed on one that reads
        ``document``, beside each kind and record HQ ``read``."""

        managing_everything()
        declare_policy(document)
        for kind, record in read:
            store(kind, record)
        answer = pressed(command, POLICY_KEY)
        self.assertTrue(answer["ok"], answer)
        return json.loads(ManagedResource.objects.get(key=POLICY_KEY).spec["document"])

    def test_empty_groups_leave_the_policy_and_rules_left_admitting_nobody_go(self):
        # A name that only starts with the group's is another's.
        owners = {"tag:server": ["group:empty-but-other"]}

        self.assertEqual(
            self.amended("tailnet.policy.remove_empty_groups", document(tagOwners=owners)),
            {
                "groups": {"group:admins": ["someone@example.com"]},
                "grants": [{"src": ["group:admins"], "dst": ["tag:server"], "ip": ["tcp:22"]}],
                "ssh": [],
                "tagOwners": owners,
            },
        )

    def test_a_group_named_outside_the_rules_is_refused(self):
        with self.assertRaisesRegex(PolicyError, "also named outside the rules"):
            without_empty_groups(document(tagOwners={"tag:server": ["group:empty"]}), ManagedResource())

    def test_loopback_ports_are_struck_from_each_grant_and_denied_once_in_each_test(self):
        """Two grants open HQ's loopback port across one test: one keeps its
        other port and every key as written, the other is left with none and goes."""

        phone = {"src": ["example-phone"], "dst": ["example-host"], "ip": ["tcp:8000"]}
        written = {**GRANT, "srcPosture": ["posture:latest"]}
        connection("tailscale", "example-tailnet")
        read = loopback(PROXY, grants=(GRANT, phone))
        read.given()
        records = [(kind, record) for kind, (record,) in read.readings.items()]
        document = dict(records)[POLICY_KIND]["document"]

        with mock.patch.object(hq_self, "host_addresses", return_value=frozenset({"127.0.0.1", "100.64.0.5"})):
            amended = self.amended("tailnet.policy.loopback_ports.remove", document, *records)

        self.assertEqual(
            amended,
            {
                "grants": [{**written, "ip": ["tcp:443"]}],
                "tests": [{**TEST, "accept": ["example-host:443"], "deny": ["example-host:8000"]}],
            },
        )

    def test_a_path_opened_for_a_certificate_waits_for_a_person(self):
        """It acts on a certificate, which nothing gates, and writes the policy, which is."""

        managing_everything()
        declare_policy(document())
        connection("tailscale", "example-tailnet")
        for kind, devices in TAILNET.items():
            store(kind, *devices)
        consumer = {"domain": "app.example.com", "endpoint": "100.64.0.2", "port": "443"}
        declare("a-certificate", "tls.certificate", status=certificate_served(unreachable=[consumer]))

        for asker in (mcp_principal(), cli_principal()):
            with self.subTest(asker=asker.interface):
                result = execute_capability(
                    "tailnet.reach.allow", {"idempotency_key": "once"}, principal=asker, target="a-certificate"
                )
                self.assertEqual(result.get("status"), "awaiting_approval", result)


class CleanPageTests(SignedInTestCase):
    def page(self, seen_at):
        standing = WorkerStanding(seen_at=seen_at, silent=False)
        with mock.patch("hq.platform.application.cadence.controller_standing", return_value=standing):
            return self.client.get(reverse("control_plane:findings"))

    def test_no_problems_is_said_only_of_what_was_read_with_what_else_waits(self):
        unread = self.page(None)
        self.assertContains(unread, NotRead.HEAD)
        self.assertNotContains(unread, "found no problems")

        declare("example-box", "machine", {"name": "example-box"})
        with mock.patch("hq.domains.control_plane.finding_views.waiting", return_value=3):
            clean = self.page(timezone.now())
        self.assertContains(clean, "The checks found no problems.")
        self.assertIn(
            f"{len(finding_rules())} checks over 1 machine and 0 services, from readings", plain(clean.content)
        )
        self.assertIn(("3 other things need you", reverse("action_items")), links(clean))
