"""The brakes on agents (``agent_access``) and the agents HQ knows (``agent_registry``):
who sets one, whom it stops, and what outlives it.

The pause is refused at each door by ``api.tests.test_promises_each_door``, a
device by ``test_agent_devices``, and what an agent already asked for by
``test_one_pause``.
"""

from functools import partial
from unittest import mock

from django.conf import settings
from django.db import DatabaseError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from pydantic import TypeAdapter

from hq.domains.control_plane.models import CapabilityRule
from hq.domains.projects.models import Project
from hq.platform.api.tests.doors import Caller, at_the_door, each_door
from hq.platform.api.tests.tokens import ISSUER
from hq.platform.core.audit import audited_labels
from hq.platform.core.models import AgentAccess, AgentDevice, AgentIdentity, AuditLog
from hq.platform.core.testing import GROUPS_GIVE_ROLES, declare, operator, person, resolving, thrown_away

from .. import capability_policy, roles
from ..agent_access import (
    API_KIND,
    API_RECORD,
    REMOVE_AGENT,
    SET_AGENT_ACCESS,
    SET_AGENT_BLOCK,
    SET_AGENT_GRANT,
    refusal,
)
from ..agent_devices import APPROVE_AGENT_DEVICE, BLOCK_AGENT_DEVICE
from ..agent_limits import Limits, Slot
from ..agent_registry import observe
from ..capabilities import CAPABILITY_AUDIT_TYPE, command_spec
from ..capability_policy import SET_POLICY
from ..command_routes import command_url
from ..linked_accounts import bind_sign_in, sign_in_subject
from ..markup_testing import within
from ..refusal_codes import Code
from ..role_choices import Role
from ..security import Capability, Principal, host_capabilities, subject_of, web_principal
from .consent import pressed

AGENT, OTHER = "example-agent", "example-other-agent"
KEY = "example-key"
LAPTOP = "nLAPTOP1CNTRL"


