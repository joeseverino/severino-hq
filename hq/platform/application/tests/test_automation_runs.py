"""A procedure is run through its own command, at HQ's one checkpoint, and
queued for the automation worker; nothing runs. Every manifest here is a
synthetic ``example.*`` one, supplied as an extension supplies it."""

import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Annotated
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from pydantic import Field

from hq.domains.control_plane.models import (
    ApprovalRequest,
    CapabilityRule,
    OperationRequest,
    WorkflowInstance,
)
from hq.platform.application.markup_testing import links, select, text, within
from hq.platform.core.models import AgentIdentity
from hq.platform.core.testing import AGENT, operator

from ..capabilities import command_spec, run_capability
from ..capability_policy import Rule, matrix, set_rule
from ..command_fields import RequiredText
from ..command_forms import command_form_class
from ..command_targets import record_options
from ..contracts import Closed
from ..controller import claim_next_operation
from ..instance_rows import close_ended
from ..integration_specs import capability_schema
from ..machines import Machine
from ..playbook_reach import reachable
from ..security import Capability, Principal
from .consent import decided
from .procedures import APP, DB, EDGE, RESTART, RESTART_KEY, RESTART_RUN, REVISION, Supply, manifest, run_payload

# A person's own click in the browser, which is their consent.
OPERATOR = Principal("example-operator", "web", frozenset({Capability.READ, Capability.MANAGE_INFRASTRUCTURE}))
KIND = "automation.operation"
LOGS = "example.service_logs"


class RunTestCase(TestCase):
    def setUp(self):
        self.supply = Supply(self, manifest())

    def ask(self, payload, *, principal=OPERATOR, key="example-run-1", name=RESTART_RUN):
        return run_capability(name, payload, principal=principal, idempotency_key=key).answer

    def refused(self, payload, code, **asked):
        answer = self.ask(payload, **asked)
        self.assertFalse(answer["ok"], answer)
        self.assertEqual(answer["error"]["code"], code, answer)
        return answer["error"]

    def ended(self, state=OperationRequest.State.SUCCEEDED):
        OperationRequest.objects.update(state=state, completed_at=timezone.now())


class QueuedRunTests(RunTestCase):
    def test_a_run_queues_what_the_worker_needs_on_the_machine_each_host_is(self):
        self.supply.know(Machine(APP, aliases=("web.example.com",)), Machine(DB))
        hosts = ("WEB.example.com.", APP, DB)

        answer = self.ask(run_payload(*hosts, correlation="example-investigation-7"))

        self.assertTrue(answer["ok"], answer)
        operation = OperationRequest.objects.get()
        self.assertEqual((operation.resource.key, operation.resource.kind), (RESTART_KEY, KIND))
        self.assertEqual(
            operation.input,
            {
                "generation": operation.resource.generation,
                "operation": RESTART,
                "revision": REVISION,
                "parameters": {"service": "web"},
                "hosts": [APP, DB],
                "correlation": "example-investigation-7",
            },
        )

    def test_hq_runs_each_read_that_states_a_reading_only_a_run_takes_on_every_machine_it_reaches(self):
        from hq.platform.application.contracts import Closed

        from ..outbound_work import run_for_host

        class Nothing(Closed):
            pass

        states = {"readings": ("host.health",), "preconditions": (), "verification": ()}
        self.supply(
            manifest(id="example.host_health", effect="read", retry="safe", input_type=Nothing, **states),
            # A change, and a read that needs an input of its own, are never run by HQ alone.
            manifest(id="example.health_fix", input_type=Nothing, readings=("host.health",)),
            manifest(id=LOGS, effect="read", retry="safe", **states),
        )

        ran = run_for_host("automation.reads")
        run_for_host("automation.reads")

        self.assertEqual(ran["state"], "succeeded", ran)
        run = OperationRequest.objects.get()
        self.assertEqual((run.input["operation"], run.input["hosts"]), ("example.host_health", [APP, DB, EDGE]))
        self.assertFalse(ApprovalRequest.objects.exists())

    def test_the_worker_s_doorbell_rings_once_a_run_is_stored_and_for_nothing_else(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(SEVERINO_CONTROLLER_DOORBELL=str(directory / "controller-doorbell")))
        marker = directory / "automation-doorbell"
        with self.captureOnCommitCallbacks() as committed:
            self.assertTrue(self.ask(run_payload())["queued"])
            self.assertFalse(marker.exists(), "The doorbell rang before the run was stored.")
        for callback in committed:
            callback()
        self.assertTrue(marker.exists())
        marker.unlink()

        with self.captureOnCommitCallbacks(execute=True):
            self.refused(run_payload(DB), "precondition", key="example-refused")
            self.ask(run_payload())

        self.assertFalse(marker.exists(), "A refused run or a retry rang it.")


