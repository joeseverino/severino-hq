"""The crowded estate holds each state the example estate, a homelab run well,
never stands in, so the browser's walk over its pages draws every one."""

from datetime import timedelta

from django.db.models import Q
from django.test import TestCase, tag
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.playbook_models import SourceProposal
from hq.domains.control_plane.provider_adapters.pocket_id import in_words
from hq.platform.application import approval_review, held_answer
from hq.platform.application.agent_devices import DeviceStanding
from hq.platform.application.automation_adoption import ADOPT, catch_up, operation_registry, playbook_titles
from hq.platform.application.automation_runs import capability_name
from hq.platform.application.automation_sources import standing
from hq.platform.application.capabilities import run_capability
from hq.platform.application.capability_policy import Rule
from hq.platform.application.markup_testing import select, within
from hq.platform.application.security import cli_principal, web_principal
from hq.platform.application.work_runs import run_rows
from hq.platform.core import seeds
from hq.platform.core.example_estate import automation
from hq.platform.core.example_estate.agents import signing_in_through_pocket_id
from hq.platform.core.example_estate.names import EDGE
from hq.platform.core.example_estate.testing import sign_in, throwaway_media
from hq.platform.core.tests import crowding, crowding_agents

State = OperationRequest.State


def _runs(*conditions, **lookups):
    return OperationRequest.objects.filter(*conditions, action=OperationRequest.Action.RUN, **lookups)


