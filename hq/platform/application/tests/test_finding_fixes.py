"""Every finding carries its fix: an operation through the gated queue, or the
exact thing a person does."""

import inspect
import json
import typing

from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.platform.application.markup_testing import elements, links, with_class
from hq.platform.application.tests.consent import consented
from hq.platform.core.testing import READER, SignedInTestCase, connection, declare, operator
from hq_sdk.testing import plain

from ..absence import NotRead
from ..capabilities import execute_capability
from ..findings import derived
from ..findings.model import Finding, FindingEstate
from ..findings.rules import RULES, finding_rules
from ..findings.steps import Do, Runs, Yours
from ..infrastructure import managed
from ..inventory_testing import store
from ..policy_fixes import amend, empty_groups, policy_without_empty_groups
from ..record_errors import PolicyError, RecordNotFound
from ..report_testing import certificate_served
from ..security import cli_principal, mcp_principal
from ..tone import Tone
from .finding_examples.connections.findings import TAILNET
from .test_approvals import POLICY_KEY, an_operator, declare_policy
from .test_tailnet_posture import policy, raised


def steps_text(finding) -> str:
    """Every word of a serialized finding's operator steps."""

    return " ".join(
        " ".join(
            (
                step.get("label", ""),
                step.get("text", ""),
                step.get("command", ""),
                step.get("value", ""),
                *step.get("notes", ()),
            )
        )
        for step in finding["steps"]
    )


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


class EveryRuleSaysHowTests(TestCase):
    def test_every_rule_detects_through_a_function_that_builds_findings(self):
        """One way to build a finding: a detector declared to take the estate and
        return ``Finding``s, never a lambda turning a dict of its fields into one."""

        for rule in RULES:
            with self.subTest(rule=rule.name):
                self.assertTrue(
                    _detects_findings(rule.detect),
                    f"{rule.name}'s detect is a function annotated (estate: FindingEstate) -> tuple[Finding, ...]",
                )

    def test_a_reader_who_may_not_press_is_told_what_to_do_once(self):
        """The finding's own step for a person stands in for its rule's."""

        mine, rules = (Do(f"Turn it off {where}.", label="Turn off") for where in ("in the file", "there"))
        remedy = Runs("infrastructure.worker.workers_dev.close", otherwise=Yours(rules, "It is yours."))
        for fixes, told in (((mine,), (mine,)), ((), (rules,))):
            finding = Finding(rule="example", subject="", claim="On", severity=Tone.ATTENTION, fixes=fixes)
            with self.subTest(fixes=fixes):
                self.assertEqual(derived._steps(finding, (), remedy, READER, None, None), told)

    def test_a_finding_without_its_own_action_carries_the_rules(self):
        connection("tailscale", "example-tailnet")
        policy(settings={"devicesApprovalOn": False})

        (finding,) = raised("devices-join-without-approval")

        self.assertIn("Device approval", steps_text(finding))
        self.assertEqual([step["link"] for step in finding["steps"] if step["kind"] == "press"], [])


def _detects_findings(detect) -> bool:
    """Whether a detector, a function or a callable declaration, is annotated to
    take the estate and return findings. A lambda carries no annotations."""

    called = detect if inspect.isfunction(detect) else type(detect).__call__
    hints = typing.get_type_hints(called)
    (estate, *rest) = inspect.signature(detect).parameters
    return not rest and hints.get(estate) is FindingEstate and hints.get("return") == tuple[Finding, ...]


class PolicyAmendmentTests(TestCase):
    def test_empty_groups_leave_the_policy_and_rules_left_admitting_nobody_go(self):
        amended, summary = policy_without_empty_groups(document())

        parsed = json.loads(amended)
        self.assertEqual(parsed["groups"], {"group:admins": ["someone@example.com"]})
        self.assertEqual(
            parsed["grants"],
            [{"src": ["group:admins"], "dst": ["tag:server"], "ip": ["tcp:22"]}],
        )
        self.assertEqual(parsed["ssh"], [])
        self.assertIn("group:empty", summary)
        self.assertIn("2 rules", summary)

    def test_a_group_named_elsewhere_is_refused(self):
        with self.assertRaisesRegex(PolicyError, "also named outside the rules"):
            policy_without_empty_groups(document(tagOwners={"tag:server": ["group:empty"]}))

    def test_a_prefix_of_another_name_is_not_a_reference(self):
        amended, _ = policy_without_empty_groups(document(tagOwners={"tag:server": ["group:empty-but-other"]}))

        self.assertTrue(amended)


