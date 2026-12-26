"""One press of Fix on a container proposes its hardening change as a pull
request HQ commits, then merges and applies it once its checks pass, as an
approved app update is (``test_app_update_approval``)."""

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase
from django.urls import reverse

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest
from hq.domains.control_plane.observations.github import PULL_REQUEST_KIND
from hq.platform.application.inventory_testing import store
from hq.platform.core.testing import declare, managing_everything, operator

from .. import restore
from ..app_update_open import FIX, fixes_due
from ..app_updates import app_updates, update_state
from ..capabilities import enveloped, run_capability
from ..controller import ControllerReport, claim_next_operation, report_operation
from ..dashboard import readable_queue
from ..decisions import decision
from ..github_estate_testing import check_runs
from ..instance_rows import REFUSED, THEN
from ..instances import instances
from ..machines import Machine
from ..report_testing import bridged
from ..roles import Role, assign
from ..work_runs import CANCEL, call_work
from . import test_app_update_approval as approval
from .inventory_records import a_sweep
from .procedures import Supply
from .test_app_update_approval import AGENT, APP, CONTROLLER, MERGED, PERSON, applies, last_pull, on_branch, receipt
from .test_app_updates import UPDATER, arranged, pull
from .test_container_standard import KEPT, runtime
from .test_github_estate import store as github

# The branch HQ proposes the app's not-root fix from, and the commit it makes there.
PROPOSED = "hq/harden/app-app-not-root"
COMMITTED = "e" * 40
PASSED = check_runs(scan="success")