class AgentAskedRunTests(RunTestCase):
    """A procedure that changes a machine waits for a person whenever an agent
    asks for it, and no rule an operator sets for that agent lets it past."""

    def setUp(self):
        super().setUp()
        self.supply(manifest(), manifest(id="example.wipe", effect="destructive"), manifest(id=LOGS, effect="read"))
        AgentIdentity.objects.create(
            client_id=AGENT.actor, interfaces=["mcp"], granted=["read", "manage_infrastructure"]
        )

    def test_no_agent_rule_can_allow_a_change(self):
        user = operator(username="example-operator")
        _columns, groups = matrix()
        offered = {
            row.name: {value for cell in row.cells for value, _ in cell.options}
            for group in groups
            for row in group.rows
        }
        self.assertIn(Rule.ALLOW, offered[f"automation.{LOGS}.run"])
        for name in (RESTART_RUN, "automation.example.wipe.run"):
            with self.subTest(name):
                self.assertNotIn(Rule.ALLOW, offered[name])
                with self.assertRaises(ValueError):
                    set_rule(subject=AGENT.actor, spec=command_spec(name), rule=Rule.ALLOW, user=user)
                # A rule stored past that refusal still lifts nothing.
                CapabilityRule.objects.create(subject=AGENT.actor, capability=name, rule=Rule.ALLOW)

                answer = self.ask(run_payload(), principal=AGENT, name=name)

                self.assertEqual(answer.get("status"), "awaiting_approval", answer)
                self.assertFalse(OperationRequest.objects.exists())

    def test_approving_an_agent_s_preview_only_previews_and_a_run_is_never_sent_as_one(self):
        self.ask(run_payload(check=True), principal=AGENT)
        decided(ApprovalRequest.objects.get())

        claimed = claim_next_operation("example-worker", capabilities=((KIND, "run"),))
        self.assertIs(claimed["input"]["check"], True)
        self.ended()
        self.ask(run_payload(), key="example-run-2")
        self.assertNotIn("check", OperationRequest.objects.get(state=OperationRequest.State.QUEUED).input)

    def test_an_approved_card_stands_as_its_run_then_as_its_outcome_which_alone_is_set_aside(self):
        from ..action_items import sortable
        from ..attention import rows as queued_rows
        from ..dashboard import finding_rows
        from ..findings.derived import finding_key
        from ..instances import stands

        self.ask(run_payload(APP, DB), principal=AGENT)
        held = ApprovalRequest.objects.get()

        def card():
            return next((item for item in queued_rows() if item.subject == str(held.pk)), None)

        def can_be_set_aside():
            work = {finding_key(card()): stands(card(), queued=True)}
            (row,) = finding_rows("example.approvals", "Waiting for approval", (card(),), work)
            return sortable(dict(row))

        self.assertFalse(can_be_set_aside())
        decided(held)
        self.assertTrue(stands(card()).under_way.live)
        self.assertFalse(can_be_set_aside())

        self.ended("failed")
        self.assertEqual((stands(card()).under_way, card().severity), (None, "serious"))
        self.assertTrue(can_be_set_aside())

        close_ended()
        WorkflowInstance.objects.update(ended_at=timezone.now() - timedelta(hours=1))
        self.assertIsNone(card())


