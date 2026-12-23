"""The Agents page: each agent with its own block and the tailnet devices it
calls from, the rules it opens on, and what an agent finds at the MCP endpoint,
asked of the server only when opened."""

import re
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings, tag
from django.urls import reverse

from hq.domains.control_plane.models import CapabilityRule
from hq.domains.control_plane.provider_adapters.pocket_id import DEVICE_SCOPE
from hq.platform.application import agent_access, denials, pocket_id_manager, roles
from hq.platform.application.capability_policy import Rule, field_name
from hq.platform.application.linked_accounts import SIGN_IN
from hq.platform.application.markup_testing import all_elements, select, within
from hq.platform.application.refusal_codes import Code
from hq.platform.application.role_choices import Role
from hq.platform.application.security import Principal, agent_grant, agent_grantable
from hq.platform.core.bindings import operation_context
from hq.platform.core.models import AgentDevice, AgentIdentity, LinkedAccount
from hq.platform.core.testing import operator, person
from hq.platform.mcp.listing import Endpoint, Offer, Offered

AGENT = "example-agent"
ROOT = Path(__file__).resolve().parents[4]


class AgentPageTests(TestCase):
    def setUp(self):
        self.person = operator(self.client, "op", email="op@example.com")

    def page(self):
        return self.client.get(reverse("agent_policy"))

    def test_a_reader_who_may_change_nothing_is_offered_no_control_or_form(self):
        viewer = person(username="riley")
        roles.assign(viewer, Role.VIEWER)
        self.client.force_login(viewer)
        page = self.page()

        access = within(page, "id", "agent-access")
        self.assertEqual([element for element in access if element.tag == "button"], [])
        self.assertEqual(select(page, "data-policy"), [])

    def test_a_press_refuses_a_field_it_has_no_place_for_by_its_name(self):
        AgentIdentity.objects.create(client_id=AGENT, interfaces=["mcp"], granted=["read"])
        posted = {"__target": AGENT, "blocked": "true", "example_extra": "x"}

        answer = self.client.post(reverse("agent_block"), posted, follow=True)

        (said,) = [str(message) for message in answer.context["messages"]]
        self.assertIn("example_extra", said)
        self.assertIsNone(AgentIdentity.objects.get(client_id=AGENT).blocked_at)

    def test_a_save_with_the_fold_of_every_rule_never_opened_changes_no_rule(self):
        """It opens on the rules that differ from the default, so a save posts
        only the rules drawn, and a rule not posted is left as it holds."""

        AgentIdentity.objects.create(client_id=AGENT, granted=["read", "write_projects", "delete_projects"])
        CapabilityRule.objects.create(
            subject=AGENT, capability="project.delete", rule=Rule.DENY, changed_by=self.person
        )
        before = set(CapabilityRule.objects.values_list("subject", "capability", "rule"))

        # What the form posts as drawn: each field's value, a select's the option it opens on.
        posted = {}
        for element in all_elements(self.page()):
            name = element.attrs.get("name", "")
            if element.tag == "input" and name and any("data-policy" in held.attrs for held in element.ancestors):
                posted[name] = element.attrs.get("value", "")
            elif element.tag == "option" and "selected" in element.attrs:
                posted[element.ancestors[-1].attrs["name"]] = element.attrs["value"]
        self.client.post(reverse("agent_policy"), posted)

        self.assertIn(field_name(AGENT, "project.delete"), posted)
        self.assertEqual(set(CapabilityRule.objects.values_list("subject", "capability", "rule")), before)

    def test_an_agent_is_told_to_sign_in_again_only_for_what_that_would_bring_it(self):
        """Never for its devices' permission, a machine's own token, or what
        its person's role lacks, whatever the installed set offers."""

        viewer = person(username="riley")
        roles.assign(viewer, Role.VIEWER)
        viewers = agent_grant(agent_grantable(), roles.grants(Role.VIEWER))
        for case, granted, whose, missing in (
            ("everything offered", agent_grantable(), self.person, False),
            ("all but its devices", agent_grantable() - {DEVICE_SCOPE}, self.person, False),
            ("a machine's token", {"read"}, None, False),
            ("all its person's role holds", viewers, viewer, False),
            ("less than its person holds", {"read"}, self.person, True),
        ):
            with self.subTest(case):
                AgentIdentity.objects.all().delete()
                AgentIdentity.objects.create(client_id=AGENT, interfaces=["mcp"], granted=sorted(granted), person=whose)
                self.assertEqual(bool(select(self.page(), "data-missing")), missing)

    def test_the_mcp_server_is_asked_only_when_its_part_is_opened_and_then_alone(self):
        endpoint = Endpoint(
            url="https://hq.example.com/api/mcp/",
            sign_in="https://hq.example.com/.well-known/oauth-protected-resource/api",
            protocol="2026-07-28",
            instructions="",
            offers=(Offer("Tools", (Offered("example_tool", "Example tool", "Reads an example.", reads_only=True),)),),
        )
        with mock.patch("hq.platform.mcp.listing.endpoint", return_value=endpoint) as asked:
            self.page()
            asked.assert_not_called()
            with mock.patch("hq.platform.application.agent_activity.standings") as standings:
                part = self.client.get(reverse("agent_policy"), HTTP_X_FRAGMENT="mcp_endpoint")

        self.assertEqual(part.status_code, 200)
        asked.assert_called()
        standings.assert_not_called()


