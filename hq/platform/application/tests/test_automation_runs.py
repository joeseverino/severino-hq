"""A procedure is run through its own command, at HQ's one checkpoint, and
queued for the automation worker; nothing runs. Every manifest here is a
synthetic ``example.*`` one, supplied as an extension supplies it."""

import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ApprovalRequest, CapabilityRule, ManagedResource, OperationRequest
from hq.platform.application.markup_testing import links, text
from hq.platform.core.models import AgentIdentity
from hq.platform.core.testing import AGENT, MCP_READER, operator

from ..capabilities import command_spec, run_capability
from ..capability_policy import Rule, matrix, set_rule
from ..controller import claim_next_operation
from ..security import Capability, Principal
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


class QueuedRunTests(RunTestCase):
    def test_a_run_queues_what_the_worker_needs(self):
        answer = self.ask(run_payload(APP, correlation="example-investigation-7"))

        self.assertTrue(answer["ok"], answer)
        self.assertTrue(answer["queued"])
        operation = OperationRequest.objects.get()
        self.assertEqual(operation.action, OperationRequest.Action.RUN)
        self.assertEqual(operation.state, OperationRequest.State.QUEUED)
        self.assertEqual((operation.resource.key, operation.resource.kind), (RESTART_KEY, KIND))
        self.assertEqual(
            operation.input,
            {
                "generation": operation.resource.generation,
                "operation": RESTART,
                "revision": REVISION,
                "parameters": {"service": "web"},
                "hosts": [APP],
                "correlation": "example-investigation-7",
            },
        )
        self.assertEqual(answer["operation"]["correlation"], "example-investigation-7")
        self.assertEqual(operation.resource.spec["revision"], REVISION)

    def test_hosts_are_resolved_to_the_machine_each_is(self):
        from ..machines import Machine

        self.supply.know(Machine(APP, aliases=("web.example.com",)), Machine(DB))

        self.assertTrue(self.ask(run_payload("WEB.example.com.", APP, DB))["ok"])

        self.assertEqual(OperationRequest.objects.get().input["hosts"], [APP, DB])

    def test_a_read_procedure_runs_under_a_read_grant(self):
        self.supply(manifest(id=LOGS, effect="read", retry="safe"))

        answer = run_capability(f"automation.{LOGS}.run", run_payload(), principal=MCP_READER).answer

        self.assertTrue(answer["ok"], answer)
        self.assertEqual(OperationRequest.objects.get().input["operation"], LOGS)

    def test_a_new_revision_pins_the_record_anew(self):
        from .procedures import NEXT_REVISION

        self.ask(run_payload())
        OperationRequest.objects.update(state=OperationRequest.State.SUCCEEDED, completed_at="2026-01-01T00:00:00Z")
        self.supply(manifest(revision=NEXT_REVISION))

        self.assertTrue(self.ask(run_payload(), key="example-run-2")["ok"])

        resource = ManagedResource.objects.get(key=RESTART_KEY)
        self.assertEqual((resource.spec["revision"], resource.generation), (NEXT_REVISION, 2))


class OwnReadTests(TestCase):
    """A reading only a run takes is kept current by HQ running the playbook that states it."""

    def test_hq_runs_each_read_that_states_a_reading_only_a_run_takes_on_every_machine_it_reaches(self):
        from hq.platform.application.contracts import Closed

        from ..outbound_work import run_for_host

        class Nothing(Closed):
            pass

        states = {"readings": ("host.health",), "preconditions": (), "verification": ()}
        Supply(
            self,
            manifest(id="example.host_health", effect="read", retry="safe", input_type=Nothing, **states),
            # A change, and a read that needs an input of its own, are never run by HQ alone.
            manifest(id="example.health_fix", input_type=Nothing, readings=("host.health",)),
            manifest(id=LOGS, effect="read", retry="safe", **states),
        )

        ran = run_for_host("automation.reads")
        run_for_host("automation.reads")

        self.assertEqual(ran["state"], "succeeded", ran)
        run = OperationRequest.objects.get()
        self.assertEqual(
            (run.action, run.state, run.input["operation"], run.input["hosts"]),
            (OperationRequest.Action.RUN, OperationRequest.State.QUEUED, "example.host_health", [APP, DB, EDGE]),
        )
        self.assertFalse(ApprovalRequest.objects.exists())


