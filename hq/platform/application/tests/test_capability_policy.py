"""Capability policy: what an operator decided must happen before a credential acts."""

from django.test import TestCase
from django.urls import reverse

from hq.domains.control_plane.models import ApprovalRequest, CapabilityRule, ManagedResource
from hq.domains.projects.models import Project
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.models import AgentIdentity, AuditLog
from hq.platform.core.testing import operator
from hq.platform.core.tests.estate_sizes import assert_cost_does_not_grow
from hq_sdk.testing import plain

from ..approvals import APPROVE, DELETING_FLAGS
from ..capabilities import capability_registry, command_spec, execute_capability, validate_command
from ..capability_policy import Rule, decide, field_name, matrix, set_rule
from ..certificates import UPLOAD
from ..integration_specs import capability_schema
from ..security import Capability, Principal, cli_principal, web_principal
from .test_approvals import POLICY_KEY, declare_policy, policy_document, update_payload
from .writers import keyed

WRITES = frozenset({Capability.READ, "write_projects", Capability.MANAGE_INFRASTRUCTURE})
DELETES = WRITES | {"delete_projects"}


def agent(actor="example-agent", interface="mcp", capabilities=WRITES):
    return Principal(actor, interface, capabilities, granted=frozenset(str(c) for c in capabilities))


def spec(name):
    return command_spec(name)


_EMPTY = {"array": [], "object": {}, "string": "", "boolean": False, "integer": 0, "number": 0}


def required_fields(registered):
    """The least payload a command accepts: each required field, empty."""

    schema = capability_schema(registered)
    return {field: _EMPTY[schema["properties"][field].get("type")] for field in schema.get("required", ())}


class PolicyTestCase(TestCase):
    def setUp(self):
        self.user = operator(username="op")
        self.operator = web_principal(self.user)

    def rule(self, subject, capability, rule):
        CapabilityRule.objects.create(subject=subject, capability=capability, rule=rule)


class DefaultTests(PolicyTestCase):
    def test_an_agents_deleting_flag_waits_like_a_delete_however_it_is_spelled(self):
        """An orphan prune deletes every record the manifest leaves out, so an
        agent's is held though the capability only writes. Another spelling
        of true (1, "true") is refused as the wrong type, so none runs a
        prune nobody approved."""

        from hq.domains.docs_index.models import DocumentationRecord

        DocumentationRecord.objects.create(doc_id="example-kept", title="Kept", obsidian_path="Kept.md")
        everything = agent(capabilities=frozenset(Capability))
        flagged = [
            (registered.name, flag, set(capability_schema(registered)["properties"]))
            for registered in capability_registry()
            for flag in DELETING_FLAGS
            if flag in capability_schema(registered).get("properties", {})
        ]
        self.assertTrue(flagged, "no command declares a deleting flag, so the hold guards nothing")
        for name, flag, fields in flagged:
            plain = required_fields(spec(name))
            for spelling in (True, 1, "true"):
                with self.subTest(capability=name, spelling=spelling):
                    confirmed = {field: spelling for field in fields if field.startswith("confirm")}

                    result = execute_capability(
                        name, keyed({**plain, **confirmed, flag: spelling}), principal=everything
                    )

                    if spelling is True:
                        self.assertEqual(result.get("status"), "awaiting_approval", result)
                    else:
                        self.assertEqual(result["error"]["code"], "invalid_input", result)
                    self.assertTrue(DocumentationRecord.objects.filter(doc_id="example-kept").exists())
            self.assertTrue(execute_capability(name, keyed(plain), principal=everything)["ok"])


class DestructiveDefaultTests(PolicyTestCase):
    """For an agent, anything destructive waits for a person unless a rule says otherwise."""

    def delete(self, principal, slug):
        return execute_capability("project.delete", keyed({"confirm": slug}), principal=principal, target=slug)

    def test_a_held_call_whose_subject_cannot_be_read_is_refused_not_run(self):
        """Nothing to show a person means nothing to approve, not no approval."""

        from unittest import mock

        from ..record_errors import RecordNotFound

        project = Project.objects.create(name="Unseen")
        with mock.patch("hq.platform.application.resources.get_resource", side_effect=RecordNotFound("x")):
            result = self.delete(agent(capabilities=DELETES), project.slug)

        self.assertEqual(result["error"]["code"], "approval_subject_unreadable")
        self.assertIn("HQ could not read what it would change", result["error"]["message"])
        self.assertNotIn("project.delete", result["error"]["message"])
        self.assertTrue(Project.objects.filter(pk=project.pk).exists())
        self.assertFalse(ApprovalRequest.objects.exists())