class AddingAnAgentTests(SimpleTestCase):
    def test_a_device_is_approved_only_where_calls_are_placed_on_one(self):
        reading = mock.Mock()
        reading.resource.spec = {}
        reading.status = mock.Mock(registered=True, refused=False, allowlisted=())
        for socket, said in (("/example/tailscaled.sock", 2), ("", 0)):
            with (
                self.subTest(socket=socket),
                override_settings(SEVERINO_TAILSCALED_SOCKET=socket),
                mock.patch("hq.platform.application.pocket_id_manager.pocket_id_reading", return_value=reading),
            ):
                steps = (
                    *pocket_id_manager.person_agent_steps("https://hq.example.com/mcp"),
                    *pocket_id_manager.agent_steps(),
                )
                told = [step for step in steps if "approve its device" in str(getattr(step, "text", "")).lower()]
                self.assertEqual(len(told), said)

    @tag("source")
    def test_the_docs_point_at_the_steps_and_their_link_lands_on_a_heading(self):
        from hq.platform.application.agent_activity import CLIENT_SETUP

        guide = (ROOT / "docs" / "API.md").read_text()
        headings = {
            re.sub(r"[^a-z0-9 -]", "", heading.lower()).replace(" ", "-")
            for heading in re.findall(r"^#+ (.+)$", guide, re.MULTILINE)
        }
        self.assertIn(CLIENT_SETUP.rpartition("#")[2], headings)
        self.assertIn("/agents/#add-agent", guide)


