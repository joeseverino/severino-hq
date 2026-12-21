"""One press of Fix on a container proposes its hardening change as a pull
request HQ commits, then merges and applies it once its checks pass, as an
approved app update is (``test_app_update_approval``)."""

from django.test import TestCase, override_settings
from django.urls import reverse

from hq.domains.control_plane.models import ManagedResource, OperationRequest

from ..capabilities import run_capability
from ..controller import ControllerReport, claim_next_operation, report_operation
from ..dashboard import readable_queue
from ..decisions import decision
from ..instances import instances
from ..machines import Machine
from . import test_app_update_approval as approval
from .procedures import Supply
from .test_app_update_approval import AGENT, APP, CONTROLLER, MERGED, PERSON, applies, receipt
from .test_app_updates import UPDATER, arranged, pull
from .test_github_estate import store

# The branch HQ proposes the app's not-root fix from, and the commit it makes there.
PROPOSED = "hq/harden/app-app-not-root"
COMMITTED = "e" * 40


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

    def container_page(self):
        """The app's container page, its record as the sweep adopted it."""

        from hq.platform.core.testing import operator

        if "_auth_user_id" not in self.client.session:
            operator(self.client)
        record = ManagedResource.objects.get(kind="portainer.container", spec__name="app")
        return self.client.get(reverse("control_plane:detail", args=[record.key]))

    def setUp(self):
        from hq.platform.core.testing import managing_everything, operator

        managing_everything()
        operator(username=PERSON.actor)
        self.arrange()
        self.supply = Supply(self, applies())
        self.supply.machines = (*self.supply.machines, Machine(APP))

    def arrange(self, *pulls, compose=("compose/app/compose.yaml",), **fields):
        """The app's container run as root, its Compose file in a repository HQ reads, and ``pulls`` open."""

        from .test_container_standard import KEPT, runtime
        from .test_containers import inventory

        arranged()
        inventory("portainer.runtime", [runtime("app", service="app", **{**KEPT, "user": "", **fields})])
        store(compose=list(compose), updater=UPDATER, pull_requests=list(pulls))

    def propose(self, key="example-propose-1", principal=PERSON, check="not-root"):
        payload = {"address": f"{APP}:app", "check": check}
        return run_capability("container.hardening.apply", payload, principal=principal, idempotency_key=key).answer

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

        from hq.domains.control_plane.observations.github import PULL_REQUEST_KIND

        from ..report_testing import bridged
        from .inventory_records import a_sweep

        opened = pull(moves=()) | {"branch": PROPOSED, "head": head, "checks": checks} | fields
        bridged(
            "inventory",
            a_sweep(**{PULL_REQUEST_KIND: [{"connection_ref": "github", "repository": "example/alpha", **opened}]}),
        )

    def step(self, title):
        from ..app_updates import app_updates, update_state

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
        # A second press, the browser's included, is the same proposal.
        from hq.platform.core.testing import operator

        operator(self.client)
        url = reverse("control_plane:container_fix", kwargs={"address": f"{APP}:app", "check": "not-root"})
        self.assertEqual(self.client.post(url, {"__retry_key": "example-press"}).status_code, 302)
        self.assertEqual(self.proposals().count(), 1)
        # An agent's press waits for a person.
        held = self.propose(key="example-propose-agent", principal=AGENT)
        self.assertEqual(held.get("status"), "awaiting_approval", held)

    def test_a_check_it_meets_or_whose_compose_file_no_repository_holds_is_refused(self):
        self.arrange(user="1000:1000")
        self.assertFalse(self.propose()["ok"])
        self.arrange(compose=())
        self.assertFalse(self.propose(key="example-propose-2")["ok"])
        self.assertFalse(self.proposals().exists())

    # A site host, so the apply asks GitHub for its deployment as well.
    @override_settings(SEVERINO_SITE_HOST="hq.example.com")
    def test_one_press_merges_and_applies_the_commit_hq_made_once_its_checks_pass(self):
        self.propose()
        self.opened()
        self.read({"state": "pending", "total": 1, "failing": [], "running": 1})

        # Its checks running, the press stands as its approval and nothing merges yet.
        self.assertFalse(self.merges().exists())
        self.assertEqual(self.step("Approve").standing.label, "Approved")

        self.read({"state": "success", "total": 1, "failing": [], "running": 0})

        merge = self.settle()
        self.assertEqual(merge.input["head_sha"], COMMITTED)
        self.worked(stated=receipt())
        (run,) = self.applies()
        self.assertEqual((run.state, run.input["parameters"]), (OperationRequest.State.SUCCEEDED, {"revision": MERGED}))
        # One press is one row, from the proposal to the apply and its deployment.
        self.assertEqual([each.spec.name for each in instances().values()], ["app_update"])
        # Every step is the person's who pressed Fix.
        self.assertEqual({each.requested_actor for each in OperationRequest.objects.all()}, {PERSON.actor})

    def test_a_finding_is_the_row_of_the_fix_pressed_on_it(self):
        self.arrange(privileged=True)
        self.assertTrue(self.propose(check="not-privileged")["ok"])

        (row,) = [item for item in readable_queue(PERSON) if item["instance"] or "app:" in item["label"]]
        self.assertIn("Runs privileged", row["label"])
        self.assertTrue(row["asked_by"] and row["under_way"])
        self.assertFalse([press for press in decision(row)["actions"] if press.capability])

    def test_a_failing_check_ends_the_press_and_a_later_pass_merges_nothing(self):
        self.propose()
        self.opened()
        self.read({"state": "failure", "total": 1, "failing": ["scan"], "running": 0})

        self.assertFalse(self.merges().exists())
        self.assertEqual(self.step("Checks").standing.state, "failed")
        self.assertEqual(self.step("Approve").standing.state, "failed")
        self.assertContains(self.container_page(), "Failed at scan")

        self.read({"state": "success", "total": 1, "failing": [], "running": 0})

        self.assertFalse(self.merges().exists())

    def test_a_person_who_may_no_longer_run_its_playbook_has_nothing_merged(self):
        from django.contrib.auth import get_user_model

        from ..roles import Role, assign

        self.propose()
        self.opened()
        assign(get_user_model().objects.get(username=PERSON.actor), Role.VIEWER)

        self.read({"state": "success", "total": 1, "failing": [], "running": 0})

        self.assertFalse(self.merges().exists())
        self.assertEqual(self.step("Approve").standing.state, "failed")

    def test_a_commit_hq_did_not_make_merges_nothing_and_its_row_says_why(self):
        moved = "Its branch has a commit HQ did not make"
        self.propose()
        self.opened()

        self.read({"state": "success", "total": 1, "failing": [], "running": 0}, head="d" * 40)

        self.assertFalse(self.merges().exists())
        approve = self.step("Approve")
        self.assertEqual(approve.standing.state, "failed")
        self.assertIn(moved, approve.line)
        from hq.platform.core.testing import operator

        # Its row, among its machine's containers' findings.
        operator(self.client)
        self.assertContains(self.client.get(reverse("control_plane:machine", kwargs={"name": APP})), moved)

    def test_a_pull_request_that_changes_more_than_the_one_file_hq_committed_merges_nothing(self):
        self.propose()
        self.opened()
        (committed,) = pull()["files"]
        beside = committed | {"path": "compose/app/.env"}

        self.read(
            {"state": "success", "total": 1, "failing": [], "running": 0}, files=[committed, beside], changed_files=2
        )

        self.assertFalse(self.merges().exists())
        self.assertEqual(self.step("Approve").standing.state, "failed")
