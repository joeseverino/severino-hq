"""Every command's page says what it changes, where it stands and what to press.

Walked over the whole catalog, extensions' commands included when they are
installed, so a command declared tomorrow is held to it without a test of its
own: its effect stated, its buttons in its own words (a switch's as the two
words that set it, or its checkbox and name where it declares none), no warning of a blank it cannot save, and, for one an
agent may ask for, a held request said as what it wants done to its target.
"""

from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

from django.test import TestCase, override_settings, tag
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import ApprovalRequest, DashboardMachine, ProviderConnection
from hq.domains.projects.models import Project
from hq.platform.application.agent_access import SET_AGENT_ACCESS
from hq.platform.application.capabilities import capability_registry, command_spec
from hq.platform.application.capability_policy import agents_may_hold
from hq.platform.application.command_forms import (
    CONFIRMATION,
    NOTHING_TO_CHOOSE,
    SWITCH_VARIANTS,
    is_switch,
    own_fields,
    switch_field,
)
from hq.platform.application.command_routes import command_url
from hq.platform.application.command_targets import capability_target_options
from hq.platform.application.dependency_updates import DEPENDENCY_UPDATES
from hq.platform.application.effects import Effect
from hq.platform.application.glance import DASHBOARD_MACHINE
from hq.platform.application.instances import stands
from hq.platform.application.integration_specs import CapabilitySpec, command_schema
from hq.platform.application.integration_testing import override_integration_graph
from hq.platform.application.integrations import held_graph
from hq.platform.application.markup_testing import links, text, texts, within
from hq.platform.application.notification_sources import rows as queued_rows
from hq.platform.application.passkey import MAY_ASK
from hq.platform.application.plugins import plugin_capability_specs
from hq.platform.application.security import Capability, could_hold, web_principal
from hq.platform.application.tests.test_approvals import declare_policy
from hq.platform.application.tests.test_github_estate import kept, store
from hq.platform.application.tests.writers import drawn_key
from hq.platform.application.web_writes import RETRY_KEY_FIELD
from hq.platform.core import seeds
from hq.platform.core.bindings import operation_context
from hq.platform.core.command_views import SAVES_BLANKS
from hq.platform.core.models import AgentAccess
from hq.platform.core.testing import declare, managing_everything, operator


def buttons(page) -> list[str]:
    return [element.words for element in within(page, "data-command-form") if element.attrs.get("type") == "submit"]


def standing(page, spec) -> list[str]:
    """Where the form says the switch ``spec`` stands: each value of a fact
    its title names."""

    drawn = within(page, "data-command-form")
    return [
        next(later.words for later in drawn[index + 1 :] if later.tag == "dd")
        for index, element in enumerate(drawn)
        if element.tag == "dt" and element.words == spec.title
    ]


def stated(page, effect: str) -> bool:
    asked = [field for field in within(page, "data-command-form") if field.attrs.get("name") == CONFIRMATION]
    return Effect(effect).rank < Effect.INFRASTRUCTURE_CHANGE.rank or bool(asked)


def switch_words(spec) -> list[str]:
    declared = dict(spec.variants)
    return [declared.get(variant, "") for variant in SWITCH_VARIANTS]


def pressed_as_words(spec) -> bool:
    """A switch that declares both words, which it is pressed by."""

    return bool(switch_field(spec))


# What a command's page leads back to: its records, or the home it declares.
HOMES = {
    "project.create": ("Projects", "projects:list"),
    "automation.source.reject": ("Playbooks", "control_plane:playbooks"),
    "lookup.name.read": ("Tools", "control_plane:tools"),
}