class AgentDeviceTests(TestCase):
    """Each device an agent called from, under its agent: where it stands, and
    the controls the person reading may press."""

    def setUp(self):
        self.person = operator(self.client, "op")
        LinkedAccount.objects.create(user=self.person, provider=SIGN_IN, login="example-key")
        self.identity = AgentIdentity.objects.create(
            client_id=AGENT, person_key="example-key", interfaces=["mcp"], person=self.person
        )

    def device(self, identity=None, whose=None, **state):
        return AgentDevice.objects.create(
            identity=identity or self.identity,
            person=whose,
            node_id="nLAPTOP7CNTRL",
            name="example-laptop",
            owner="op@example.com",
            **state,
        )

    def page(self):
        return self.client.get(reverse("agent_policy"))

    def standing(self, device):
        (row,) = select(self.page(), "id", f"device-{device.pk}")
        return row.attrs["data-device-standing"]

    def asked(self):
        return [prompt.attrs["data-prompt"] for prompt in select(self.page(), "data-prompt")]

    def press(self, device, sends):
        """Press the button on the device's row or prompt that sends ``sends``, as a browser would."""

        page = self.page()
        inside = [
            element
            for attribute, value in (("id", f"device-{device.pk}"), ("data-prompt", f"device-{device.pk}"))
            for element in within(page, attribute, value)
        ]
        button = next(each for each in inside if each.tag == "button" and each.attrs.get("name") == sends)
        form = next(each for each in reversed(button.ancestors) if each.tag == "form")
        held = [each for each in inside if each.tag == "input" and form in each.ancestors]
        sent = {each.attrs["name"]: each.attrs.get("value", "") for each in (*held, button) if each.attrs.get("name")}
        return self.client.post(form.attrs["action"], sent)

    def test_a_device_waiting_for_the_reader_asks_until_approved_and_its_block_is_undone(self):
        device = self.device(whose=self.person)
        self.assertEqual(self.asked(), [f"device-{device.pk}"])

        self.press(device, "approved")
        device.refresh_from_db()
        self.assertEqual((device.approved_by, self.standing(device), self.asked()), (self.person, "approved", []))

        # Each press returns to the device's row.
        self.assertEqual(self.press(device, "blocked").url, f"{reverse('agent_policy')}#device-{device.pk}")
        self.assertEqual(self.standing(device), "blocked")
        self.press(device, "blocked")
        self.assertEqual(self.standing(device), "approved")

    def test_another_persons_device_waits_for_them_and_offers_the_reader_only_its_block(self):
        device = self.device(whose=person(username="riley"))
        page = self.page()

        self.assertEqual(self.asked(), [])
        row = within(page, "id", f"device-{device.pk}")
        offered = {element.attrs["name"] for element in row if element.tag == "button" and element.attrs.get("name")}
        self.assertEqual(offered, {"blocked"})
        response = self.client.post(
            reverse("agent_device_approval"),
            {
                "__target": device.pk,
                "approved": "1",
                "__retry_key": select(page, "name", "__retry_key")[0].attrs["value"],
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        device.refresh_from_db()
        self.assertEqual((response.status_code, device.approved_at), (403, None))

    def test_a_machine_agents_device_asks_anyone_who_governs_agents(self):
        machine = AgentIdentity.objects.create(client_id="example-machine", interfaces=["api"])

        device = self.device(machine)
        self.assertEqual(self.asked(), [f"device-{device.pk}"])

    def test_an_address_no_device_sent_is_on_the_page_as_refused_with_nothing_to_press(self):
        with operation_context(interface="mcp", actor=AGENT, operation="example"):
            # HQ's own loopback: nowhere the tailnet places a call.
            denials.record_denial(interface="mcp", reason=Code.DEVICE_UNKNOWN, actor=AGENT, source="127.0.0.1")
            # tailscaled not answering is HQ's failure, never a device's.
            denials.record_denial(interface="mcp", reason=Code.TAILNET_UNAVAILABLE, actor=AGENT, source="100.64.0.7")

        page = self.page()

        (row,) = select(page, "data-device-standing", "unplaceable")
        inside = within(page, "id", row.attrs["id"])
        self.assertFalse(
            [element for element in inside if element.attrs.get("type") == "submit" or element.tag == "form"],
            "nothing can be approved",
        )

    def test_a_refusal_from_a_device_points_at_its_row(self):
        device = self.device(whose=self.person)
        agent = Principal(AGENT, "mcp", frozenset({"read"}), person_key="example-key", device=device.node_id)

        refused = agent_access.refusal(agent)

        self.assertEqual(refused.code, "device_awaiting_approval")
        self.assertIn(f"{reverse('agent_policy')}#device-{device.pk}", refused.reason)
