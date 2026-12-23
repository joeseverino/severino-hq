"""Every agent call is placed on the tailnet device tailscaled says sent it,
and does nothing from a device until the person it acts for approves it there.

Held at both doors, through HQ's own admission. What the Agents page shows and
lets each person press is ``core.tests.test_agent_page``'s.
"""

from contextlib import nullcontext

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from hq.domains.control_plane.models import ApprovalRequest, CapabilityRule
from hq.domains.projects.models import Project
from hq.platform.api.tests.doors import API, MCP, Caller, at_the_door, each_door
from hq.platform.api.tests.tokens import ISSUER
from hq.platform.core.models import AgentDevice, AgentIdentity, AuditLog
from hq.platform.core.testing import GROUPS_GIVE_ROLES, operator, resolving
from hq.platform.core.tests import audit_rows

from ..agent_access import REMOVE_AGENT
from ..agent_devices import APPROVE_AGENT_DEVICE as APPROVE, BLOCK_AGENT_DEVICE as BLOCK
from ..linked_accounts import bind_sign_in, sign_in_subject
from ..security import subject_of, web_principal
from .consent import pressed
from .tailscaled import answering, peer

AWAITING, BLOCKED, HELD = "device_awaiting_approval", "device_blocked", "awaiting_approval"

CLIENT = "example-agent"
PERSON = "3f1c2b7e-5a4d-4e8b-9c1a-0d2e3f4a5b6c"
KEY = sign_in_subject(ISSUER, PERSON)
# Two of the person's devices and a server, each at an address only Tailscale issues.
LAPTOP, DESKTOP, SERVER = "100.64.0.7", "100.64.0.8", "100.64.0.9"
IDS = {LAPTOP: "nLAPTOP1CNTRL", DESKTOP: "nDESKTOP1CNTRL", SERVER: "nSERVER1CNTRL"}
PEERS = {address: peer("example-device", node_id) for address, node_id in IDS.items()}
SCOPE = "read write_projects"
# An extension's call and the shell's come from no address, so neither is placed.
DOORS = (API, MCP)


def an_agent(address: str = LAPTOP, scope: str = SCOPE) -> Caller:
    return Caller(CLIENT, scope, {"sub": PERSON, **resolving()}, address)


def asked(door, slug: str) -> str | None:
    """What a change asked through ``door`` met: its refusal, that it is held, or None once it ran."""

    project = {"name": slug, "slug": slug, "status": "active", "idempotency_key": slug}
    answer = door.capability("project.create", project)
    met = answer.get("status") or answer.get("error", {}).get("code")
    if Project.objects.filter(slug=slug).exists() != (met is None):
        raise AssertionError(f"{slug} was answered {met} and did otherwise")
    return met