@tag("walk")
class CrowdedEstateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.enterClassContext(throwaway_media())
        cls.enterClassContext(signing_in_through_pocket_id())
        with seeds.built(crowding.NAME) as owner:
            cls.user = owner

    def setUp(self):
        catch_up()
        sign_in(self.client, self.user)

    def test_the_agents_page_draws_every_state_a_rule_an_agent_and_a_device_can_be_in(self):
        page = self.client.get(f"{reverse('agent_policy')}?all=1")

        # A rule is each state of a ``Rule``, or the default, each said in its tone.
        chosen = [
            element
            for element in within(page, "data-policy")
            if element.tag == "option" and "selected" in element.attrs
        ]
        self.assertEqual({option.attrs["value"] for option in chosen}, {"", *Rule})
        for option in chosen:
            (setting,) = [element for element in option.ancestors if element.tag == "select"]
            self.assertIn(
                f"tone-{Rule(option.attrs['value']).tone if option.attrs['value'] else 'neutral'}", setting.classes
            )
        self.assertTrue(select(page, "data-unavailable"), "a cell past an agent's grant")
        # An agent a viewer signed in: what of its grant is in force, and what is beyond their role.
        row = " ".join(element.words for element in within(page, "data-client", crowding_agents.READER))
        self.assertTrue(within(page, "data-role", "viewer"))
        self.assertIn("beyond riley's role: Write calendar", row)
        # An agent whose last sign-in did not carry a permission HQ offers, named with its fix.
        missing = select(page, "data-missing")
        self.assertTrue([element for element in missing if in_words(crowding_agents.NOT_CARRIED) in element.words])
        # Where an agent stands from its registration on, and what Pocket ID holds for it past its grant.
        stands = {row.attrs["data-admission"] for row in select(page, "data-admission")}
        self.assertLessEqual({"not_granted", "ready", "granting", "device_waits", "allowed", "blocked"}, stands)
        self.assertTrue(select(page, "data-undeclared"), "a permission given only in Pocket ID")
        # Unplaced is a call on no device, which has no row.
        drawn = {row.attrs["data-device-standing"] for row in select(page, "data-device-standing")}
        self.assertEqual(drawn, {standing.value for standing in DeviceStanding} - {DeviceStanding.UNPLACED.value})
        self.assertTrue(select(page, "data-prompt"), "a device waits for the owner")

    def test_the_newest_scan_waits_for_a_person_marks_what_it_widens_and_reads_each_procedure_apart(self):
        pending = standing().pending
        self.assertIsNotNone(pending, "a commit newer than the one adopted waits")
        self.assertEqual(pending.plan.proposal.revision, automation.WIDENED_REVISION)
        groups = {group.label: group for group in pending.preview.groups}

        self.assertTrue(
            pending.unmarked or any(group.widens for group in groups.values()),
            "a widening is marked before anything is adopted",
        )
        self.assertEqual(set(groups), {procedure["title"] for procedure in automation.PROCEDURES + automation.WIDENED})
        self.assertTrue(any(group.changed for group in groups.values()))
        self.assertTrue(pending.preview.unchanged, "a playbook that stays is named")
        self.assertFalse([held for held in held_answer.pending(principal=cli_principal()) if held.capability == ADOPT])
        # Beside it, a scan that proposed what HQ cannot adopt, and one that failed.
        self.assertTrue(
            any(procedure["problems"] for proposal in SourceProposal.objects.all() for procedure in proposal.procedures)
        )
        self.assertTrue(
            OperationRequest.objects.filter(action=OperationRequest.Action.SCAN, state=State.FAILED).exists()
        )

    def test_a_run_is_in_every_state(self):
        now = timezone.now()
        states = {
            "waiting": _runs(state=State.QUEUED),
            # Still working hours after the estate is built.
            "working": _runs(state=State.CLAIMED, lease__expires_at__gt=now + timedelta(hours=2)),
            "done": _runs(state=State.SUCCEEDED),
            "failed a task": _runs(state=State.FAILED, result__outcome__ending="task_failed"),
            "machine unreached": _runs(state=State.FAILED, result__outcome__ending="unreachable"),
            "key refused": _runs(state=State.FAILED, result__outcome__ending="key_refused"),
            "cancelled while it ran": _runs(state=State.CANCELLED, result__events__isnull=False).exclude(
                result__outcome__ending="unknown"
            ),
            "outcome unknown": _runs(state=State.CANCELLED, result__outcome__ending="unknown"),
            "called off": _runs(state=State.CANCELLED, result__reason="SwitchedOff"),
            "approved by a person": _runs(approval__isnull=False),
            "correlated": _runs(~Q(input__correlation="")),
        }
        self.assertEqual([state for state, found in states.items() if not found.exists()], [])
        refused = _runs(result__outcome__ending="key_refused").get()
        for named in ("host", "message"):
            self.assertIn(refused.result["outcome"][named], run_rows((refused,))[0].note)

    def test_a_finished_run_says_what_its_tasks_did_and_how_it_ended_never_a_task_s_warning(self):
        warned = []
        for run in _runs():
            with self.subTest(run=run.pk):
                self.assertEqual(sorted(run.hosts.values_list("host", flat=True)), sorted(run.input["hosts"]))
                if run.state not in (State.SUCCEEDED, State.FAILED):
                    continue
                note = run_rows((run,))[0].note
                warnings = [warning for event in run.result["events"] for warning in event["warnings"]]
                warned += warnings
                self.assertEqual({event["host"] for event in run.result["events"]}, set(run.input["hosts"]))
                self.assertTrue(note)
                self.assertEqual([warning for warning in warnings if warning in note], [])
        self.assertTrue(warned)

    def test_a_held_run_names_its_playbook_machines_effect_access_and_the_commit_adopted(self):
        (held,) = (each for each in held_answer.pending(principal=cli_principal()) if each.capability.endswith(".run"))
        card = approval_review.review(held, cli_principal())
        operation = held.baseline["spec"]["operation"]
        shown = {row.label: row.after for row in card["preview"].rows}
        self.assertEqual(shown["Playbook"], playbook_titles()[operation])
        for host in held.baseline["hosts"]:
            self.assertIn(host, shown["Machines"])
        adopted = operation_registry()[operation].revision
        self.assertTrue(shown["Adopted commit"] and adopted.startswith(shown["Adopted commit"]))
        self.assertIn("Effect", shown)
        self.assertIn("sudo", shown["Access"])

    def test_a_person_can_run_its_read_on_the_edge_once_its_waiting_run_ends(self):
        automation.finished(_runs(state=State.QUEUED, hosts__host=EDGE).get())
        read = operation_registry()[automation.DISK_REPORT]
        answer = run_capability(
            capability_name(read.id),
            {"hosts": [EDGE]},
            principal=web_principal(self.user),
            idempotency_key="example-read",
        ).answer

        self.assertTrue(answer.get("queued"), answer)