class AgentRuleTests(PolicyTestCase):
    """A rule names one agent and one action, over whichever surface it calls through."""

    def test_an_agents_rule_beats_the_default_for_it_alone_and_binds_no_person(self):
        create, delete = "project.create", "project.delete"
        people = self.operator, cli_principal()
        self.rule("denied", create, Rule.DENY)
        self.rule("held", create, Rule.APPROVE)
        self.rule("trusted", delete, Rule.ALLOW)
        for person in people:
            self.rule(person.actor, create, Rule.DENY)

        for interface in ("mcp", "api"):
            for actor, capability, rule, source in (
                ("denied", create, Rule.DENY, "denied policy"),
                ("held", create, Rule.APPROVE, "held policy"),
                ("trusted", delete, Rule.ALLOW, "trusted policy"),
                ("no-rule", create, Rule.ALLOW, "default"),
                # Anything destructive waits for a person.
                ("no-rule", delete, Rule.APPROVE, "default"),
            ):
                with self.subTest(actor=actor, capability=capability, interface=interface):
                    decision = decide(spec(capability), agent(actor, interface, DELETES), {}, None)
                    self.assertEqual((decision.rule, decision.source), (rule, source))
        for person in people:
            for capability in (create, delete):
                with self.subTest(interface=person.interface, capability=capability):
                    self.assertEqual(decide(spec(capability), person, {}, None).rule, Rule.ALLOW)

    def setUp(self):
        super().setUp()
        from hq.platform.core.testing import managing_everything

        managing_everything()

    def test_an_agent_kept_off_a_command_learns_nothing_of_the_record_it_names(self):
        Project.objects.create(name="Example", slug="example")
        self.rule("example-agent", "project.update", Rule.DENY)

        for target in ("example", "no-such-project"):
            with self.subTest(target=target):
                result = execute_capability("project.update", keyed({"name": "Nope"}), principal=agent(), target=target)

                self.assertEqual(result["error"]["code"], "denied_by_policy")
                denied = AuditLog.objects.filter(action=AuditLog.Action.DENIED).latest("pk")
                self.assertEqual(denied.metadata["reason"], "denied_by_policy")

    def test_on_over_a_held_declaration_is_consent_and_says_whose(self):
        declare_policy()
        self.rule("example-agent", "infrastructure.resource.update", Rule.ALLOW)

        result = execute_capability(
            "infrastructure.resource.update",
            keyed(update_payload(policy_document("group:elsewhere"))),
            principal=agent(),
            target=POLICY_KEY,
        )

        self.assertNotEqual(result.get("status"), "awaiting_approval")
        self.assertEqual(
            ManagedResource.objects.get(key=POLICY_KEY).spec["document"],
            policy_document("group:elsewhere"),
        )
        updating = spec("infrastructure.resource.update")
        decision = decide(updating, agent(), validate_command(updating, update_payload("x")), POLICY_KEY)
        self.assertTrue(decision.overrides_a_hold)
        self.assertEqual(decision.source, "example-agent policy")