class AgentAskedRunTests(RunTestCase):
    """A procedure that changes a machine waits for a person whenever an agent
    asks for it, and no rule an operator sets for that agent lets it past."""

    CHANGES = (RESTART_RUN, "automation.example.wipe.run")

    def setUp(self):
        super().setUp()
        self.supply(manifest(), manifest(id="example.wipe", effect="destructive"), manifest(id=LOGS, effect="read"))
        AgentIdentity.objects.create(
            client_id=AGENT.actor, interfaces=["mcp"], granted=["read", "manage_infrastructure"]
        )
        self.user = operator(username="example-operator")

    def assert_held(self, name):
        answer = self.ask(run_payload(), principal=AGENT, name=name)

        self.assertEqual(answer.get("status"), "awaiting_approval", answer)
        self.assertFalse(OperationRequest.objects.exists())

    def test_a_change_an_agent_asks_waits_for_a_person(self):
        for name in self.CHANGES:
            with self.subTest(name):
                self.assert_held(name)

    def test_no_agent_rule_can_allow_a_change(self):
        for name in self.CHANGES:
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    set_rule(subject=AGENT.actor, spec=command_spec(name), rule=Rule.ALLOW, user=self.user)
                # A rule stored past that refusal still lifts nothing.
                CapabilityRule.objects.update_or_create(
                    subject=AGENT.actor, capability=name, defaults={"rule": Rule.ALLOW}
                )
                self.assert_held(name)

    def test_the_agents_page_offers_no_allow_for_a_change(self):
        _columns, groups = matrix()
        offered = {
            row.name: {value for cell in row.cells for value, _ in cell.options}
            for group in groups
            for row in group.rows
        }

        for name in self.CHANGES:
            self.assertNotIn(Rule.ALLOW, offered[name], name)
        self.assertIn(Rule.ALLOW, offered[f"automation.{LOGS}.run"])


