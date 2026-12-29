"""A playbook that previews each head is previewed by HQ in check mode at a
new head of its branch, once; its way waits on a person only while that
preview says a task would change; and applying the preview runs the same
playbook at the same revision, acting, once."""

from dataclasses import replace

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import OperationRequest
from hq.platform.core import bindings
from hq.platform.core.testing import run_ended

from ..capabilities import enveloped, run_capability
from ..controller import claim_next_operation
from ..head_moves import PREVIEW
from ..head_moves_testing import branch_read, github_account_of, move, ran_at
from ..run_cancel import cancel_run
from ..security import Capability, internal_principal, web_principal
from .procedures import APP, AT_REVISION, SOURCE, Supply, catalog, manifest, reported
from .test_app_update_approval import AGENT, PERSON, WORKER

APPLY = "automation.run.apply"
PLAYBOOK = "example.host_apply"
HEAD, ROOT = "a" * 40, "0" * 40


def previews(**fields):
    return manifest(**{"id": PLAYBOOK, "inputs": AT_REVISION, "hosts": (APP,), "previews_head": True, **fields})


def recap(changed):
    return {
        "readings": {APP: {"host.recap": [{"host": APP, "ok": 9, "changed": changed, "unreachable": 0, "failed": 0}]}}
    }


class HeadTestCase(TestCase):
    def setUp(self):
        from hq.platform.core.testing import managing_everything, operator

        managing_everything()
        self.person = operator(username=PERSON.actor)
        self.supply = Supply(self, previews())
        github_account_of(self.person)
        ran_at(PLAYBOOK, ROOT)
        self.landed(move(ROOT, HEAD))
        self.scanned()

    def landed(self, *moves, **read):
        """The playbooks' repository read at its head, each of ``moves`` made since the run at ``ROOT``, newest first."""

        branch_read(SOURCE, HEAD, list(moves), **read)

    def scanned(self, head=HEAD, files=()):
        """The worker's scan of the head, which a preview waits for."""

        from ..automation_sources import SCAN, propose, queue_scan

        hq = internal_principal("controller")
        with bindings.audit_operation(operation=SCAN, principal=hq):
            scan = queue_scan(principal=hq, once=head)
        propose(scan, catalog(*map(reported, self.supply.procedures), revision=head, files=files))
        OperationRequest.objects.filter(pk=scan.pk).update(state="succeeded", completed_at=timezone.now())

    def runs(self, **filters):
        at_head = OperationRequest.objects.filter(input__parameters__revision=HEAD, **filters)
        return at_head.filter(action=OperationRequest.Action.RUN).order_by("created_at")

    def swept(self):
        from ..automation_heads import preview_heads

        preview_heads()

    def worked(self, *, stated, success=True):
        claimed = claim_next_operation(WORKER, capabilities=(("automation.operation", "run"),))
        ending = {} if success else {"ending": "task_failed", "task": "Start the unit", "host": APP}
        run_ended(claimed["operation"]["id"], WORKER, stated=stated, **ending)
        return OperationRequest.objects.get(pk=claimed["operation"]["id"])

    def way(self):
        from ..automation_heads import HEAD as WAY
        from ..automation_runs import resource_key

        key, way = WAY.subject_of(resource_key(PLAYBOOK))
        return WAY.of(way, key)

    def apply(self, preview, key="example-apply"):
        return enveloped(
            run_capability(APPLY, {"operation_id": str(preview.pk)}, principal=PERSON, idempotency_key=key)
        )


class HeadApplyTests(HeadTestCase):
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
        self.assertEqual((way.at.title, way.next.title), ("Apply approval", "Apply approval"))
        self.assertIn(str(preview.pk), way.next.standing.url)

    def test_a_preview_asked_again_at_the_head_replaces_the_one_that_failed(self):
        self.swept()
        self.worked(stated=recap(1), success=False)
        self.assertEqual(self.way().yours.title, "Preview")
        asked = {"operation": PLAYBOOK, "revision": HEAD}
        for key, taken in (("again", True), ("once more", False)):
            answer = enveloped(run_capability(PREVIEW, asked, principal=PERSON, idempotency_key=key))
            self.assertEqual(answer["ok"], taken, answer)
        again = self.worked(stated=recap(1))

        way = self.way()
        self.assertEqual((way.at.title, way.next.title), ("Apply approval", "Apply approval"))
        self.assertIn(str(again.pk), way.next.standing.url)

    def test_applying_a_passed_preview_runs_it_acting_at_the_same_revision_once_unless_that_run_ended_badly(self):
        from ..automation_heads import again as run_again

        self.swept()
        preview = self.worked(stated=recap(1))

        self.apply(preview)
        self.assertFalse(self.apply(preview, key="example-apply-again")["ok"], "its head is applied once")

        applied = self.runs().exclude(input__has_key="check").get()
        self.assertEqual((applied.input["parameters"], applied.input["hosts"]), ({"revision": HEAD}, [APP]))
        self.assertEqual(self.way().at.title, "Apply")

        # Cancelled while it waited, it changed nothing, so the preview waits on a person again.
        cancel_run(None, principal=web_principal(self.person), current=applied)
        self.assertEqual(self.way().at.title, "Apply approval")
        again = self.apply(preview, key="example-apply-anew")
        self.assertTrue(again["queued"], again)
        self.assertNotEqual(again["operation"]["id"], str(applied.pk))
        self.assertEqual(self.way().at.title, "Apply")

        # Failed, its page and its step offer that same press once more, and it is refused while the second runs.
        failed = self.worked(stated=recap(1), success=False)
        self.assertEqual((self.way().at.title, self.way().yours.title), ("Apply", "Apply"))
        press = run_again(failed)
        self.assertEqual((press.capability, press.sends), (APPLY, {"operation_id": str(preview.pk)}))
        self.assertTrue(self.apply(preview, key="example-apply-once-more")["queued"])
        self.assertFalse(self.apply(preview, key="example-apply-twice")["ok"])
        self.assertIsNone(run_again(failed), "its head is on its way, so its run offers nothing that does less")

    def test_a_head_that_changes_hqs_playbooks_is_applied_only_by_one_who_may_adopt_them(self):
        from hq.domains.control_plane.models import ApprovalRequest
        from hq.domains.control_plane.playbook_models import SourceProposal

        moved = [{"path": self.supply.procedures[0].playbook, "object": HEAD}]
        SourceProposal.objects.update(files=moved)
        self.swept()
        preview = self.worked(stated=recap(1))
        asked = {"operation_id": str(preview.pk)}

        def press(capability, payload, principal, key):
            return enveloped(run_capability(capability, payload, principal=principal, idempotency_key=key))

        whole = web_principal(self.person)
        part = replace(whole, capabilities=whole.capabilities - {Capability.ADOPT_PLAYBOOKS})
        self.assertIn("adopt_playbooks", str(press(APPLY, asked, part, "example-press")["error"]))
        press(APPLY, asked, AGENT, "example-ask")
        held = {"approval_id": str(ApprovalRequest.objects.get().pk)}
        self.assertIn("adopt_playbooks", str(press("approval.approve", held, part, "example-approve")["error"]))
        self.assertFalse(self.runs().exclude(input__has_key="check").exists())

        self.assertTrue(press("approval.approve", held, whole, "example-approve-anew")["ok"])
        self.assertTrue(self.runs().exclude(input__has_key="check").exists())