@tag("walk")
class EveryCommandPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with seeds.built("showcase") as cls.user:
            managing_everything(("cloudflare_api", "example-gone"))
        # The two kinds of record a command acts on that the example estate has none of.
        declare_policy()
        ProviderConnection.objects.filter(connection_ref="example-gone").update(unreported_at=timezone.now())

    def setUp(self):
        self.client.force_login(self.user)

    def page(self, name: str, target: str = ""):
        return self.client.get(command_url(name, target))

    def test_every_page_states_its_effect_and_says_its_commands_words(self):
        for spec in capability_registry():
            with self.subTest(command=spec.name):
                page = self.page(spec.name)

                if not could_hold("web", spec.required_capabilities):
                    # Only HQ itself runs it, so not even an operator is offered its form.
                    self.assertEqual(page.status_code, 403)
                    continue
                self.assertEqual(page.status_code, 200)
                self.assertTrue(stated(page, spec.effect), f"{spec.effect} is not said on the page")
                # A record of every kind a command acts on is stored, so each picker offers one.
                self.assertNotIn(NOTHING_TO_CHOOSE, text(page))
                trail = [
                    (link.words, link.attrs["href"]) for link in within(page, "class", "page-trail") if link.tag == "a"
                ]
                if spec.name in HOMES:
                    label, route = HOMES[spec.name]
                    self.assertEqual(trail, [(label, reverse(route))])
                leaves = [href for words, href in links(page) if words in ("Cancel", "Back")]
                self.assertEqual(leaves, [trail[-1][1]])
                if page.context["submit"].refusal:
                    # Refused whatever its form holds, so its button only says why.
                    self.assertFalse(buttons(page))
                elif pressed_as_words(spec):
                    # A switch is pressed as what it sets, never as its name;
                    # one that knows where it stands offers only the change.
                    self.assertTrue(buttons(page), "no button")
                    self.assertLessEqual(set(buttons(page)), set(switch_words(spec)))
                else:
                    self.assertEqual(buttons(page), [spec.title])

    def test_every_switch_the_host_registers_declares_its_words(self):
        # An extension adopts the words in its own time, and keeps its
        # checkbox until then (WordlessSwitchTests).
        extensions = {spec.name for spec in plugin_capability_specs()}
        switches = [
            spec
            for spec in capability_registry()
            if spec.name not in extensions and is_switch(command_schema(spec.command_type))
        ]
        for spec in switches:
            with self.subTest(command=spec.name):
                self.assertTrue(all(switch_words(spec)), "a switch declares its on and off words")
        self.assertIn(DEPENDENCY_UPDATES, {spec.name for spec in switches})

    def test_a_page_says_its_command_may_ask_for_a_passkey_only_where_hq_would(self):
        for signs_in in (True, False):
            with override_settings(SEVERINO_OIDC_ENABLED=signs_in):
                for spec in (each for each in capability_registry() if each.passkey is not None):
                    with self.subTest(command=spec.name, signs_in=signs_in):
                        page = self.page(spec.name)
                        # A press refused already says only why.
                        may_ask = signs_in and not page.context["submit"].refusal
                        self.assertEqual(MAY_ASK in text(page), may_ask)

    def test_only_a_form_that_can_blank_a_field_warns_of_it(self):
        warned = set()
        for spec in capability_registry():
            schema = command_schema(spec.command_type)
            with self.subTest(command=spec.name):
                opened = self.page(spec.name)
                self.assertNotIn(SAVES_BLANKS, text(opened), "nothing is chosen yet, so nothing can be cleared")
                target = next(iter(capability_target_options(spec, principal=web_principal(self.user)) or ()), None)
                if target is None or SAVES_BLANKS not in text(self.page(spec.name, target.value)):
                    continue
                warned.add(spec.name)
                # It acts on a record, opens without its values, takes a field
                # it may be sent without, and writes a default for one left out.
                self.assertTrue(spec.target)
                self.assertFalse(spec.target_initial_fields)
                self.assertTrue(own_fields(schema) - set(schema.get("required", ())))
                self.assertIsNone(spec.keeps)
        # A record's update and a message's review keep a field left blank,
        # so they warn of nothing.
        self.assertTrue(warned)
        self.assertNotIn("project.update", warned)
        self.assertNotIn("contact.submission.review", warned)