class HeldRunCardTests(RunTestCase):
    """A held run's card, once approved, stands as the run it queued, ending
    as its outcome linked to it, and a reader sets it aside like any other
    item; waiting on Approve or Reject, it is never set aside."""

    def setUp(self):
        super().setUp()
        self.supply(manifest())
        AgentIdentity.objects.create(
            client_id=AGENT.actor, interfaces=["mcp"], granted=["read", "manage_infrastructure"]
        )
        self.ask(run_payload(APP, DB), principal=AGENT)
        self.held = ApprovalRequest.objects.get()

    def card(self):
        from ..attention import rows as queued_rows

        return [item for item in queued_rows() if item.subject == str(self.held.pk)]

    def can_be_set_aside(self, card):
        from ..action_items import sortable
        from ..dashboard import finding_rows

        (row,) = finding_rows("example.approvals", "Waiting for approval", (card,))
        return sortable(dict(row))

    def test_an_approved_card_stands_as_its_run_then_as_its_outcome(self):
        from datetime import timedelta

        from django.urls import reverse
        from django.utils import timezone

        from .test_approval_staleness import decided

        (asked,) = self.card()
        self.assertFalse(self.can_be_set_aside(asked))

        decided(self.held)
        run = OperationRequest.objects.get()

        (card,) = self.card()
        self.assertTrue(card.under_way.live)
        self.assertTrue(self.can_be_set_aside(card))
        # Approve and Reject are gone from it, so its own button opens the run.
        self.assertEqual(
            (card.primary.label, card.primary.url), ("Open run", reverse("jobs:run", kwargs={"pk": run.pk}))
        )

        OperationRequest.objects.update(state="failed", completed_at=timezone.now())
        (card,) = self.card()
        self.assertIsNone(card.under_way)
        self.assertEqual(card.severity, "serious")
        self.assertTrue(self.can_be_set_aside(card))

        OperationRequest.objects.update(completed_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(self.card(), [])

    def test_an_approved_card_waits_on_its_queued_run_while_no_worker_reports(self):
        from datetime import timedelta

        from ..derivation_testing import frozen
        from .test_approval_staleness import decided

        decided(self.held)
        with frozen() as clock:
            clock.shift(timedelta(hours=6))
            (card,) = self.card()
        self.assertIsNotNone(card.under_way)


class PreviewTests(RunTestCase):
    """Any playbook previews through its own run command, in check mode, held
    to every rule its run is held to."""

    def test_a_preview_reaches_the_worker_as_check_mode_and_a_run_never_does(self):
        self.assertTrue(self.ask(run_payload(check=True))["ok"])

        claimed = claim_next_operation("example-worker", capabilities=((KIND, "run"),))
        self.assertIs(claimed["input"]["check"], True)
        OperationRequest.objects.update(state=OperationRequest.State.SUCCEEDED, completed_at="2026-01-01T00:00:00Z")
        self.assertTrue(self.ask(run_payload(), key="example-run-2")["ok"])
        acted = OperationRequest.objects.get(state=OperationRequest.State.QUEUED)
        self.assertNotIn("check", acted.input)

    def test_an_agent_s_preview_of_a_change_waits_for_a_person_and_approving_it_only_previews(self):
        from .test_approval_staleness import decided

        AgentIdentity.objects.create(
            client_id=AGENT.actor, interfaces=["mcp"], granted=["read", "manage_infrastructure"]
        )
        answer = self.ask(run_payload(check=True), principal=AGENT)
        self.assertEqual(answer.get("status"), "awaiting_approval", answer)
        self.assertFalse(OperationRequest.objects.exists())

        decided(ApprovalRequest.objects.get())

        self.assertIs(OperationRequest.objects.get().input["check"], True)


class DoorbellTests(RunTestCase):
    """A queued run rings the automation worker's doorbell once it is stored, and nothing else does."""

    def setUp(self):
        super().setUp()
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(SEVERINO_CONTROLLER_DOORBELL=str(directory / "controller-doorbell")))
        self.marker = directory / "automation-doorbell"

    def test_a_queued_run_rings_once_it_commits(self):
        with self.captureOnCommitCallbacks() as committed:
            self.assertTrue(self.ask(run_payload())["queued"])
            self.assertFalse(self.marker.exists(), "The doorbell rang before the run was stored.")

        for callback in committed:
            callback()
        self.assertTrue(self.marker.exists())

    def test_a_refused_run_does_not_ring(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.ask(run_payload())
        self.marker.unlink()

        with self.captureOnCommitCallbacks(execute=True):
            self.refused(run_payload(DB), "precondition", key="example-run-2")

        self.assertFalse(self.marker.exists())

    def test_a_retried_run_does_not_ring_again(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.ask(run_payload())
        self.marker.unlink()

        with self.captureOnCommitCallbacks(execute=True):
            self.ask(run_payload())

        self.assertEqual(OperationRequest.objects.count(), 1)
        self.assertFalse(self.marker.exists())


class RefusedRunTests(RunTestCase):
    def test_an_unknown_procedure_is_no_command(self):
        self.refused(run_payload(), "unknown_capability", name="automation.example.unknown.run")

    def test_a_machine_the_procedure_is_not_written_for_is_refused(self):
        self.supply(manifest(hosts=(DB,)))

        error = self.refused(run_payload(APP), "precondition")

        self.assertEqual(error["details"]["refused"], [APP])
        self.assertFalse(OperationRequest.objects.exists())

    def test_a_kind_the_procedure_is_not_written_for_is_refused(self):
        self.supply(manifest(target_kinds=("example.vm",)))

        self.refused(run_payload(APP), "precondition")

    def test_a_machine_the_worker_has_no_login_to_as_the_run_s_profile_is_refused_when_asked(self):
        self.supply(
            manifest(),
            manifest(id="example.package_upgrade", privilege="example.package_admin"),
            manifest(id=LOGS, effect="read", retry="safe"),
        )
        # The read login to the app, and the change login to the database.
        self.supply.reach((APP, "read"), (DB, "example.package_admin"))

        unprivileged = self.refused(run_payload(APP, DB), "precondition")
        privileged = self.refused(
            run_payload(APP), "precondition", name="automation.example.package_upgrade.run", key="example-run-2"
        )
        self.assertEqual(unprivileged["details"]["missing"], [{"machine": DB, "profile": "read"}])
        self.assertEqual(privileged["details"]["missing"], [{"machine": APP, "profile": "example.package_admin"}])
        self.assertFalse(OperationRequest.objects.exists())

        # A read, and a change that names no privilege, go through the read login.
        self.assertTrue(self.ask(run_payload(APP), name=f"automation.{LOGS}.run", key="example-run-3")["queued"])
        OperationRequest.objects.update(state=OperationRequest.State.SUCCEEDED, completed_at="2026-01-01T00:00:00Z")
        self.assertTrue(self.ask(run_payload(APP), key="example-run-4")["queued"])

    def test_a_playbook_that_delegates_runs_only_while_a_login_reaches_each_machine_it_delegates_to(self):
        from ..playbook_reach import reachable

        delegating = manifest(delegates_to=(DB,))
        self.supply(delegating)
        self.supply.reach((APP, "read"))

        error = self.refused(run_payload(APP), "precondition")
        self.assertEqual(error["details"]["missing"], [{"machine": DB, "profile": "read"}])
        self.assertEqual(reachable(delegating), ())

        self.supply.reach((APP, "read"), (DB, "read"))
        self.assertTrue(self.ask(run_payload(APP), key="example-run-2")["queued"])
        # The worker reads which machines to carry logins to from the record it claims.
        claimed = claim_next_operation("example-worker", capabilities=((KIND, "run"),))
        self.assertEqual(claimed["resource"]["spec"]["delegates_to"], [DB])
        self.assertEqual(claimed["input"]["hosts"], [APP])

    def test_an_agent_s_ask_the_run_refuses_is_refused_before_a_person_is_asked(self):
        # A machine no login reaches, and a workflow instance the agent names itself.
        self.supply.reach((APP, "read"))
        for payload, code in (
            (run_payload(DB), "precondition"),
            (run_payload(APP, finding="example-none"), "invalid_input"),
        ):
            with self.subTest(code):
                self.refused(payload, code, principal=AGENT, key=f"example-{code}")
                self.assertFalse(ApprovalRequest.objects.exists())

    def test_a_host_hq_does_not_know_is_refused(self):
        error = self.refused(run_payload("unknown.example.com"), "not_found")

        self.assertEqual(error["details"]["unknown"], ["unknown.example.com"])

    def test_a_procedure_switched_off_is_refused(self):
        self.ask(run_payload())
        OperationRequest.objects.update(state=OperationRequest.State.SUCCEEDED, completed_at="2026-01-01T00:00:00Z")
        ManagedResource.objects.filter(key=RESTART_KEY).update(enabled=False)

        self.refused(run_payload(), "precondition", key="example-run-2")


class OneWriterTests(RunTestCase):
    def setUp(self):
        super().setUp()
        self.supply(manifest(), manifest(id=LOGS))
        self.first = self.ask(run_payload(APP, DB))["operation"]

    def test_a_run_on_a_machine_another_run_holds_is_refused_naming_it(self):
        error = self.refused(run_payload(DB), "precondition", name=f"automation.{LOGS}.run", key="example-run-2")

        self.assertEqual(error["details"]["holding"]["id"], self.first["id"])
        self.assertEqual(OperationRequest.objects.count(), 1)

    def test_a_second_run_of_one_procedure_is_refused_naming_the_first(self):
        error = self.refused(run_payload(EDGE), "precondition", key="example-run-2")

        self.assertEqual(error["details"]["holding"]["id"], self.first["id"])

    def test_a_run_on_other_machines_is_queued(self):
        self.assertTrue(self.ask(run_payload(EDGE), name=f"automation.{LOGS}.run", key="example-run-2")["queued"])

    def test_a_machine_is_free_once_its_run_ends(self):
        OperationRequest.objects.update(state="failed", completed_at="2026-01-01T00:00:00Z")

        self.assertTrue(self.ask(run_payload(DB), name=f"automation.{LOGS}.run", key="example-run-2")["queued"])

    def test_the_refusal_says_whether_the_playbook_or_a_machine_is_held(self):
        machine = self.refused(run_payload(DB), "precondition", name=f"automation.{LOGS}.run", key="example-run-2")
        playbook = self.refused(run_payload(EDGE), "precondition", key="example-run-3")

        self.assertEqual((machine["details"]["shared"], machine["details"]["machines"]), ([DB], sorted((APP, DB))))
        self.assertEqual(playbook["details"]["shared"], [])


class HeldBehindARunTests(RunTestCase):
    """A change an agent asks for is never held for an Approve that a run
    waiting or working on its playbook or machines would refuse."""

    def setUp(self):
        super().setUp()
        self.supply(manifest(), manifest(id=LOGS))
        AgentIdentity.objects.create(
            client_id=AGENT.actor, interfaces=["mcp"], granted=["read", "manage_infrastructure"]
        )
        from .test_approvals import an_operator

        self.decider = an_operator()

    def decisions(self):
        from ..approvals import offers

        held = ApprovalRequest.objects.get()
        offer = offers(self.decider, (held,))[held.pk]
        return [link.name for link in offer.actions], offer

    def test_an_ask_behind_a_run_is_refused_naming_it_and_holds_nothing(self):
        first = self.ask(run_payload(APP, DB))["operation"]

        error = self.refused(run_payload(DB), "precondition", principal=AGENT, name=f"automation.{LOGS}.run")

        self.assertEqual(error["details"]["holding"]["id"], first["id"])
        self.assertFalse(ApprovalRequest.objects.exists())

    def test_a_request_held_before_a_run_began_offers_no_approve_until_that_run_ends(self):
        from ..approvals import APPROVE, REJECT

        self.ask(run_payload(DB), principal=AGENT, name=f"automation.{LOGS}.run")
        self.assertEqual(self.decisions()[0], [APPROVE, REJECT])
        first = self.ask(run_payload(APP, DB))["operation"]

        decisions, offer = self.decisions()
        self.assertEqual(decisions, [REJECT])
        self.assertIn(first["id"], offer.href)

        OperationRequest.objects.update(state="failed", completed_at="2026-01-01T00:00:00Z")
        self.assertEqual(self.decisions()[0], [APPROVE, REJECT])


class LapsedHoldTests(RunTestCase):
    """A run whose worker stopped renewing holds neither its playbook nor its
    machines, as the next claim would end it."""

    def setUp(self):
        super().setUp()
        self.supply(manifest(), manifest(id=LOGS))
        self.first = self.ask(run_payload(APP, DB))["operation"]
        claim_next_operation("example-worker", capabilities=((KIND, "run"),))
        OperationRequest.objects.filter(pk=self.first["id"]).update(lease_expires_at="2026-01-01T00:00:00Z")

    def test_its_machine_takes_another_playbook_s_run(self):
        self.assertTrue(self.ask(run_payload(DB), name=f"automation.{LOGS}.run", key="example-run-2")["queued"])

    def test_its_playbook_runs_again(self):
        self.assertTrue(self.ask(run_payload(EDGE), key="example-run-2")["queued"])

    def test_it_ends_with_its_outcome_unknown(self):
        self.ask(run_payload(EDGE), key="example-run-2")

        lapsed = OperationRequest.objects.get(pk=self.first["id"])
        self.assertEqual(lapsed.result["outcome"]["ending"], "unknown")

    def test_a_live_lease_still_holds(self):
        OperationRequest.objects.filter(pk=self.first["id"]).update(lease_expires_at="2999-01-01T00:00:00Z")

        self.refused(run_payload(DB), "precondition", name=f"automation.{LOGS}.run", key="example-run-2")


class HeldRunPageTests(RunTestCase):
    """The Run page says which run is in the way, in words, and links to it."""

    def setUp(self):
        super().setUp()
        self.supply(manifest(), manifest(id=LOGS))
        self.first = self.ask(run_payload(APP, DB))["operation"]
        operator(self.client)
        machines = patch(
            "hq.platform.application.machines.machine_catalog", side_effect=lambda **_: self.supply.machines
        )
        machines.start()
        self.addCleanup(machines.stop)

    def post(self, name, *hosts):
        from django.urls import reverse

        return self.client.post(
            reverse("command", args=[name]),
            {"hosts": list(hosts), "parameters.service": "web", "__confirm_effect": "on", "__retry_key": name},
        )

    def test_a_held_machine_names_it_and_the_run_on_it_with_a_link(self):
        from django.urls import reverse

        page = self.post(f"automation.{LOGS}.run", DB)

        said = text(page)
        self.assertEqual(page.status_code, 409)
        self.assertNotIn("details.holding", said)
        self.assertIn(f"{DB} is busy with a run of", said)
        self.assertIn("waiting since", said)
        (holder,) = [href for words, href in links(page.content) if words == "See that run"]
        self.assertEqual(holder, reverse("jobs:run", kwargs={"pk": self.first["id"]}))
        self.assertEqual(self.client.get(holder).status_code, 200)


class PreviewPageTests(RunTestCase):
    """A preview changes nothing, so its page asks no confirmation of a change
    and its button says what it does; a run that changes things still asks."""

    def setUp(self):
        super().setUp()
        operator(self.client)
        machines = patch(
            "hq.platform.application.machines.machine_catalog", side_effect=lambda **_: self.supply.machines
        )
        machines.start()
        self.addCleanup(machines.stop)

    def post(self, *hosts, **sent):
        from django.urls import reverse

        asked = {"hosts": list(hosts), "parameters.service": "web", "__retry_key": "example-preview", **sent}
        return self.client.post(reverse("command", args=[RESTART_RUN]), asked, follow=True)

    def test_a_preview_is_sent_with_no_confirmation_and_says_it_was_asked_for(self):
        page = self.post(APP, check="on")

        self.assertEqual(page.status_code, 200)
        self.assertIs(OperationRequest.objects.get().input["check"], True)
        self.assertIn(f"{command_spec(RESTART_RUN).words('preview')} requested", text(page))

    def test_a_run_that_changes_things_is_refused_with_no_confirmation(self):
        page = self.post(APP)

        self.assertEqual(page.status_code, 400)
        self.assertFalse(OperationRequest.objects.exists())

    def test_a_preview_drawn_again_asks_no_confirmation_and_its_button_says_preview(self):
        from hq.platform.application.markup_testing import select, within

        page = self.post(check="on")

        self.assertEqual(page.status_code, 400)
        (confirmation,) = [
            field
            for field in within(page.content.decode(), "data-command-form")
            if field.attrs.get("name") == "__confirm_effect"
        ]
        self.assertNotIn("required", confirmation.attrs)
        (button,) = [found for found in select(page.content.decode(), "type", "submit") if "btn" in found.classes]
        self.assertEqual(button.words, command_spec(RESTART_RUN).words("preview"))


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
        from typing import Annotated

        from pydantic import StringConstraints

        from hq.platform.application.contracts import Closed

        from ..machines import Machine

        class Input(Closed):
            service_unit: Annotated[str, StringConstraints(pattern=r"^[a-z.-]+[.]service$")]

        self.input = Input
        self.supply = Supply(
            self, manifest(id=self.PLAYBOOK, effect="read", input_type=Input, investigates=("unit-restarting",))
        )
        self.supply.know(Machine(self.MACHINE))
        self.client.force_login(self.owner)

    def offered(self):
        from django.urls import reverse

        queue = self.client.get(reverse("action_items"))
        return [href for _, href in links(queue.content) if self.COMMAND in href]

    def test_the_queue_opens_the_run_with_the_service_and_queues_what_it_prefilled(self):
        from urllib.parse import parse_qs, urlsplit

        from django.urls import reverse
        from django.utils import timezone

        (url,) = self.offered()
        form = self.client.get(url).context["form"]
        self.assertEqual(form.initial["hosts"], [self.MACHINE])
        self.assertEqual(form.initial["parameters.service_unit"], self.SERVICE)
        self.assertEqual(
            self.client.get(f"{url}&parameters.service_unit=wrong.service").context["form"].initial,
            form.initial,
        )
        self.assertFalse(
            OperationRequest.objects.filter(action=OperationRequest.Action.RUN, input__operation=self.PLAYBOOK).exists()
        )
        OperationRequest.objects.filter(
            action=OperationRequest.Action.RUN,
            state__in=(OperationRequest.State.QUEUED, OperationRequest.State.CLAIMED),
        ).update(state=OperationRequest.State.SUCCEEDED, completed_at=timezone.now())
        response = self.client.post(
            url,
            {"hosts": form.initial["hosts"], "parameters.service_unit": form.initial["parameters.service_unit"]},
        )
        self.assertEqual(response.status_code, 302, text(response))
        queued = OperationRequest.objects.get(action=OperationRequest.Action.RUN, input__operation=self.PLAYBOOK)
        self.assertEqual(queued.input["hosts"], [self.MACHINE])
        self.assertEqual(queued.input["parameters"], {"service_unit": self.SERVICE})
        # The run is a step of the way of the finding it was started from, which its page draws.
        filed = [f"finding_run:{key}" for key in queued.filings.values_list("key", flat=True)]
        self.assertEqual(filed, parse_qs(urlsplit(url).query)["flow"])
        page = self.client.get(reverse("jobs:run", kwargs={"pk": queued.pk}))
        self.assertTrue(page.context["sequences"])

    def test_a_finding_the_reader_cannot_see_supplies_no_inputs(self):
        from urllib.parse import parse_qs, urlsplit

        from hq.platform.core.testing import NOBODY

        from ..record_errors import HostRefusal
        from ..sequences import opened

        (url,) = self.offered()
        (instance,) = parse_qs(urlsplit(url).query)["flow"]
        with self.assertRaises(HostRefusal):
            opened(instance, self.COMMAND, NOBODY)

    def test_a_fix_whose_run_needs_an_input_of_its_own_is_never_offered_as_it_stands(self):
        self.supply(manifest(id=self.PLAYBOOK, input_type=self.input, fixes=("unit-restarting",)))
        self.assertEqual(self.offered(), [])

    def test_an_investigation_left_to_read_what_it_picks_is_never_offered(self):
        """An input left to its default reads what the playbook picks, not what the finding is about."""

        from hq.platform.application.contracts import Closed

        class Input(Closed):
            revision: str = ""

        self.supply(manifest(id=self.PLAYBOOK, effect="read", input_type=Input, investigates=("unit-restarting",)))
        self.assertEqual(self.offered(), [])

    def test_multiple_restarting_services_leave_the_input_open(self):
        from hq.domains.control_plane.provider_inventory import ProviderInventory

        (url,) = self.offered()
        for inventory in ProviderInventory.objects.filter(kind="host.unit"):
            extra = next((row for row in inventory.records if row.get("unit") == self.SERVICE), None)
            if extra:
                inventory.records = [*inventory.records, {**extra, "unit": "example-second.service"}]
                inventory.save(update_fields=["records"])
                break
        else:
            self.fail("The showcase has no restarting service.")

        form = self.client.get(url).context["form"]
        self.assertEqual(form.initial["hosts"], [self.MACHINE])
        self.assertNotIn("parameters.service_unit", form.initial)

    def test_a_full_filesystem_opens_the_run_on_its_mount(self):
        from typing import Annotated

        from pydantic import StringConstraints

        from hq.platform.application.contracts import Closed

        class Input(Closed):
            mount: Annotated[str, StringConstraints(pattern=r"^/[A-Za-z0-9/_.-]*$")]

        self.supply(
            manifest(id=self.PLAYBOOK, effect="read", input_type=Input, investigates=("filesystem-nearly-full",))
        )

        (url,) = self.offered()
        form = self.client.get(url).context["form"]
        self.assertEqual(form.initial["hosts"], [self.MACHINE])
        self.assertEqual(form.initial["parameters.mount"], "/")

    def test_a_job_on_hqs_machine_is_looked_into_on_that_machine(self):
        """A worker that stopped reporting is about no machine; the one its unit runs on is the one read."""

        from hq.domains.control_plane.provider_inventory import ProviderInventory

        unit = "severino-hq-events.service"
        inventory = ProviderInventory.objects.get(kind="host.unit")
        inventory.records = [
            *inventory.records,
            {
                "unit": unit,
                "load": "loaded",
                "active": "active",
                "sub": "running",
                "read_at": inventory.records[0]["read_at"],
            },
        ]
        inventory.save(update_fields=["records"])
        self.supply(
            manifest(id=self.PLAYBOOK, effect="read", input_type=self.input, investigates=("event-channel-silent",))
        )

        (url,) = self.offered()
        form = self.client.get(url).context["form"]
        self.assertEqual(form.initial["hosts"], [self.MACHINE])
        self.assertEqual(form.initial["parameters.service_unit"], unit)
