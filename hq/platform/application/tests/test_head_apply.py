"""A playbook that previews each head is previewed by HQ in check mode at a
new head of its branch, once; its way waits on a person only while that
preview says a task would change; and applying the preview runs the same
playbook at the same revision, acting, once."""

from unittest import mock

from django.test import TestCase
from pydantic import ValidationError

from hq.domains.control_plane.models import OperationRequest
from hq.platform.core import bindings
from hq.platform.core.testing import run_ended

from ..capabilities import run_capability
from ..controller import claim_next_operation
from ..security import internal_principal
from .procedures import APP, NEXT_REVISION, Supply, manifest
from .test_app_update_approval import PERSON, WORKER, Revision

APPLY = "automation.run.apply"
PLAYBOOK = "example.host_apply"
HEAD = "a" * 40


class WithMount(Revision):
    mount: str


def previews(**fields):
    return manifest(**{"id": PLAYBOOK, "input_type": Revision, "hosts": (APP,), "previews_head": True, **fields})


def recap(changed):
    return {
        "readings": {APP: {"host.recap": [{"host": APP, "ok": 9, "changed": changed, "unreachable": 0, "failed": 0}]}}
    }


class HeadApplyTests(TestCase):
    def setUp(self):
        from hq.platform.core.testing import managing_everything

        managing_everything()
        self.supply = Supply(self, previews())
        patcher = mock.patch("hq.platform.application.automation_sources.source_head", return_value=HEAD)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.scanned()

    def scanned(self):
        """The worker's scan of the head, which a preview waits for."""

        from ..automation_sources import SCAN, propose, queue_scan

        hq = internal_principal("controller")
        with bindings.audit_operation(operation=SCAN, principal=hq):
            scan = queue_scan(principal=hq, once=HEAD)
        catalog = {
            "repository": "example/automation",
            "branch": "main",
            "revision": HEAD,
            "verification": {"verified": True, "reason": "valid", "author": "example-author"},
            "procedures": [],
            "files": [{"path": "playbooks/host.yml", "object": "1" * 40}],
            "unpinned": [],
            "reaches": [],
        }
        propose(scan, catalog)

    def runs(self, **filters):
        return OperationRequest.objects.filter(action=OperationRequest.Action.RUN, **filters).order_by("created_at")

    def swept(self):
        from ..automation_sources import PREVIEW_HEAD, preview_heads

        hq = internal_principal("controller")
        with bindings.audit_operation(operation=PREVIEW_HEAD, principal=hq):
            preview_heads(principal=hq)

    def worked(self, *, stated, success=True):
        claimed = claim_next_operation(WORKER, capabilities=(("automation.operation", "run"),))
        ending = {} if success else {"ending": "task_failed", "task": "Start the unit", "host": APP}
        run_ended(claimed["operation"]["id"], WORKER, stated=stated, **ending)
        return OperationRequest.objects.get(pk=claimed["operation"]["id"])

    def way(self):
        from ..automation_runs import resource_key
        from ..automation_sources import HEAD as WAY

        return WAY.read(resource_key(PLAYBOOK))

    def apply(self, preview, key="example-apply"):
        return run_capability(APPLY, {"operation_id": str(preview.pk)}, principal=PERSON, idempotency_key=key).answer

    def test_only_a_change_for_named_hosts_whose_one_required_input_is_its_revision_previews_each_head(self):
        for refused in ({"effect": "read"}, {"hosts": ()}, {"input_type": WithMount}):
            with self.subTest(refused=sorted(refused)), self.assertRaises(ValidationError):
                previews(**refused)

    def test_a_new_head_is_previewed_once_and_waits_on_a_person_while_a_task_would_change(self):
        self.swept()
        self.swept()

        preview = self.runs().get()
        self.assertEqual(
            (preview.input["check"], preview.input["parameters"], preview.input["hosts"]),
            (True, {"revision": HEAD}, [APP]),
        )
        self.worked(stated=recap(2))
        way = self.way()
        self.assertEqual((way.at.title, way.next.title), ("Approve", "Approve"))
        self.assertIn(str(preview.pk), way.next.standing.url)

    def test_a_preview_asked_again_at_the_head_replaces_the_one_that_failed(self):
        from ..automation_runs import capability_name

        self.swept()
        self.worked(stated=recap(1), success=False)
        asked = {"hosts": [APP], "parameters": {"revision": HEAD}, "check": True}
        answer = run_capability(capability_name(PLAYBOOK), asked, principal=PERSON, idempotency_key="again").answer
        self.assertTrue(answer["ok"], answer)
        again = self.worked(stated=recap(1))

        way = self.way()
        self.assertEqual((way.at.title, way.next.title), ("Approve", "Approve"))
        self.assertIn(str(again.pk), way.next.standing.url)

    def test_a_preview_with_nothing_to_change_asks_nothing_of_anyone(self):
        self.swept()
        self.worked(stated=recap(0))

        way = self.way()
        self.assertEqual((way.at, way.next), (None, None))

    def test_applying_a_passed_preview_runs_it_acting_at_the_same_revision_once(self):
        self.swept()
        preview = self.worked(stated=recap(1))

        self.apply(preview)
        self.apply(preview, key="example-apply-again")

        applied = self.runs().exclude(input__has_key="check").get()
        self.assertEqual((applied.input["parameters"], applied.input["hosts"]), ({"revision": HEAD}, [APP]))
        self.assertEqual(self.way().at.title, "Apply")

    def test_a_preview_that_failed_is_not_applied(self):
        self.swept()
        preview = self.worked(stated=recap(1), success=False)

        answer = self.apply(preview)

        self.assertFalse(answer["ok"])
        self.assertFalse(self.runs().exclude(input__has_key="check").exists())

    def test_a_preview_of_a_playbook_adopted_anew_since_offers_no_apply_and_is_never_applied(self):
        from hq.domains.jobs.models import JobState

        from ..automation_runs import apply_action

        self.swept()
        preview = self.worked(stated=recap(1))
        self.supply(previews(revision=NEXT_REVISION))

        run = {"id": str(preview.pk), "check": True, "state": JobState.SUCCEEDED, "effect": "infrastructure_change"}
        refused = apply_action(run).refusal
        answer = self.apply(preview)

        self.assertTrue(refused)
        self.assertEqual((answer["ok"], answer["error"]["message"]), (False, refused))
        self.assertFalse(self.runs().exclude(input__has_key="check").exists())
        self.assertEqual(self.way().at.title, "Preview")

    def test_an_approved_apply_stands_on_its_way_alone_and_raises_no_second_card(self):
        from django.contrib.auth import get_user_model

        from hq.domains.control_plane.models import ApprovalRequest
        from hq.platform.core.models import AgentIdentity

        from ..approvals import ApproveCommand, approve
        from ..attention import APPROVED, waiting_for_approval
        from ..security import web_principal
        from .test_app_update_approval import AGENT

        self.swept()
        preview = self.worked(stated=recap(1))
        AgentIdentity.objects.create(
            client_id=AGENT.actor, interfaces=["mcp"], granted=["read", "manage_infrastructure"]
        )
        held_answer = run_capability(APPLY, {"operation_id": str(preview.pk)}, principal=AGENT, idempotency_key="ask")
        self.assertEqual(held_answer.answer.get("status"), "awaiting_approval", held_answer.answer)
        held = ApprovalRequest.objects.get()
        approver, _ = get_user_model().objects.get_or_create(username="example-approver")
        approve(ApproveCommand(str(held.pk)), principal=web_principal(approver))

        applied = self.runs().exclude(input__has_key="check").get()
        self.assertEqual(applied.approval, held)
        self.assertEqual(self.way().at.title, "Apply")
        self.assertEqual(APPROVED.now(), {})
        self.assertEqual([item for item in waiting_for_approval() if item.subject == str(held.pk)], [])