class ProposedFixTests(TestCase):
    """One press of Fix proposes a container's hardening change as a pull
    request from a branch of HQ's own, and once every check on the commit HQ
    made passes, merges and applies it as that person."""

    merges = approval.ApproveUpdateTests.merges
    merge = approval.ApproveUpdateTests.merge
    runs = approval.ApproveUpdateTests.runs
    applies = approval.ApproveUpdateTests.applies
    worked = approval.ApproveUpdateTests.worked
    settle = approval.ApproveUpdateTests.settle

    def setUp(self):
        managing_everything()
        operator(username=PERSON.actor)
        self.arrange()
        self.supply = Supply(self, applies())
        self.supply.machines = (*self.supply.machines, Machine(APP))

    def arrange(self, **fields):
        """The app's container run as root, its Compose file in a repository HQ reads."""

        arranged()
        store("portainer.runtime", *[runtime("app", service="app", **{**KEPT, "user": "", **fields})])
        github(compose=["compose/app/compose.yaml"], updater=UPDATER)

    def propose(self, check="not-root"):
        payload = {"address": f"{APP}:app", "check": check}
        key = "example-propose"
        return enveloped(run_capability("container.hardening.apply", payload, principal=PERSON, idempotency_key=key))

    def proposals(self):
        return OperationRequest.objects.filter(action=OperationRequest.Action.PROPOSE)

    def opened(self):
        """The controller's report of the proposal: it committed the fix and opened pull request #7 from it."""

        claimed = claim_next_operation(CONTROLLER, capabilities=(("github.proposal", "propose"),))["operation"]
        status = {
            "number": 7,
            "head_sha": COMMITTED,
            "committed": COMMITTED,
            "url": "https://github.com/example/alpha/pull/7",
        }
        generation = OperationRequest.objects.get(pk=claimed["id"]).input["generation"]
        report_operation(
            claimed["id"],
            ControllerReport(success=True, observed_generation=generation, status=status),
            controller_id=CONTROLLER,
        )

    def read(self, checks, *, head=COMMITTED, **fields):
        """GitHub read again, as a check's end on its head makes due: the
        pull request open at ``head`` with ``checks`` and ``fields``, stored by the sweep."""

        opened = pull(moves=()) | {"branch": PROPOSED, "head": head, "check_runs": checks} | fields
        bridged(
            "inventory",
            a_sweep(**{PULL_REQUEST_KIND: [{"connection_ref": "github", "repository": "example/alpha", **opened}]}),
        )

    def step(self, title):
        (update,) = app_updates()
        state = update_state(update.containers[0])
        return next(step for step in state.flow.steps if step.title == title)

    def test_fix_asks_for_one_pull_request_of_the_one_compose_file(self):
        answer = self.propose()

        self.assertTrue(answer["ok"], answer)
        (proposal,) = self.proposals()
        spec = proposal.resource.spec
        self.assertEqual(
            (spec["repository"], spec["path"], spec["branch"]), ("example/alpha", "compose/app/compose.yaml", PROPOSED)
        )
        self.assertIn('user: "1000:1000"', spec["set"])
        self.assertEqual(proposal.requested_actor, PERSON.actor)
        # A second press, from the browser, is the same proposal.
        operator(self.client)
        url = reverse("control_plane:container_fix", kwargs={"address": f"{APP}:app", "check": "not-root"})
        self.assertEqual(self.client.post(url, {"__retry_key": "example-press"}).status_code, 302)
        self.assertEqual(self.proposals().count(), 1)

    def test_its_approval_names_each_commit_its_apply_brings_and_one_landing_since_ends_it(self):
        from ..approval_review import preview

        declare("example-box", "machine", {"name": APP, "addresses": ["192.0.2.5"]})
        last_pull("app")
        on_branch("1" * 40)
        with transaction.atomic():
            payload = {"address": f"{APP}:app", "check": "not-root"}
            key = "example-propose-agent"
            asked = enveloped(run_capability(FIX, payload, principal=AGENT, idempotency_key=key))
            self.assertEqual(asked["status"], "awaiting_approval", asked)
            shown = preview(ApprovalRequest.objects.get())
            self.assertIn(("Applies", "1 commit"), [(fact.label, fact.said.text) for fact in shown.facts])
            self.assertTrue(shown.rows)
            transaction.set_rollback(True)

        self.propose()
        self.opened()
        on_branch("2" * 40, "1" * 40)
        self.read(PASSED)

        self.assertFalse(self.merges().exists())
        self.assertIn("commits its approval did not name", self.proposals().get().result[THEN][REFUSED])

    def test_one_press_merges_and_applies_the_commit_hq_made_once_its_checks_pass(self):
        self.propose()
        self.opened()
        self.read(check_runs(scan=""))

        # Its checks running, the press stands as its approval and nothing merges yet.
        self.assertFalse(self.merges().exists())
        self.assertEqual(self.step("Approve").standing.label, "Approved")

        self.read(PASSED)

        merge = self.settle()
        self.assertEqual(merge.input["head_sha"], COMMITTED)
        self.worked(stated=receipt())
        (run,) = self.applies()
        self.assertEqual((run.state, run.input["parameters"]), (OperationRequest.State.SUCCEEDED, {"revision": MERGED}))
        # One press is one row, from the proposal to the apply and its deployment.
        self.assertEqual([each.spec.name for each in instances().values()], ["app_update"])
        # Every step is the person's who pressed Fix.
        self.assertEqual({each.requested_actor for each in OperationRequest.objects.all()}, {PERSON.actor})

    def test_a_fix_waiting_for_its_checks_is_under_way_until_its_merge_a_refusal_or_its_cancel(self):
        def closed():
            github(compose=["compose/app/compose.yaml"], updater=UPDATER)
            fixes_due()

        def moved():
            self.read(PASSED, head="a" * 40)
            opened = pull(moves=()) | {"branch": PROPOSED, "head": "a" * 40, "check_runs": PASSED}
            github(compose=["compose/app/compose.yaml"], updater=UPDATER, pull_requests=[opened])
            self.read(PASSED, head="a" * 40)

        def cancelled():
            sent = {"operation_id": str(self.proposals().get().pk)}
            self.assertTrue(
                enveloped(run_capability(CANCEL, sent, principal=PERSON, idempotency_key="example-cancel"))["ok"]
            )
            self.read(PASSED)

        for ends in (closed, moved, cancelled):
            with self.subTest(ends.__name__), transaction.atomic():
                self.propose()
                self.opened()
                self.read(check_runs(scan=""))
                self.assertTrue(call_work(self.proposals().get()).standing.live)
                ends()
                work = call_work(self.proposals().get())
                self.assertEqual((work.standing.state, work.cancelled), ("failed", ends is cancelled), work.said)
                self.assertFalse(self.merges().exists())
                transaction.set_rollback(True)

    def test_a_finding_is_the_row_of_the_fix_pressed_on_it(self):
        self.arrange(privileged=True)
        self.assertTrue(self.propose(check="not-privileged")["ok"])

        (row,) = [item for item in readable_queue(PERSON) if item["instance"] or "app:" in item["title"]]
        self.assertIn("Runs privileged", row["title"])
        self.assertTrue(row["asked_by"] and row["under_way"])
        self.assertFalse([press for press in decision(row)["actions"] if press.capability])

    def test_what_ends_the_press_merges_nothing_then_or_later_and_its_step_says_why(self):
        def failing():
            self.read(check_runs(scan="failure"))

        def may_no_longer_run_its_playbook():
            assign(get_user_model().objects.get(username=PERSON.actor), Role.VIEWER)
            self.read(PASSED)

        def another_commit():
            self.read(PASSED, head="d" * 40)

        def another_file():
            (committed,) = pull()["files"]
            self.read(PASSED, files=[committed, committed | {"path": "compose/app/.env"}], changed_files=2)

        def restored_from_a_backup():
            restore.settle()
            self.read(PASSED)

        for ended, step, said in (
            (failing, "Checks", "scan"),
            (restored_from_a_backup, "Approve", restore.RESTORED),
            (may_no_longer_run_its_playbook, "Approve", ""),
            (another_commit, "Approve", "Its branch has a commit HQ did not make"),
            (another_file, "Approve", ""),
        ):
            with self.subTest(ended.__name__), transaction.atomic():
                self.propose()
                self.opened()
                ended()

                self.assertFalse(self.merges().exists())
                self.assertEqual(self.step("Approve").standing.state, "failed")
                self.assertEqual(self.step(step).standing.state, "failed")
                self.assertIn(said, self.step(step).line)
                if ended is failing:
                    # A later pass is not what the press approved.
                    self.read(PASSED)
                    self.assertFalse(self.merges().exists())
                transaction.set_rollback(True)