class SettingTests(PolicyTestCase):
    def setUp(self):
        super().setUp()
        AgentIdentity.objects.create(client_id="example-agent", granted=["read", "write_projects", "delete_projects"])

    def set(self, **overrides):
        arguments = {
            "subject": "example-agent",
            "spec": spec("project.delete"),
            "rule": Rule.APPROVE,
            "user": self.user,
        }
        return set_rule(**{**arguments, **overrides})

    def test_a_change_is_audited_once_with_both_sides(self):
        self.assertTrue(self.set())
        self.assertFalse(self.set(), "what already holds is no change")
        self.set(rule=None)

        rows = list(
            AuditLog.objects.filter(object_type="Capability policy")
            .order_by("id")
            .values_list("object_repr", "message")
        )
        before, after = "Default", Rule.APPROVE.label
        self.assertEqual(len(rows), 2)
        for (title, message), (old, new) in zip(rows, ((before, after), (after, before)), strict=True):
            self.assertIn(spec("project.delete").title, title)
            self.assertLess(message.index(old), message.index(new))
            self.assertEqual(f"{title} {message}".count(after), 1, "a rule is said once")
        self.assertFalse(CapabilityRule.objects.exists())

    def test_a_rule_that_could_never_hold_is_refused(self):
        for said, overrides in (
            ("only reads", {"spec": spec("lookup.name.read")}),
            ("No agent named nobody", {"subject": "nobody"}),
            # Past the identity provider's grant.
            ("does not allow example-agent", {"spec": spec("content.delete")}),
            # A person's alone.
            ("", {"spec": spec(APPROVE), "rule": Rule.ALLOW}),
        ):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, said):
                self.set(**overrides)
        self.assertFalse(CapabilityRule.objects.exists())

    def test_a_persons_own_settings_take_a_rule_only_for_an_agent_a_person_signed_in(self):
        AgentIdentity.objects.create(client_id="example-machine", granted=["pin_favorites"])
        AgentIdentity.objects.create(client_id="example-assistant", granted=["pin_favorites"], person=self.user)

        self.assertTrue(self.set(subject="example-assistant", spec=spec("pin.toggle")))
        with self.assertRaisesMessage(ValueError, "example-machine signs in as itself"):
            self.set(subject="example-machine", spec=spec("pin.toggle"))
        _columns, groups = matrix()
        row = next(row for group in groups for row in group.rows if row.name == "pin.toggle")
        offered = {cell.column: bool(cell.options) for cell in row.cells}
        assistant = f"example-assistant for {self.user.get_username()}"
        self.assertEqual((offered[assistant], offered["example-machine"]), (True, False))


class PageTests(PolicyTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        AgentIdentity.objects.create(client_id="example-agent", interfaces=["mcp"], granted=["read", "write_projects"])

    def test_it_has_a_column_per_agent_seen_and_offers_only_what_was_granted(self):
        columns, groups = matrix()
        offered = {row.name: bool(cell.options) for group in groups for row in group.rows for cell in row.cells}

        self.assertEqual([column.subject for column in columns], ["example-agent"])
        self.assertEqual((offered["project.create"], offered["project.delete"]), (True, False))
        reads = [row for group in groups for row in group.rows if not row.effect.changes]
        self.assertTrue(reads)
        self.assertNotIn(Rule.APPROVE, {value for row in reads for cell in row.cells for value, _ in cell.options})
        # What only a person can do has no row.
        self.assertTrue(offered.keys().isdisjoint({APPROVE, UPLOAD}))
        self.assertIn("infrastructure.resource.reconcile", offered)
        # Everything done to one thing is one group, its reads first.
        self.assertEqual(len({group.label for group in groups}), len(groups))
        for group in groups:
            ranks = [row.effect.rank for row in group.rows]
            self.assertEqual(ranks, sorted(ranks), group.label)

    def test_saving_a_change_records_it_and_marks_the_cell(self):
        field = field_name("example-agent", "project.create")

        response = self.client.post(reverse("agent_policy"), form_keyed({field: Rule.APPROVE}), follow=True)

        self.assertIn("Saved 1 change", plain(response.content))
        self.assertEqual(CapabilityRule.objects.get().rule, Rule.APPROVE)
        _columns, groups = matrix()
        cell = next(cell for group in groups for row in group.rows for cell in row.cells if cell.field == field)
        self.assertEqual(cell.rule, Rule.APPROVE)

    def test_the_matrix_costs_the_same_however_many_agents(self):
        def arrange(count):
            for index in range(AgentIdentity.objects.count(), count):
                AgentIdentity.objects.create(client_id=f"agent-{index}", granted=["read"])
                CapabilityRule.objects.create(subject=f"agent-{index}", capability="project.create", rule=Rule.DENY)

        def agents(drawn):
            columns, _groups = drawn
            return len(columns)

        assert_cost_does_not_grow(self, sizes=(1, 8), arrange=arrange, draw=lambda _count: matrix(), rows=agents)
