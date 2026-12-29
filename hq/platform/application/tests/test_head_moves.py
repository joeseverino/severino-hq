"""A new head runs nothing by itself unless a person who may run its playbook
merged every change since the last run started: anything else waits for one
person's Preview, and a head still being read waits for that alone."""

from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

from django.utils import timezone

from hq.domains.control_plane.models import ApprovalRequest, ManagedResource, OperationRequest
from hq.platform.core import bindings
from hq.platform.core.models import PersonRole
from hq.platform.core.testing import claimed

from ..capabilities import enveloped, run_capability
from ..head_moves import PREVIEW
from ..head_moves_testing import branch_read, github_account_of, move, ran_at
from ..inbound_testing import told
from .procedures import APP, SOURCE
from .test_app_update_approval import AGENT, PERSON
from .test_head_apply import HEAD, PLAYBOOK, ROOT, HeadTestCase

BETWEEN, APPS_OWN = "b" * 40, "41898282"
UNREAD = "HQ has not read every merge since its last run"
NOBODY, BY_THE_APP = "No person in HQ decided this merge", ("Merged by", "@example-app[bot]")


class HeadMovesTests(HeadTestCase):
    def previewed(self):
        self.swept()
        return self.runs().exists()

    def raised(self):
        """The rule of the finding the playbook's way raises now, None for none."""

        from ..automation_heads import HEAD as WAY

        ((key, way),) = ((key, each) for key, each in WAY.now().items() if each.manifest)
        lines = WAY.raised(key, way)
        return lines.finds.rule if lines is not None else None

    def assert_waits(self, said, by=("HQ has not read", "every merge since its last run")):
        """HQ previews nothing, and the head's one step is the person's, who reads who moved the branch."""

        from ..automation_heads import HEAD as WAY

        self.assertFalse(self.previewed())
        way = self.way()
        self.assertEqual((way.at.title, way.yours.title, way.at.standing.note), (*("Preview approval",) * 2, said))
        self.assertEqual(self.raised(), "head-preview-waits")
        (subject,) = (each for each in WAY.now().values() if each.manifest)
        (weighed,) = WAY.carried_now(subject).weighed
        self.assertEqual((weighed.label, weighed.said), by)
        # Its page says why as well as its finding does.
        self.assertIn(said, (weighed.because, f"{weighed.label} {weighed.said}"))

    def assert_unread(self):
        """HQ previews nothing yet, and nothing of it is anyone's."""

        self.assertFalse(self.previewed())
        self.assertEqual(self.way().at.title, "Preview")
        self.assertIsNone(self.raised())

    def work_of_hqs(self, action, asked, status=None, **said):
        """HQ's own work ``asked`` for, which said ``status`` of what it landed."""

        with bindings.audit_operation(operation=f"example.{action}", principal=asked):
            return OperationRequest.objects.create(
                resource=ManagedResource.objects.first(),
                action=action,
                idempotency_key=str(uuid4()),
                requested_actor=asked.actor,
                requested_interface=asked.interface,
                approval_id=asked.approval or None,
                result={"status": status},
                **said or {"state": OperationRequest.State.SUCCEEDED, "completed_at": timezone.now()},
            )

    def told(self, **read):
        """A push of the head told of since the branch was read at the last run's commit."""

        branch_read(SOURCE, ROOT, [], **read)
        told(SOURCE, "push", HEAD, {"ref": "refs/heads/main", "default_branch": "main"})

    def test_a_merge_by_a_person_who_may_run_the_playbook_is_previewed(self):
        self.landed(move(BETWEEN, HEAD), move(ROOT, BETWEEN))
        self.assertTrue(self.previewed())

    def test_every_move_since_the_last_run_counts_and_none_before_it(self):
        self.landed(move(BETWEEN, HEAD), move(ROOT, BETWEEN, account=APPS_OWN))
        self.assert_waits(NOBODY, BY_THE_APP)

        ran_at(PLAYBOOK, BETWEEN)
        self.assertTrue(self.previewed())

    def test_a_run_that_never_started_vouches_for_nothing(self):
        self.landed(move(BETWEEN, HEAD), move(ROOT, BETWEEN, account=APPS_OWN))
        ran_at(PLAYBOOK, BETWEEN, state=OperationRequest.State.CANCELLED, claimed_at=None)
        self.assert_waits(NOBODY, BY_THE_APP)

    def test_a_move_that_is_no_merge_waits_whoever_made_it(self):
        for how, said, by in (
            ("push", "Pushed without a pull request", "Pushed by"),
            ("force_push", "Pushed without a pull request", "Pushed by"),
            ("merge_queue_merge", "Merged by GitHub's merge queue", "Merged by"),
            ("branch_creation", "No pull request merged it", "Moved by"),
        ):
            with self.subTest(how):
                self.landed(move(ROOT, HEAD, how=how))
                self.assert_waits(said, (by, "@example-person"))

    def test_a_list_that_does_not_reach_the_last_run_waits(self):
        lists = {
            "it was refused": None,
            "it ends first": [move(BETWEEN, HEAD)],
            "it has a gap": [move(BETWEEN, HEAD), move(ROOT, "c" * 40)],
            "it goes round": [move(BETWEEN, HEAD), move(HEAD, BETWEEN), move(BETWEEN, HEAD)],
            "the merge is not there yet": [move(ROOT, BETWEEN)],
        }
        for why, moves in lists.items():
            with self.subTest(why):
                branch_read(SOURCE, HEAD, moves)
                self.assert_waits(UNREAD)

    def test_a_playbook_that_never_ran_waits(self):
        OperationRequest.objects.filter(input__parameters__revision=ROOT).delete()
        self.assert_waits("This playbook has not run before", ("This playbook", "has not run before"))

    def test_a_person_who_may_not_run_it_now_vouches_for_nothing(self):
        def a_viewer():
            PersonRole.objects.update(role="viewer")

        def inactive():
            type(self.person).objects.update(is_active=False)

        def disconnected():
            self.person.linked_accounts.all().delete()

        barred = f"{self.person.get_username()} may not run this playbook"
        unknown = "No one in HQ has connected @example-person on the Connection page"
        for lost, said in ((a_viewer, barred), (inactive, barred), (disconnected, unknown)):
            with self.subTest(lost.__name__):
                self.person.linked_accounts.all().delete()
                github_account_of(self.person)
                PersonRole.objects.update(role="operator")
                type(self.person).objects.update(is_active=True)
                lost()
                self.assert_waits(said, ("Merged by", "@example-person"))

    def test_a_head_an_event_told_of_is_unread_until_its_read_which_previews_it(self):
        self.told()
        self.assert_unread()

        self.landed(move(ROOT, HEAD))
        self.assertTrue(self.previewed())

    def test_a_head_told_of_whose_read_failed_waits(self):
        self.told(reachable=False)
        self.assert_waits(UNREAD)

    def test_hqs_own_merge_is_vouched_for_by_the_person_who_decided_it(self):
        """HQ's App merges what a person with no GitHub account decides, and puts back what a server refuses."""

        action, landed = OperationRequest.Action, {"at": "", "number": 1, "url": "", "commit": HEAD}
        self.landed(move(ROOT, HEAD, account=APPS_OWN))
        held = ApprovalRequest.objects.create(
            capability="example.save",
            payload={},
            content_fingerprint="0" * 64,
            requested_actor=AGENT.actor,
            requested_interface=AGENT.interface,
            expires_at=timezone.now() + timedelta(days=1),
        )
        approved = replace(AGENT, approval=str(held.pk), approved_by=PERSON.actor)
        for work, asked, status in (
            (action.MERGE, PERSON, {"merge_sha": HEAD}),
            (action.SAVE, approved, {"merged": landed}),
            (action.PUBLISH, PERSON, {"put_back": landed}),
        ):
            with self.subTest(work):
                self.assert_waits(NOBODY, BY_THE_APP)
                self.work_of_hqs(work, asked, status)
                self.assertTrue(self.previewed())
                self.runs().delete()
                OperationRequest.objects.filter(action=work).delete()

    def test_hqs_merge_no_person_decided_waits(self):
        self.landed(move(ROOT, HEAD, account=APPS_OWN))
        self.work_of_hqs(OperationRequest.Action.MERGE, AGENT, {"merge_sha": HEAD})
        self.assert_waits(NOBODY, BY_THE_APP)

    def test_a_merge_hq_is_still_at_is_unread(self):
        self.landed(move(ROOT, HEAD, account=APPS_OWN))
        self.work_of_hqs(OperationRequest.Action.MERGE, PERSON, **claimed())
        self.assert_unread()

    def test_only_a_persons_press_previews_a_head_that_waits(self):
        """The one way in is the queue itself, so an agent's own run of the playbook there is held to it too."""

        from ..automation_runs import capability_name, queue_own
        from ..automation_verdict import manifest_of
        from ..head_moves import vouch
        from ..record_errors import PolicyError

        self.landed(move(ROOT, HEAD, account=APPS_OWN))
        manifest = manifest_of({"operation": PLAYBOOK})
        with self.assertRaises(PolicyError):
            vouch(manifest, HEAD, AGENT)
        bound = {"operation": PLAYBOOK, "revision": manifest.revision, "parameters": {"revision": HEAD}, "hosts": [APP]}
        self.assertIn("waits for an operator", queue_own(manifest, bound, principal=AGENT, once="example"))
        asked = {"operation": PLAYBOOK, "revision": HEAD}
        for command, given in (
            (PREVIEW, asked),
            (capability_name(PLAYBOOK), {"hosts": [APP], "parameters": {"revision": HEAD}, "check": True}),
        ):
            held = enveloped(run_capability(command, given, principal=AGENT, idempotency_key=f"example-{len(command)}"))
            self.assertEqual(held.get("status"), "awaiting_approval", held)
        self.assertFalse(self.runs().exists())

        pressed = enveloped(run_capability(PREVIEW, asked, principal=PERSON, idempotency_key="example-press"))
        self.assertTrue(pressed["ok"], pressed)
        self.assertEqual(self.runs().get().input["check"], True)
        self.assertEqual(self.way().at.title, "Preview")
        again = enveloped(run_capability(PREVIEW, asked, principal=PERSON, idempotency_key="example-again"))
        self.assertFalse(again["ok"], again)

    def test_a_head_is_compared_with_what_ran_until_it_is_previewed_then_with_what_was_applied(self):
        """An earlier head that was previewed and never applied is part of what an apply brings."""

        from ..automation_heads import HEAD as WAY

        page = "https://git.example.com/example/playbooks"

        def compared():
            (way,) = (each for each in WAY.now().values() if each.manifest)
            (shown,) = (each for each in WAY.carried_now(way).weighed if each.label == "Commits")
            return shown.each[0].url

        ran_at(PLAYBOOK, ROOT, hosts=[APP])
        ran_at(PLAYBOOK, BETWEEN, hosts=[APP], check=True)
        self.landed(move(BETWEEN, HEAD, account=APPS_OWN), url=page)
        self.assertEqual(compared(), f"{page}/compare/{BETWEEN}...{HEAD}")

        self.landed(move(BETWEEN, HEAD), url=page)
        self.assertTrue(self.previewed())
        self.assertEqual(compared(), f"{page}/compare/{ROOT}...{HEAD}")

    def test_the_head_before_it_ends_as_a_newer_one_waits(self):
        from hq.domains.control_plane.models import WorkflowInstance

        self.swept()
        older = self.runs().get().instance
        newer = "e" * 40
        branch_read(SOURCE, newer, [move(HEAD, newer, account=APPS_OWN), move(ROOT, HEAD)])
        self.scanned(newer, [{"path": self.supply.procedures[0].playbook, "object": newer}])
        self.swept()

        self.assertEqual(WorkflowInstance.objects.get(pk=older.pk).ended_as, "superseded")
        self.assertEqual(self.way().at.title, "Preview approval")