class BrakeTests(TestCase):
    def setUp(self):
        self.person = operator(self.client)
        bind_sign_in(self.person, KEY)
        self.agent = AgentIdentity.objects.create(client_id=AGENT, person_key=KEY, person=self.person, granted=["read"])
        self.device = AgentDevice.objects.create(identity=self.agent, person=self.person, node_id=LAPTOP)
        self.subject = subject_of(AGENT, KEY)

    def test_each_switch_is_set_never_toggled_and_each_change_names_who_made_it(self):
        def state(row, field):
            return lambda: bool(getattr(type(row).objects.get(pk=row.pk), field))

        paused = AgentAccess.objects.create(pk=1)
        for command, target, field, stands in (
            (SET_AGENT_ACCESS, None, "paused", state(paused, "paused")),
            (SET_AGENT_BLOCK, self.subject, "blocked", state(self.agent, "blocked_at")),
            (APPROVE_AGENT_DEVICE, str(self.device.pk), "approved", state(self.device, "approved_at")),
            (BLOCK_AGENT_DEVICE, str(self.device.pk), "blocked", state(self.device, "blocked_at")),
        ):
            with self.subTest(command):
                for on in (True, True, False):
                    answer = pressed(command, target, principal=web_principal(self.person), **{field: on})
                    self.assertTrue(answer["ok"], answer)
                    self.assertEqual(stands(), on)
                    # The command's own page, opened for it, offers only the change.
                    pressable = {
                        each.words
                        for each in within(self.client.get(command_url(command, target or "")), "data-command-form")
                    }
                    words = dict(command_spec(command).variants)
                    self.assertEqual(pressable & set(words.values()), {words["off" if on else "on"]})
                # The changes, apart from the act of a press that changed nothing.
                changes = AuditLog.objects.filter(metadata__operation=command).exclude(
                    object_type=CAPABILITY_AUDIT_TYPE
                )
                self.assertEqual([row.actor_label for row in changes], ["operator"] * 2)

    def test_nothing_that_governs_an_agent_is_set_without_the_grant_to_govern_agents(self):
        lacking = Principal("operator", "web", host_capabilities() - {Capability.GOVERN_AGENTS})
        for command in (
            SET_AGENT_ACCESS,
            SET_AGENT_BLOCK,
            SET_AGENT_GRANT,
            SET_POLICY,
            REMOVE_AGENT,
            APPROVE_AGENT_DEVICE,
            BLOCK_AGENT_DEVICE,
        ):
            with self.subTest(command):
                target = "example-target" if command_spec(command).target else None
                self.assertEqual(pressed(command, target, principal=lacking)["error"]["code"], Code.FORBIDDEN)

    def test_a_brake_hq_cannot_read_refuses(self):
        agent = Principal(AGENT, "mcp", frozenset({"read"}), person_key=KEY, device=LAPTOP)
        AgentDevice.objects.update(approved_at=timezone.now())
        self.assertIsNone(refusal(agent))
        for model, code in (
            (AgentAccess, Code.AGENTS_PAUSED),
            (AgentIdentity, Code.AGENT_BLOCKED),
            (AgentDevice, Code.DEVICE_BLOCKED),
        ):
            unreadable = mock.patch.object(model.objects, "filter", side_effect=DatabaseError("locked"))
            with self.subTest(code), unreadable:
                self.assertEqual(refusal(agent).code, code)

    def test_a_granted_agent_takes_a_rule_before_its_first_call(self):
        """Its first call may write, so the rule that holds it is set before HQ has seen it."""

        self.agent.delete()
        grants = {OTHER: {"machine": ["write_projects"]}, AGENT: {"delegated": True}}
        permissions = {"read": "", "write_projects": ""}
        spec = {"issuer": settings.OIDC_ISSUER, "permissions": permissions, "grants": grants}
        declare(API_RECORD, API_KIND, spec)
        columns, _groups = capability_policy.matrix()
        self.assertEqual({column.subject for column in columns}, {self.subject, OTHER})
        for client, key in ((OTHER, ""), (AGENT, KEY)):
            cell = {"subject": subject_of(client, key), "capability": "project.create", "rule": "approve"}
            answer = pressed(SET_POLICY, principal=web_principal(self.person), rules=[cell])
            self.assertEqual((answer["changed"], answer["problems"]), (1, []))

    def test_a_removed_agent_takes_its_devices_and_its_own_rules_and_no_other_agents(self):
        AgentIdentity.objects.create(client_id=OTHER, granted=["read"])
        for subject in (self.subject, OTHER):
            CapabilityRule.objects.create(subject=subject, capability="project.create", rule="allow")

        answer = pressed(REMOVE_AGENT, self.subject, principal=web_principal(self.person))

        self.assertEqual((answer["client_id"], answer["devices"], answer["rules"]), (AGENT, 1, 1))
        self.assertEqual(AgentIdentity.objects.get().client_id, OTHER)
        self.assertFalse(AgentDevice.objects.exists())
        self.assertEqual(CapabilityRule.objects.get().subject, OTHER)
        event = AuditLog.objects.get(metadata__operation=REMOVE_AGENT, object_type=audited_labels()[AgentIdentity])
        self.assertEqual((event.actor_label, event.action), ("operator", AuditLog.Action.DELETED))
        self.assertIn(AGENT, event.message)

    def test_an_agent_a_limit_stands_on_is_removed_and_asks_only_where_its_client_keeps_its_grant(self):
        def rule(name):
            return lambda: CapabilityRule.objects.create(subject=self.subject, capability="project.create", rule=name)

        for case, limit in (
            ("blocked", lambda: AgentIdentity.objects.update(blocked_at=timezone.now())),
            ("its device blocked", lambda: AgentDevice.objects.update(blocked_at=timezone.now())),
            ("its call blocked", rule("deny")),
            ("its call asked about", rule("approve")),
        ):
            with self.subTest(case), thrown_away():
                asks = partial(command_spec(REMOVE_AGENT).passkey, None, self.agent)
                self.agent.refresh_from_db()
                self.assertFalse(asks())
                limit()
                self.agent.refresh_from_db()
                self.assertTrue(asks(), "no grant of HQ's to withdraw")
                grants = {AGENT: {"delegated": True}}
                declare(API_RECORD, API_KIND, {"issuer": settings.OIDC_ISSUER, "grants": grants})
                self.assertFalse(asks(), "its grant goes with it")
                other = AgentIdentity.objects.create(client_id=AGENT, person_key="example-other")
                self.assertTrue(asks(), "another person's agent keeps the grant")
                other.delete()
                self.assertTrue(pressed(REMOVE_AGENT, self.subject, principal=web_principal(self.person))["ok"])
                self.assertFalse(AgentIdentity.objects.exists())

    def test_only_what_gives_an_agent_more_asks_for_the_passkey(self):
        CapabilityRule.objects.create(subject=OTHER, capability="project.create", rule="approve")
        grants = {OTHER: {"machine": ["read"]}}
        declare(API_RECORD, API_KIND, {"issuer": settings.OIDC_ISSUER, "grants": grants})

        def rule(name):
            return {"rules": [{"subject": OTHER, "capability": "project.create", "rule": name}]}

        for command, asks, payload in (
            (SET_AGENT_ACCESS, True, {"paused": False}),
            (SET_AGENT_ACCESS, False, {"paused": True}),
            (SET_AGENT_BLOCK, True, {"blocked": False}),
            (SET_AGENT_BLOCK, False, {"blocked": True}),
            (APPROVE_AGENT_DEVICE, True, {"approved": True}),
            (APPROVE_AGENT_DEVICE, False, {"approved": False}),
            (BLOCK_AGENT_DEVICE, True, {"blocked": False}),
            (BLOCK_AGENT_DEVICE, False, {"blocked": True}),
            (SET_POLICY, True, rule("allow")),
            (SET_POLICY, True, rule("")),
            (SET_POLICY, False, rule("approve")),
            (SET_POLICY, False, rule("deny")),
            (SET_AGENT_GRANT, True, {"machine": ["read", "write_projects"]}),
            (SET_AGENT_GRANT, True, {"delegated": True}),
            (SET_AGENT_GRANT, False, {"machine": ["read"]}),
            (SET_AGENT_GRANT, False, {"machine": []}),
        ):
            with self.subTest(command, **payload):
                spec = command_spec(command)
                sent = TypeAdapter(spec.command_type).validate_python(payload)
                self.assertEqual(spec.passkey(sent, OTHER), asks)

    def test_a_page_offers_the_state_agents_are_not_in_and_names_whom_each_acts_for(self):
        viewer = person(username="riley")
        roles.assign(viewer, Role.VIEWER)
        AgentIdentity.objects.create(client_id=OTHER, granted=["read"], person=viewer)
        for paused, offered in ((False, "1"), (True, "0")):
            AgentAccess.objects.update_or_create(pk=1, defaults={"paused": paused})
            page = self.client.get(reverse("agent_policy"))
            self.assertContains(self.client.get(reverse("dashboard")), f'name="paused" value="{offered}"')
        self.assertContains(page, "riley")
        self.assertContains(page, 'data-role="viewer"')