@GROUPS_GIVE_ROLES
class DeviceTests(TestCase):
    def setUp(self):
        at_the_door(self)
        self.person = operator()
        bind_sign_in(self.person, KEY)
        self.enterContext(answering(PEERS))

    def at(self, address: str) -> AgentDevice:
        return AgentDevice.objects.get(identity__client_id=CLIENT, node_id=IDS[address])

    def press(self, command: str, address: str, **state: bool) -> None:
        answer = pressed(command, str(self.at(address).pk), principal=web_principal(self.person), **state)
        self.assertTrue(answer["ok"], answer)

    def test_a_device_does_nothing_until_it_is_approved_and_every_row_of_a_call_names_it(self):
        for door in each_door(self, an_agent(), doors=DOORS):
            with door:
                desktop = door.as_(an_agent(DESKTOP))
                before = audit_rows.mark()
                self.assertEqual((asked(door, "first"), asked(desktop, "second")), (AWAITING, AWAITING))
                denied = audit_rows.since(before).filter(metadata__reason=AWAITING)
                self.assertEqual(set(denied.values_list("device", flat=True)), {IDS[LAPTOP], IDS[DESKTOP]})
                self.assertEqual((self.at(LAPTOP).person, self.at(LAPTOP).approved_at), (self.person, None))

                self.press(APPROVE, LAPTOP, approved=True)
                before = audit_rows.mark()
                self.assertIsNone(asked(door, "approved"))
                written = audit_rows.since(before).exclude(object_type="Agent device")
                self.assertTrue(written.filter(object_type="Project").exists())
                self.assertEqual(set(written.values_list("device", flat=True)), {IDS[LAPTOP]})
                self.assertEqual(asked(desktop, "beside"), AWAITING)

                self.press(APPROVE, DESKTOP, approved=True)
                self.press(BLOCK, LAPTOP, blocked=True)
                self.assertEqual((asked(door, "blocked"), asked(desktop, "other")), (BLOCKED, None))

                CapabilityRule.objects.create(
                    subject=subject_of(CLIENT, KEY), capability="project.create", rule=CapabilityRule.Rule.APPROVE
                )
                self.assertEqual(asked(desktop, "held"), HELD)
                self.assertEqual(ApprovalRequest.objects.get().requested_device, IDS[DESKTOP])

    def test_only_a_device_its_persons_signed_tailnet_login_owns_runs_from_its_first_call(self):
        """The person's provider signed the tailnet login as theirs; a device
        another login owns, or a tag, waits for them, and what they withdraw
        stays withdrawn until the device's owner changes."""

        mine, theirs = "person@passkey", "someone@example.com"
        self.person.linked_accounts.create(provider="tailscale", login=mine)
        peers = {
            LAPTOP: peer("example-laptop", IDS[LAPTOP], user=mine),
            DESKTOP: peer("example-desktop", IDS[DESKTOP], user=theirs),
            SERVER: peer("example-server", IDS[SERVER], tags=("tag:server",)),
        }
        moved = {**peers, DESKTOP: peer("example-desktop", IDS[DESKTOP], user=mine)}
        for door in each_door(self, an_agent(), doors=DOORS):
            with door:
                desktop, server = door.as_(an_agent(DESKTOP)), door.as_(an_agent(SERVER))
                with answering(peers):
                    self.assertIsNone(asked(door, "own"))
                    self.assertEqual((asked(desktop, "other"), asked(server, "tagged")), (AWAITING, AWAITING))
                    self.assertEqual(self.at(LAPTOP).approved_by, self.person)
                    self.press(APPROVE, LAPTOP, approved=False)
                    self.assertEqual(asked(door, "withdrawn"), AWAITING)
                with answering(moved):
                    self.assertIsNone(asked(desktop, "now-mine"))
                with answering(peers):
                    self.assertEqual(asked(desktop, "theirs-again"), AWAITING)

    def test_a_call_the_tailnet_cannot_place_is_refused_and_leaves_nothing_to_approve(self):
        away = "connection refused"
        for address, tailnet, code, said in (
            # An address no peer has, and HQ's own loopback, which the trusted networks let in.
            ("100.64.0.99", nullcontext, "device_unknown", "Agents page"),
            ("127.0.0.1", nullcontext, "device_unknown", "Agents page"),
            # The daemon's own words, which each refusal's row keeps past the container's log.
            (LAPTOP, lambda: answering(failing=away), "tailnet_unavailable", away),
        ):
            for door in each_door(self, an_agent(address), "describe_connections", doors=DOORS):
                with door, tailnet():
                    before = audit_rows.mark()

                    error = door("describe_connections")["error"]

                    self.assertEqual(error["code"], code)
                    self.assertIn(said, error["message"])
                    self.assertFalse(AgentDevice.objects.exists())
                    row = audit_rows.since(before).get(action=AuditLog.Action.DENIED)
                    self.assertEqual((row.metadata["reason"], row.metadata["source"]), (code, address))
                    self.assertEqual(away in row.message, said == away)

    def test_a_persons_own_client_and_a_deployment_with_no_tailnet_ask_no_device_approval(self):
        for caller, tailnet in (
            (an_agent(scope=f"{SCOPE} own_device"), nullcontext),
            (an_agent("127.0.0.1"), lambda: override_settings(SEVERINO_TAILSCALED_SOCKET="")),
        ):
            for door in each_door(self, caller, doors=DOORS):
                with door, tailnet():
                    self.assertIsNone(asked(door, "own"))
                    self.assertFalse(AgentDevice.objects.exists())

    def test_a_forwarded_header_does_not_move_a_call_off_the_device_that_sent_it(self):
        forwarded = an_agent().bearer() | {"X-Forwarded-For": "127.0.0.1"}

        answer = Client().get("/api/v2/", headers=forwarded, REMOTE_ADDR=LAPTOP)

        self.assertEqual(answer.json()["error"]["code"], AWAITING)

    def test_a_machine_agents_device_is_approved_by_whoever_governs_agents(self):
        for door in each_door(self, Caller(CLIENT, SCOPE, address=LAPTOP), doors=DOORS):
            with door:
                self.assertEqual(asked(door, "waits"), AWAITING)
                self.press(APPROVE, LAPTOP, approved=True)
                self.assertIsNone(asked(door, "runs"))

    def test_a_removed_agent_that_signs_in_again_is_a_new_one_whose_device_waits(self):
        for door in each_door(self, an_agent(), doors=DOORS):
            with door:
                self.assertEqual(asked(door, "first"), AWAITING)
                self.press(APPROVE, LAPTOP, approved=True)
                old = AgentIdentity.objects.get(client_id=CLIENT)
                removed = pressed(REMOVE_AGENT, subject_of(CLIENT, KEY), principal=web_principal(self.person))
                self.assertTrue(removed["ok"], removed)

                self.assertEqual(asked(door, "again"), AWAITING)
                self.assertNotEqual(AgentIdentity.objects.get(client_id=CLIENT).pk, old.pk)

    def test_a_page_never_asks_tailscaled(self):
        self.client.force_login(self.person)

        with answering(PEERS) as whois:
            for route in ("dashboard", "agent_policy", "connection", "core:audit_list"):
                with self.subTest(route=route):
                    self.assertEqual(self.client.get(reverse(route), REMOTE_ADDR=LAPTOP).status_code, 200)

        whois.assert_not_called()