@tag("walk")
class EveryHeldRequestTests(TestCase):
    """What a person reads when an agent's call waits for them: on its page
    and in the bell, it names the agent and the target."""

    @classmethod
    def setUpTestData(cls):
        cls.user = operator(email="operator@example.test")

    def setUp(self):
        self.client.force_login(self.user)

    def said(self, held) -> tuple[str, str, Any]:
        page = self.client.get(reverse("approvals:request", kwargs={"approval_id": held.id}), follow=True)
        (title,) = texts(page, "h1")
        (bell,) = [item for item in queued_rows() if item.subject == str(held.id)]
        return title, text(page), bell

    def test_every_command_an_agent_may_ask_for_says_what_it_wants_done(self):
        asked = [spec for spec in capability_registry() if spec.effect != "read" and agents_may_hold(spec)]
        for spec in asked:
            target = ("7" if spec.target.sent_as == "integer" else "example-target") if spec.target else ""
            # Held as an agent's call holds it, so its audit row names the agent.
            with operation_context(interface="mcp", actor="example-agent", operation="example.hold"):
                held = ApprovalRequest.objects.create(
                    capability=spec.name,
                    target=target,
                    requested_actor="example-agent",
                    requested_interface="mcp",
                    content_fingerprint="0" * 64,
                    expires_at=timezone.now() + timedelta(hours=1),
                )
            with self.subTest(command=spec.name):
                title, page, bell = self.said(held)
                # The page is titled as its row is, and both name who asked beside the title.
                self.assertEqual(title, bell.claim)
                self.assertIn("example-agent", page)
                self.assertEqual(stands(bell).asked_by, "example-agent")
                for said in (title, bell.said):
                    if target:
                        self.assertIn(target, said.split(), said)
            held.delete()
        # The commands an agent may ask for are walked.
        self.assertIn("infrastructure.resource.update", {spec.name for spec in asked})


class SwitchPageTests(TestCase):
    """A switch says where it stands and offers only the change, whether a
    record's detail holds its state (a project's dependency updates) or its
    command reads it: for a record (a machine's place on the dashboard) or for
    none (the agents' pause)."""

    @classmethod
    def setUpTestData(cls):
        cls.user = operator(email="operator@example.test")
        for slug, on in (("example-on", True), ("example-off", False)):
            Project.objects.create(
                name=slug, slug=slug, repository_url=f"https://github.com/example/{slug}", dependency_updates=on
            )
            machine = declare(slug, "machine", {"name": slug}, enabled=True)
            if on:
                DashboardMachine.objects.create(machine=machine)
        off = {"repository": "example/example-off", "url": "https://github.com/example/example-off"}
        store(**off, access=kept(), pins=[], called_workflows=[])

    def test_it_says_where_it_stands_and_offers_only_the_change(self):
        self.client.force_login(self.user)
        for name in (DEPENDENCY_UPDATES, DASHBOARD_MACHINE, SET_AGENT_ACCESS):
            spec = command_spec(name)
            for on, state, offered in ((True, "On", spec.words("off")), (False, "Off", spec.words("on"))):
                AgentAccess.objects.update_or_create(pk=1, defaults={"paused": on})
                with self.subTest(command=name, on=on):
                    target = f"example-{state.lower()}" if spec.target else ""
                    page = self.client.get(command_url(name, target))

                    self.assertEqual(standing(page, spec), [state])
                    self.assertEqual(buttons(page), [offered])
                    self.assertNotIn(SAVES_BLANKS, text(page))


@dataclass(frozen=True, slots=True)
class RemindersCommand:
    reminders: bool = False


SENT: list[bool] = []


def set_reminders(command, *, principal):
    SENT.append(command.reminders)
    return {"ok": True}


# A switch an extension declares before it adopts the on and off words.
WORDLESS = CapabilitySpec(
    "example.reminders.set",
    "Send or hold the example reminders.",
    "remote_write",
    Capability.READ,
    RemindersCommand,
    set_reminders,
    label="Send reminders",
)


class WordlessSwitchTests(TestCase):
    """A switch without its words is still a working command, set by its checkbox."""

    @classmethod
    def setUpTestData(cls):
        cls.user = operator(email="operator@example.test")

    def setUp(self):
        self.client.force_login(self.user)
        graph = held_graph()
        composed = replace(graph, capabilities={**graph.capabilities, WORDLESS.name: WORDLESS})
        self.enterContext(override_integration_graph(composed))
        SENT.clear()

    def test_it_sets_what_the_checkbox_holds(self):
        for posted, value in (({"reminders": "on"}, True), ({}, False)):
            with self.subTest(value=value):
                page = self.client.get(command_url(WORDLESS.name))
                response = self.client.post(
                    command_url(WORDLESS.name),
                    {RETRY_KEY_FIELD: drawn_key(page, "data-command-form"), **posted},
                )

                self.assertEqual(response.status_code, 302)
                self.assertEqual(SENT[-1], value)