@GROUPS_GIVE_ROLES
class OneSubjectPerAgentAndPersonTests(TestCase):
    """One client two people signed in is two agents: a retry key, a block and
    a rule kept against one person's leave the other's as it was."""

    def test_what_is_kept_against_one_persons_agent_is_not_the_others(self):
        at_the_door(self)
        callers = []
        for name in ("example-anna", "example-ben"):
            bind_sign_in(operator(username=name), sign_in_subject(ISSUER, name))
            callers.append(Caller(AGENT, "read write_projects", {"sub": name, **resolving()}))
        anna, ben = callers
        subject = {"client_id": AGENT, "person_key": sign_in_subject(ISSUER, "example-anna")}
        rule = {"subject": subject_of(*subject.values()), "capability": "project.create", "rule": "deny"}
        for door in each_door(self, anna):
            with door:

                def asked(caller, key, door=door):
                    answer = door.as_(caller).capability("project.create", {"name": "Shared", "idempotency_key": key})
                    return None if answer["ok"] else answer["error"]["code"]

                self.assertEqual((asked(anna, "same"), asked(ben, "same")), (None, None))
                self.assertEqual(Project.objects.filter(name="Shared").count(), 2)
                CapabilityRule.objects.create(**rule)
                self.assertEqual((asked(anna, "ruled"), asked(ben, "ruled")), (Code.DENIED_BY_POLICY, None))
                if door.name in ("api", "mcp"):
                    AgentIdentity.objects.filter(**subject).update(blocked_at=timezone.now())
                    self.assertEqual((asked(anna, "blocked"), asked(ben, "blocked")), (Code.AGENT_BLOCKED, None))


class ObservedTests(TestCase):
    def test_only_a_token_is_an_agent_and_a_sighting_never_blocks_a_call(self):
        read = frozenset({Capability.READ})
        for caller in (None, Principal("op", "web", read), Principal("mcp-service-account", "mcp", read)):
            observe(caller)
        with mock.patch.object(AgentIdentity.objects, "filter", side_effect=RuntimeError("locked")):
            observe(Principal(AGENT, "mcp", read, granted=read))

        self.assertFalse(AgentIdentity.objects.exists())


@override_settings(SEVERINO_AGENT_CALLS_AT_ONCE=2, SEVERINO_AGENT_CALLS_AT_ONCE_OVERALL=3)
class AtOnceTests(SimpleTestCase):
    def test_a_call_given_back_twice_frees_one_place(self):
        limits = Limits(lambda: 1000.0)
        slot, _held = limits.occupy(AGENT), limits.occupy(AGENT)
        for _ in range(2):
            with slot:
                pass

        self.assertIsInstance(limits.occupy(AGENT), Slot)
        self.assertEqual(limits.occupy(AGENT).code, Code.TOO_MANY_CALLS)