class PolicyAmendmentCapabilityTests(TestCase):
    """Every policy amendment's handler, through the empty groups'."""

    def setUp(self):
        from hq.platform.core.testing import managing_everything

        managing_everything()
        declare_policy(document())

    def test_a_token_proposes_and_a_person_must_agree(self):
        result = execute_capability(
            "tailnet.policy.remove_empty_groups",
            {"idempotency_key": "once", "reason": "Empty group."},
            principal=mcp_principal(),
            target=POLICY_KEY,
        )

        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "awaiting_approval")
        stored = json.loads(ManagedResource.objects.get(key=POLICY_KEY).spec["document"])
        self.assertIn("group:empty", stored["groups"])
        # The approval shows what approving it writes: the group leaving the policy.
        from hq.domains.control_plane.models import ApprovalRequest
        from hq.platform.application.approval_review import preview

        shown = preview(ApprovalRequest.objects.get())
        self.assertIn("removed", {row.change for row in shown.rows if "group:empty" in row.label}, shown)

    def test_a_path_opened_for_a_certificate_waits_for_a_person(self):
        """It acts on a certificate, which nothing gates, and writes the policy, which is."""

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

    def test_a_signed_in_operator_amends_the_declaration_once(self):
        operator = an_operator()
        result = amend(None, consented=consented(operator), current=managed().record(POLICY_KEY), reads=empty_groups)

        stored = json.loads(ManagedResource.objects.get(key=POLICY_KEY).spec["document"])
        self.assertNotIn("group:empty", stored["groups"])
        self.assertIn("group:empty", result["change"])
        with self.assertRaisesRegex(PolicyError, "no empty group"):
            amend(None, consented=consented(operator), current=managed().record(POLICY_KEY), reads=empty_groups)

    def test_a_drifted_policy_is_refused_so_a_live_change_is_not_overwritten(self):
        """The live policy gained something (a connector's grant); editing HQ's
        stale copy and applying it would take that away with the fix."""

        policy = ManagedResource.objects.get(key=POLICY_KEY)
        policy.conditions = [{"type": "Drifted", "status": True, "reason": "Drifted", "message": "differs"}]
        policy.save(update_fields=["conditions"])
        before = policy.spec["document"]

        with self.assertRaisesRegex(PolicyError, "Keep the live version"):
            amend(None, consented=consented(an_operator()), current=managed().record(POLICY_KEY), reads=empty_groups)
        self.assertEqual(ManagedResource.objects.get(key=POLICY_KEY).spec["document"], before)

    def test_an_unknown_or_other_kind_of_key_is_not_found(self):
        declare("example-rewrite", "adguard.rewrite", {"domain": "a.example.com", "answer": "192.0.2.1"})
        for key in ("missing", "example-rewrite"):
            with self.subTest(key=key), self.assertRaises(RecordNotFound):
                managed("tailscale.policy").record(key)


class ProductionFindingsTests(TestCase):
    @override_settings(SEVERINO_TRUSTED_NETWORKS=["100.64.0.0/10", "fd7a:115c:a1e0::/48"])
    def test_trusted_wider_says_the_exact_value_to_set(self):
        connection("tailscale", "example-tailnet")
        store(
            "tailscale.device",
            {"name": "example-host", "addresses": ["100.64.0.9"], "enabled_routes": ["192.0.2.0/24"]},
        )

        (finding,) = raised("trusted-wider-than-tailnet")

        self.assertIn(
            "fd7a:115c:a1e0::/48,100.64.0.9/32,192.0.2.0/24",
            steps_text(finding),
        )

    def test_a_stray_container_says_how_to_remove_it(self):
        connection("portainer", "example-portainer")
        store(
            CONTAINER_KIND,
            {
                "name": "example-leftover",
                "host": "example-host",
                "stack": "",
                "state": "running",
                "connection_ref": "example-portainer",
            },
        )

        (finding,) = raised("unrecognized-container")

        self.assertIn("docker rm -f example-leftover", steps_text(finding))
        self.assertTrue(
            any(
                remedy["label"] == "Adopt container"
                for remedy in [step["link"] for step in finding["steps"] if step["kind"] == "press"]
            )
        )


class FindingsPageTests(TestCase):
    def test_the_page_says_what_to_do_by_hand(self):
        from django.urls import reverse

        operator(self.client)
        connection("tailscale", "example-tailnet")
        policy(settings={"devicesApprovalOn": False})

        response = self.client.get(reverse("control_plane:findings"))

        (steps,) = with_class(response, "step-list")
        self.assertIn("turn on Device approval", steps.words)