class RefusedRunTests(RunTestCase):
    def test_a_machine_a_playbook_is_not_written_for_or_hq_does_not_know_is_refused(self):
        for n, (case, terms, host, code) in enumerate(
            (
                ("another machine's", {"hosts": (DB,)}, APP, "precondition"),
                ("another kind's", {"target_kinds": ("example.vm",)}, APP, "precondition"),
                ("no machine HQ knows", {}, "unknown.example.com", "not_found"),
            )
        ):
            with self.subTest(case):
                self.supply(manifest(**terms))
                self.refused(run_payload(host), code, key=f"example-{n}")
                self.assertFalse(OperationRequest.objects.exists())

    def test_a_run_goes_only_where_a_login_reaches_each_machine_it_acts_on_as_its_own_profile(self):
        privileged = "example.package_upgrade"
        self.supply(
            manifest(delegates_to=(EDGE,)),
            manifest(id=privileged, privilege="example.package_admin"),
            manifest(id=LOGS, effect="read", retry="safe"),
        )
        # The read login to the app, and the change login to the database.
        self.supply.reach((APP, "read"), (DB, "example.package_admin"))

        for name, machine, profile in (
            (RESTART_RUN, EDGE, "read"),
            (f"automation.{privileged}.run", APP, "example.package_admin"),
        ):
            with self.subTest(name):
                error = self.refused(run_payload(APP), "precondition", name=name, key=name)
                self.assertEqual(error["details"]["missing"], [{"machine": machine, "profile": profile}])
        self.assertEqual(reachable(self.supply.manifests[0]), ())
        self.assertFalse(OperationRequest.objects.exists())

        # A read, and a change that names no privilege, go through the read login.
        self.assertTrue(self.ask(run_payload(APP), name=f"automation.{LOGS}.run", key="example-run-3")["queued"])
        self.ended()
        self.supply.reach((APP, "read"), (EDGE, "read"))
        self.assertTrue(self.ask(run_payload(APP), key="example-run-4")["queued"])
        # The worker reads which machines to carry logins to from the record it claims.
        claimed = claim_next_operation("example-worker", capabilities=((KIND, "run"),))
        self.assertEqual((claimed["resource"]["spec"]["delegates_to"], claimed["input"]["hosts"]), ([EDGE], [APP]))


class OneWriterTests(RunTestCase):
    """One run at a time writes to a machine, and one of each playbook runs."""

    def setUp(self):
        super().setUp()
        self.supply(manifest(), manifest(id=LOGS))
        self.first = self.ask(run_payload(APP, DB))["operation"]

    def leased(self, until):
        OperationRequest.objects.update(
            state=OperationRequest.State.CLAIMED,
            claimed_by="example-worker",
            claimed_at="2025-12-31T23:55:00Z",
            lease_expires_at=until,
        )

    def test_a_playbook_and_its_machines_are_held_until_their_run_ends_or_its_lease_does(self):
        cases = (
            ("waiting", lambda: None, True),
            ("working", lambda: self.leased("2999-01-01T00:00:00Z"), True),
            ("its worker gone", lambda: self.leased("2026-01-01T00:00:00Z"), False),
            ("ended", lambda: self.ended("failed"), False),
        )
        for case, stands, holds in cases:
            for name, host in ((RESTART_RUN, EDGE), (f"automation.{LOGS}.run", DB)):
                with self.subTest(case, asked=name), transaction.atomic():
                    stands()
                    answer = self.ask(run_payload(host), name=name, key="example-run-2")
                    self.assertEqual(answer["ok"], not holds, answer)
                    if holds:
                        self.assertEqual(answer["error"]["details"]["holding"]["id"], self.first["id"])
                    first = OperationRequest.objects.get(pk=self.first["id"])
                    if case == "its worker gone":
                        self.assertEqual(first.result["outcome"]["ending"], "unknown")
                    transaction.set_rollback(True)

    def test_a_run_on_other_machines_is_queued(self):
        self.assertTrue(self.ask(run_payload(EDGE), name=f"automation.{LOGS}.run", key="example-run-2")["queued"])


