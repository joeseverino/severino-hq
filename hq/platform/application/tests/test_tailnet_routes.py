"""Approving a device's routes approves the set shown, whatever the device advertises by then."""

from django.test import TestCase

from hq.domains.control_plane.models import ApprovalRequest, CapabilityRule, OperationRequest
from hq.domains.control_plane.provider_adapters.tailscale import TAILNET_KIND
from hq.platform.core.testing import declare, managing_everything, operator

from ..approval_review import preview
from ..controller import ControllerReport, claim_next_operation, report_operation
from ..inventory_testing import store
from ..plugin_testing import form_keyed
from ..security import agent_subject, mcp_principal
from ..tailnet_device_findings import approval_of
from ..tailnet_routes import APPROVE_ROUTES
from .consent import decided, pressed

DEVICE = "example-router-tailnet"
SHOWN, SINCE, EXIT = "192.0.2.0/24", "198.51.100.0/24", ["0.0.0.0/0", "::/0"]


class RouteApprovalTests(TestCase):
    def setUp(self):
        managing_everything()
        declare(DEVICE, TAILNET_KIND, {"node_id": "nROUTER", "name": "example-router"})
        CapabilityRule.objects.create(
            subject=agent_subject(mcp_principal()), capability=APPROVE_ROUTES, rule=CapabilityRule.Rule.APPROVE
        )

    def offers(self, *routes: str) -> None:
        store(
            TAILNET_KIND,
            {"node_id": "nROUTER", "name": "example-router", "advertised_routes": list(routes), "enabled_routes": []},
        )

    def queued(self) -> list[list[str]]:
        return [each.input["routes"] for each in OperationRequest.objects.order_by("created_at")]

    def asked(self, **payload) -> ApprovalRequest:
        answer = pressed(APPROVE_ROUTES, DEVICE, principal=mcp_principal(), **payload)
        self.assertEqual(answer.get("status"), "awaiting_approval", answer)
        return ApprovalRequest.objects.get(pk=answer["approval"]["id"])

    def test_a_page_s_press_approves_what_it_showed_and_a_route_since_waits_for_its_own(self):
        self.offers(SHOWN)
        operator(self.client)
        page = approval_of(DEVICE, [SHOWN]).reach[0]
        self.offers(SHOWN, SINCE)
        self.client.post(page, form_keyed())
        self.client.post(page, form_keyed())
        self.assertEqual(self.queued(), [[SHOWN]])

        claimed = claim_next_operation("controller-example", capabilities=((TAILNET_KIND, "approve-routes"),))
        self.assertEqual(claimed["input"], {"routes": [SHOWN]})
        # The approval under way is of other routes, so it never answers for this one.
        self.assertIn("other routes", pressed(APPROVE_ROUTES, DEVICE, routes=[SINCE])["error"]["message"])
        ended = ControllerReport(success=True, observed_generation=claimed["resource"]["generation"])
        report_operation(claimed["operation"]["id"], ended, controller_id="controller-example")
        self.assertTrue(pressed(APPROVE_ROUTES, DEVICE, routes=[SINCE])["ok"])
        self.assertEqual(self.queued(), [[SHOWN], [SINCE]])

    def test_a_request_that_names_none_is_for_those_its_card_lists(self):
        self.offers(SHOWN, *EXIT)
        held = self.asked()
        (listed,) = preview(held).rows
        for said in (SHOWN, "0.0.0.0/0 (exit node, all IPv4)", "::/0 (exit node, all IPv6)"):
            self.assertIn(said, listed.after)
        self.assertEqual(decided(held), ApprovalRequest.State.APPROVED)
        self.assertEqual(self.queued(), [sorted([SHOWN, *EXIT])])

    def test_a_request_whose_routes_moved_is_stale_and_one_that_named_its_own_is_not(self):
        self.offers(SHOWN)
        unnamed, named = self.asked(), self.asked(routes=[SHOWN])
        self.offers(SHOWN, SINCE)
        self.assertEqual(decided(unnamed), ApprovalRequest.State.STALE)
        self.assertEqual(decided(named), ApprovalRequest.State.APPROVED)
        self.assertEqual(self.queued(), [[SHOWN]])

    def test_a_route_no_longer_offered_is_refused_by_name_and_its_request_stale(self):
        self.offers(SHOWN, SINCE)
        held = self.asked(routes=[SHOWN])
        self.offers(SINCE)
        refused = pressed(APPROVE_ROUTES, DEVICE, routes=[SHOWN, SINCE])["error"]
        self.assertEqual((refused["code"], refused["details"]), ("conflict", {"gone": [SHOWN]}))
        self.assertEqual(decided(held), ApprovalRequest.State.STALE)
        self.assertEqual(self.queued(), [])