class DriftOffersBothWaysTests(TestCase):
    """Drift means something changed the live record outside HQ. Reconciling
    alone would undo that change, so it is never the only way out."""

    def node(self, status_label: str):
        from ..topology_model import TopologyNode

        return TopologyNode(
            id=f"resource:{POLICY_KEY}",
            kind="resource",
            label=POLICY_KEY,
            subtitle="",
            status="serious",
            status_label=status_label,
            kind_key="tailscale.policy",
        )

    def test_drift_leads_with_keeping_the_live_version(self):
        from ..findings.controller import _fault_remedies
        from ..infrastructure import DRIFT_LABEL

        remedies = _fault_remedies(self.node(DRIFT_LABEL))

        self.assertEqual(remedies[0].capability, "infrastructure.resource.accept_observed")
        self.assertEqual(remedies[0].label, "Keep the live version")
        self.assertEqual(
            [(r.capability, r.label) for r in remedies[1:]],
            [("infrastructure.resource.reconcile", "Apply HQ's config")],
        )

    def test_another_fault_keeps_reconcile_alone(self):
        from ..findings.controller import _fault_remedies

        remedies = _fault_remedies(self.node("Needs attention"))

        self.assertNotIn("infrastructure.resource.accept_observed", [r.capability for r in remedies])


class KeepTheLiveVersionPageTests(TestCase):
    """The way to keep a live change is reachable, preselected and plainly worded."""

    def setUp(self):

        from hq.platform.core.testing import managing_everything

        managing_everything()
        declare_policy(document())
        operator(self.client)

    def drift(self):
        policy = ManagedResource.objects.get(key=POLICY_KEY)
        policy.conditions = [{"type": "Drifted", "status": True, "reason": "Drifted", "message": "differs"}]
        policy.save(update_fields=["conditions"])

    def test_a_target_past_the_first_page_is_listed_and_preselected(self):
        from django.urls import reverse

        # Keys that sort before the policy's, more than one default page of them.
        ManagedResource.objects.bulk_create(
            ManagedResource(
                key=f"a-{index:03}",
                kind="adguard.rewrite",
                spec={"domain": f"h{index}.example.com", "answer": "192.0.2.1"},
            )
            for index in range(60)
        )

        response = self.client.get(
            reverse("command", kwargs={"name": "infrastructure.resource.accept_observed"}),
            {"target": POLICY_KEY},
        )

        self.assertIn(
            POLICY_KEY, [option.attrs["value"] for option in elements(response, "option") if "selected" in option.attrs]
        )
        self.assertContains(response, "Keep the live version")
        # It takes a key and a reason, no record: nothing it could blank.
        self.assertNotContains(response, "data-command-blanks")

    def test_a_drifted_resource_page_offers_both_ways(self):
        from django.urls import reverse

        self.drift()

        response = self.client.get(reverse("control_plane:detail", args=[POLICY_KEY]))

        content = response.content.decode()
        self.assertIn("Keep the live version", content)
        self.assertIn("Apply HQ&#x27;s config", content)
        self.assertLess(content.index("Keep the live version"), content.index("Apply HQ&#x27;s config"))

    def test_a_resource_in_step_offers_neither(self):
        from django.urls import reverse

        response = self.client.get(reverse("control_plane:detail", args=[POLICY_KEY]))

        self.assertNotContains(response, "Keep the live version")


class CleanPageTests(SignedInTestCase):
    """A findings page with none says how far that goes."""

    def page(self, seen_at):
        from unittest import mock

        from django.urls import reverse

        from ..cadence import WorkerStanding

        with mock.patch(
            "hq.platform.application.cadence.controller_standing",
            return_value=WorkerStanding(seen_at=seen_at, silent=False),
        ):
            return self.client.get(reverse("control_plane:findings"))

    def test_nothing_read_is_not_no_problems(self):
        response = self.page(None)

        self.assertContains(response, NotRead.HEAD)
        self.assertNotContains(response, "found no problems")

    def test_no_problems_says_what_was_checked_and_when(self):
        from django.utils import timezone

        declare("example-box", "machine", {"name": "example-box"})

        response = self.page(timezone.now())

        self.assertContains(response, "The checks found no problems.")
        self.assertIn(
            f"{len(finding_rules())} checks over 1 machine and 0 services, from readings", plain(response.content)
        )

    def test_a_clean_page_names_what_else_waits_on_the_reader(self):
        from unittest import mock

        from django.urls import reverse
        from django.utils import timezone

        with mock.patch("hq.domains.control_plane.finding_views.waiting", return_value=3):
            response = self.page(timezone.now())

        self.assertIn(("3 other things need you", reverse("action_items")), links(response))