class Window(Closed):
    start: RequiredText
    hours: Annotated[int, Field(ge=1, le=12)] = 2


class Maintenance(Closed):
    service: RequiredText
    window: Window


class RunPageTests(RunTestCase):
    """What a playbook's own page asks and says as its form is sent."""

    def setUp(self):
        super().setUp()
        self.supply(manifest(), manifest(id=LOGS))
        operator(self.client)
        self.enterContext(
            patch("hq.platform.application.machines.machine_catalog", side_effect=lambda **_: self.supply.machines)
        )

    def post(self, name, *hosts, **sent):
        asked = {"hosts": list(hosts), "parameters.service": "web", "__retry_key": name, **sent}
        return self.client.post(reverse("command", args=[name]), asked, follow=True)

    def test_a_held_machine_names_it_and_the_run_on_it_with_a_link(self):
        first = self.ask(run_payload(APP, DB))["operation"]

        page = self.post(f"automation.{LOGS}.run", DB, __confirm_effect="on")

        self.assertEqual(page.status_code, 409)
        self.assertIn(f"{DB} is busy with a run of", text(page))
        self.assertNotIn("details.holding", text(page))
        (holder,) = [href for words, href in links(page.content) if words == "See that run"]
        self.assertEqual(holder, reverse("jobs:run", kwargs={"pk": first["id"]}))

    def test_only_a_run_that_changes_things_asks_a_confirmation(self):
        self.assertEqual(self.post(RESTART_RUN, APP).status_code, 400)
        self.assertFalse(OperationRequest.objects.exists())

        # A preview drawn again asks none, and its button says what it does.
        page = self.post(RESTART_RUN, check="on")
        self.assertEqual(page.status_code, 400)
        (confirmation,) = [
            field
            for field in within(page.content.decode(), "data-command-form")
            if field.attrs.get("name") == "__confirm_effect"
        ]
        self.assertNotIn("required", confirmation.attrs)
        (button,) = [found for found in select(page.content.decode(), "type", "submit") if "btn" in found.classes]
        self.assertEqual(button.words, command_spec(RESTART_RUN).words("preview"))

        self.assertEqual(self.post(RESTART_RUN, APP, check="on").status_code, 200)
        self.assertIs(OperationRequest.objects.get().input["check"], True)

    def test_an_object_inside_the_inputs_is_drawn_as_its_fields_too(self):
        self.supply(manifest(input_type=Maintenance))
        machines = patch(
            "hq.platform.application.machines.machine_catalog", side_effect=lambda **_: self.supply.machines
        )
        machines.start()
        self.addCleanup(machines.stop)
        spec = command_spec(RESTART_RUN)
        form_class = command_form_class(
            spec, record_choices=record_options(capability_schema(spec), principal=OPERATOR)
        )

        self.assertTrue(form_class.base_fields["parameters.window.start"].required)
        self.assertFalse(form_class.base_fields["parameters.window.hours"].required)
        form = form_class(
            {
                "hosts": [APP],
                "parameters.service": "web",
                "parameters.window.start": "02:00",
                "__confirm_effect": "on",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.command_payload["parameters"], {"service": "web", "window": {"start": "02:00"}})
        self.assertTrue(self.ask(form.command_payload)["ok"])


class FindingInvestigationTests(TestCase):
    """A queue link opens the adopted command with context from a readable finding."""

    MACHINE = "docker-host-01"
    SERVICE = "example-upload.service"
    PLAYBOOK = "example.unit_history"
    COMMAND = f"automation.{PLAYBOOK}.run"

    @classmethod
    def setUpTestData(cls):
        from hq.platform.core import seeds
        from hq.platform.core.example_estate.testing import throwaway_media

        with throwaway_media(), seeds.built("showcase") as owner:
            cls.owner = owner

    def setUp(self):

        from pydantic import StringConstraints

        from hq.platform.application.contracts import Closed

        class Unit(Closed):
            service_unit: Annotated[str, StringConstraints(pattern=r"^[a-z.-]+[.]service$")]

        class Mount(Closed):
            mount: Annotated[str, StringConstraints(pattern=r"^/[A-Za-z0-9/_.-]*$")]

        class Picks(Closed):
            revision: str = ""

        self.Unit, self.Mount, self.Picks = Unit, Mount, Picks
        self.supply = Supply(self)
        self.supply.know(Machine(self.MACHINE))
        self.client.force_login(self.owner)

    def offered(self, input_type, rule="unit-restarting", **fields):
        """The queue's links to the playbook adopted to look into ``rule``."""

        terms = fields or {"effect": "read", "investigates": (rule,)}
        self.supply(manifest(id=self.PLAYBOOK, input_type=input_type, **terms))
        queue = self.client.get(reverse("action_items"))
        return [href for _, href in links(queue.content) if self.COMMAND in href]

    def opens_on(self, input_type, rule="unit-restarting"):
        (url,) = self.offered(input_type, rule)
        initial = self.client.get(url).context["form"].initial
        self.assertEqual(initial["hosts"], [self.MACHINE])
        return {name: value for name, value in initial.items() if name.startswith("parameters.")}

    def restarts(self, unit, **state):
        from hq.domains.control_plane.provider_inventory import ProviderInventory

        inventory = ProviderInventory.objects.filter(kind="host.unit").first()
        (found,) = [row for row in inventory.records if row.get("unit") == self.SERVICE]
        inventory.records = [*inventory.records, {**found, "unit": unit, **state}]
        inventory.save(update_fields=["records"])

    def test_the_queue_opens_the_run_with_the_service_and_queues_what_it_prefilled(self):
        from hq.platform.core.testing import NOBODY

        from ..instances import opened
        from ..record_errors import HostRefusal

        (url,) = self.offered(self.Unit)
        initial = self.client.get(url).context["form"].initial
        self.assertEqual((initial["hosts"], initial["parameters.service_unit"]), ([self.MACHINE], self.SERVICE))
        forged = self.client.get(f"{url}&parameters.service_unit=wrong.service")
        self.assertEqual(forged.context["form"].initial, initial)
        (instance,) = parse_qs(urlsplit(url).query)["flow"]
        # One the reader cannot see supplies no inputs.
        with self.assertRaises(HostRefusal):
            opened(instance, self.COMMAND, NOBODY)

        runs = OperationRequest.objects.filter(action=OperationRequest.Action.RUN)
        runs.update(state=OperationRequest.State.SUCCEEDED, completed_at=timezone.now())
        sent = {name: initial[name] for name in ("hosts", "parameters.service_unit")}
        self.assertEqual(self.client.post(url, sent).status_code, 302)
        queued = runs.get(input__operation=self.PLAYBOOK)
        self.assertEqual(
            (queued.input["hosts"], queued.input["parameters"]), ([self.MACHINE], {"service_unit": self.SERVICE})
        )
        # The run is a step of the way of the finding it was started from.
        self.assertEqual(queued.instance.name, instance)

    def test_a_run_opens_on_what_its_finding_is_about_or_is_not_offered(self):
        # A fix that needs an input of its own cannot run as it stands, and an
        # input left to its default reads what the playbook picks.
        self.assertEqual(self.offered(self.Unit, fixes=("unit-restarting",)), [])
        self.assertEqual(self.offered(self.Picks), [])
        self.assertEqual(self.opens_on(self.Mount, "filesystem-nearly-full"), {"parameters.mount": "/"})
        # A worker that stopped reporting is about no machine; the one its unit runs on is the one read.
        events = "severino-hq-events.service"
        self.restarts(events, active="active", sub="running")
        self.assertEqual(self.opens_on(self.Unit, "event-channel-silent"), {"parameters.service_unit": events})
        # Two that restart leave which one to the person.
        self.restarts("example-second.service")
        self.assertNotIn("parameters.service_unit", self.opens_on(self.Unit))
