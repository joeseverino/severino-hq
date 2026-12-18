"""One approval of an app update merges its pull request at the head a person
reviewed, and then applies the merge's commit through the adopted playbook
that applies app updates, as that person, once. Each step that ends badly says so on the
update, and stops what comes after it."""

from types import SimpleNamespace
from typing import Annotated
from urllib.parse import quote

from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from pydantic import MISSING, Field

from hq.domains.control_plane.models import ApprovalRequest, CapabilityRule, ManagedResource, OperationRequest
from hq.platform.application.contracts import Closed
from hq.platform.core.testing import run_ended

from ..approvals import ApproveCommand, Settled, approve
from ..capabilities import run_capability
from ..controller import ControllerReport, claim_next_operation, report_operation
from ..machines import Machine
from ..resource_operations import serialize_operation
from ..security import Capability, PolicyDenied, Principal
from .procedures import APPROVER, Supply, manifest
from .test_app_updates import PINNED, RUNNING, UPDATER, arranged, moved, pull
from .test_github_estate import store

APPROVE = "app_update.approve"
# The machine the update's container runs on, which the playbook that applies it runs on.
APP = "example-box"
APPLY = "example.apps_apply"
APPLY_RUN = f"automation.{APPLY}.run"
CONTROLLER = "controller-example"
WORKER = "worker-example"
HEAD = "f" * 40
MERGED = "c" * 40
# A failed task's message as a playbook may write it, with the record it held.
STOPPED = "The host did not apply it: {'apps': [{'project': 'app', 'result': 'failed'}]}"
PERSON = Principal("example-operator", "web", frozenset({Capability.READ, Capability.MANAGE_INFRASTRUCTURE}))
AGENT = Principal("example-agent", "mcp", frozenset({Capability.READ, Capability.MANAGE_INFRASTRUCTURE}))
# The task an apply stops on when the host refuses the start, and what it says.
REFUSED_TASK = "Require sudo to let the deploy login start the pull unit"
REFUSED_SAID = "sudo does not let the deploy login start the pull unit."


class Revision(Closed):
    revision: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$", max_length=40)]


def applies(hosts=(APP,), **fields):
    return manifest(id=APPLY, input_type=Revision, hosts=hosts, fixes=("container-image-update",), **fields)


def receipt(revision=MERGED, *, last=MERGED, ok=True, apps=()):
    """What the applier states of the machine's last pull beside ``revision``,
    and each app it released when that pull was of it."""

    readings = {"apps.receipt": [{"revision": revision, "last_attempt": last, "ok": ok}]}
    return {"readings": {APP: {**readings, **({"apps.pull": list(apps)} if apps else {})}}}


def stopped(task=REFUSED_TASK, message=REFUSED_SAID):
    return [
        {
            "host": APP,
            "task": "Ask sudo whether the deploy login may start it",
            "outcome": "ok",
            "message": "",
            "warnings": [],
            "data": "",
        },
        {"host": APP, "task": task, "outcome": "failed", "message": message, "warnings": [], "data": ""},
    ]


class ApproveUpdateTests(TestCase):
    def setUp(self):
        from hq.platform.core.testing import managing_everything, operator

        managing_everything()
        operator(username=PERSON.actor)
        arranged(pull(moves=[moved()]))
        self.supply = Supply(self, applies())
        self.supply.machines = (*self.supply.machines, Machine(APP))

    def press(self, *, principal=PERSON, head=HEAD, key="example-approve-1"):
        payload = {"repository": "example/alpha", "number": 7, "head_sha": head}
        return run_capability(APPROVE, payload, principal=principal, idempotency_key=key).answer

    def merges(self):
        return OperationRequest.objects.filter(action=OperationRequest.Action.MERGE)

    def merge(self):
        return self.merges().get()

    def runs(self, **filters):
        return OperationRequest.objects.filter(action=OperationRequest.Action.RUN, **filters).order_by("created_at")

    def applies(self):
        return self.runs()

    def started(self):
        """The run the worker claims next, once its claim committed and what it asks as it starts ran."""

        with self.captureOnCommitCallbacks(execute=True):
            claimed = claim_next_operation(WORKER, capabilities=(("automation.operation", "run"),))
        return OperationRequest.objects.get(pk=claimed["operation"]["id"])

    def worked(self, *, success=True, events=(), stated=MISSING):
        """The worker's report of the run it claims next, and what its playbook
        ``stated``; one that failed names its failed task, as a worker does."""

        claimed = claim_next_operation(WORKER, capabilities=(("automation.operation", "run"),))
        failed = next((event for event in events if event["outcome"] == "failed"), {})
        ending = {} if success else {"ending": "task_failed", "task": failed["task"], "host": failed["host"]}
        run_ended(claimed["operation"]["id"], WORKER, events=events, stated=stated, **ending)
        return OperationRequest.objects.get(pk=claimed["operation"]["id"])

    def settle(self, *, success=True, status=None):
        claimed = claim_next_operation(CONTROLLER, capabilities=(("github.pull_request", "merge"),))["operation"]
        report_operation(
            claimed["id"],
            ControllerReport(
                success=success,
                observed_generation=self.merge().input["generation"],
                status={"merge_sha": MERGED} if status is None else status,
            ),
            controller_id=CONTROLLER,
        )
        return self.merge()

    def merged(self, **settled):
        """An approval whose merge settled."""

        self.press()
        return self.settle(**settled)

    def standing(self):
        """Where the update stands, as its card says it: the step its sequence
        is at, else its last, and whether HQ is moving it (``at_work``)."""

        from ..app_updates import app_updates, update_state

        (update,) = app_updates()
        state = update_state(update.containers[0])
        step = state.flow.at or state.flow.steps[-1]
        said = step.standing
        return SimpleNamespace(
            title=step.title,
            tone=said.tone,
            live=step.live,
            url=said.url,
            words=f"{step.title} {step.line}",
            taken=state.flow.at_work,
        )

    def container_page(self, name="app"):
        from hq.platform.core.testing import declare, operator

        operator(self.client)
        spec = {"host": "example-box", "name": name, "connection_ref": "example-portainer"}
        declare(f"example-box-{name}", "portainer.container", spec)
        return self.client.get(reverse("control_plane:detail", args=[f"example-box-{name}"]))

    def test_a_persons_press_merges_at_the_head_reviewed_before_anything_runs(self):
        answer = self.press()

        self.assertTrue(answer["ok"], answer)
        self.assertFalse(self.runs().exists())
        merge = self.merge()
        self.assertEqual(merge.resource.spec, {"repository": "example/alpha", "number": 7, "head_sha": HEAD})
        self.assertEqual(merge.input["then"]["operation"], APPLY)
        self.assertEqual(merge.input["then"]["hosts"], [APP])
        self.assertEqual(merge.requested_actor, PERSON.actor)
        self.assertEqual((self.standing().title, self.standing().live), ("Merge", True))

    def test_a_retried_press_merges_once(self):
        from ..resource_operations import follow

        self.assertTrue(self.press()["ok"])
        self.assertTrue(self.press()["ok"])
        # A second press, the person's or an agent's, while the first is under
        # way is refused with that work, which ends by itself: never a second
        # run, nor a request held for a person.
        for asker, key in ((PERSON, "example-approve-2"), (AGENT, "example-approve-agent")):
            again = self.press(principal=asker, key=key)
            self.assertFalse(again["ok"], again)
            self.assertEqual(again["error"]["details"]["holding"]["id"], str(self.merge().pk))
        self.assertFalse(ApprovalRequest.objects.exists())

        follow(self.settle())

        self.assertEqual(self.merges().count(), 1)
        self.assertEqual(self.runs().count(), 1)

    def test_a_persons_own_press_makes_an_agents_ask_of_it_stale(self):
        from ..approvals import outcome

        self.press(principal=AGENT)
        self.assertTrue(self.press()["ok"])

        held = ApprovalRequest.objects.get()
        self.assertEqual(held.state, ApprovalRequest.State.STALE)
        self.assertEqual(outcome(held)["error"]["code"], "stale")

    def test_an_agents_ask_of_an_update_since_closed_is_stale_without_a_press(self):
        from ..approvals import lapse_expired, outcome, pending

        self.press(principal=AGENT)
        store(compose=["compose/app/compose.yaml"], updater=UPDATER, pull_requests=[])

        self.assertEqual(pending(principal=PERSON, limit=None), ())
        lapse_expired()
        held = ApprovalRequest.objects.get()
        self.assertEqual((held.state, outcome(held)["error"]["code"]), (ApprovalRequest.State.STALE, "stale"))

    def test_the_container_page_draws_the_press_that_merges_the_update(self):
        page = self.container_page()
        approve = page.context["container"]["act"]

        self.assertFalse(approve.refusal, approve.refusal)
        # Beside it, what the press does.
        self.assertEqual(
            page.context["container"]["state"].approval.said, f"Merges #7 and applies its merge commit on {APP}."
        )
        self.assertContains(page, "/approve/?next=")
        # It names the update it is the press of, so a press of another, or of none, files nothing.
        instance = f"app_update:{page.context['container']['state'].identity}"
        forged = approve.url.replace(quote(instance), quote("app_update:example-other"))
        self.assertNotEqual(forged, approve.url)
        self.client.post(forged, {"__retry_key": "example-forged"})
        self.assertFalse(OperationRequest.objects.exists())
        self.assertEqual(self.client.post(approve.url, {"__retry_key": "example-press"}).status_code, 302)
        self.assertEqual(self.merge().input["head_sha"], HEAD)
        self.assertEqual([f"{each.sequence}:{each.key}" for each in self.merge().filings.all()], [instance])

    def test_an_agents_call_waits_for_a_person(self):
        answer = self.press(principal=AGENT)

        self.assertEqual(answer.get("status"), "awaiting_approval", answer)
        self.assertFalse(OperationRequest.objects.exists())
        # The person deciding sees each pin it moves as the release it names, and every file it changes a link away.
        from ..approval_review import preview

        shown = preview(ApprovalRequest.objects.get())
        self.assertEqual(
            [(row.label, row.before, row.after, row.change) for row in shown.rows],
            [("app app", "v1.2.0", "v1.2.1", "changed")],
        )
        self.assertEqual(shown.more_url, "https://github.com/example/alpha/pull/7/files")

    def test_the_preview_names_each_name_the_apply_interrupts_through_the_container_it_restarts(self):
        from hq.platform.core.testing import connection, declare, operator

        from ..approval_review import preview

        # The app's container is the DNS server and the proxy, through the
        # connections whose endpoints are in it, and the origin of one name.
        declare("example-box", "machine", {"name": APP, "addresses": ["192.0.2.5"]})
        spec = {"host": APP, "name": "app", "connection_ref": "example-portainer", "serves_ports": [81, 3000, 8080]}
        declare("example-box-app", "portainer.container", spec)
        connection("adguard", endpoint="http://192.0.2.5:3000")
        connection("npm", endpoint="http://192.0.2.5:81")
        spec = {"domain": "hq.example.com", "answer": "192.0.2.10", "connection_ref": "example-adguard"}
        declare("example-hq-dns", "adguard.rewrite", spec)
        spec = {"domain_names": ["wiki.example.com"], "forward_scheme": "http", "forward_host": "192.0.2.5"}
        declare("example-wiki-proxy", "npm.proxy_host", {**spec, "forward_port": 8080})
        # A second DNS server elsewhere resolves what it holds.
        connection("adguard", "example-adguard-2", endpoint="http://192.0.2.99:3000")
        spec = {"domain": "other.example.com", "answer": "192.0.2.20", "connection_ref": "example-adguard-2"}
        declare("example-elsewhere", "adguard.rewrite", spec)
        self.press(principal=AGENT)

        shown = preview(ApprovalRequest.objects.get())

        interrupts = {row.label: row.after for row in shown.rows if row.label.startswith("Interrupts")}
        self.assertEqual(
            interrupts,
            {
                "Interrupts resolving": "hq.example.com",
                "Interrupts routing": "wiki.example.com",
                "Interrupts serving": "wiki.example.com",
            },
        )
        # The press says so before it is made.
        operator(self.client)
        page = self.client.get(reverse("control_plane:detail", args=["example-box-app"]))
        self.assertIn("Interrupts resolving 1 name", page.context["container"]["state"].approval.said)

    def test_an_approved_agents_call_merges_and_applies_as_approved(self):
        from hq.platform.core.testing import operator

        from ..history import asked_by
        from ..security import web_principal

        self.press(principal=AGENT)
        approver = operator(username=APPROVER)
        held = ApprovalRequest.objects.get()
        # Filed under its update as it is asked, before anyone decides it.
        asked_under = set(held.filings.values_list("sequence", "key"))
        approve(ApproveCommand(str(held.pk)), principal=web_principal(approver))

        self.settle()
        steps = (self.merge(), self.applies().get())
        who = asked_by(OperationRequest, steps)
        for step in steps:
            with self.subTest(step=step.action):
                self.assertEqual(step.approval, held)
                self.assertEqual(who[str(step.pk)].approved_by, APPROVER)
                self.assertTrue(asked_under)
                self.assertLessEqual(asked_under, set(step.filings.values_list("sequence", "key")))

    def test_a_head_that_moves_while_it_waits_stales_the_approval(self):
        from django.contrib.auth import get_user_model

        from ..security import web_principal

        self.press(principal=AGENT)
        store(updater=UPDATER, pull_requests=[pull(moves=[moved()]) | {"head": "e" * 40}])

        approver, _ = get_user_model().objects.get_or_create(username=APPROVER)
        with self.assertRaises(Settled):
            approve(ApproveCommand(str(ApprovalRequest.objects.get().pk)), principal=web_principal(approver))
        self.assertFalse(OperationRequest.objects.exists())

    def test_a_press_at_a_head_since_moved_is_refused(self):
        answer = self.press(head="e" * 40)

        self.assertFalse(answer["ok"], answer)
        self.assertFalse(OperationRequest.objects.exists())

    def test_one_press_over_several_approves_each_as_drawn_and_one_whose_head_moved_is_refused_and_said(self):
        from django.contrib import messages

        from hq.platform.core.testing import operator

        from ..action_items import PRESS_EACH
        from ..history import asked_by
        from ..url_query import with_query

        operator(self.client)

        def approve_at(head):
            kwargs = {"repository": "example/alpha", "number": 7, "head_sha": head}
            return reverse("control_plane:app_update_approve", kwargs=kwargs)

        # One drawn before its head moved, and an address of another command, which is passed over.
        other = reverse(
            "control_plane:app_update_apply", kwargs={"repository": "example/alpha", "app": "app", "head_sha": HEAD}
        )
        url = with_query(
            reverse(PRESS_EACH, kwargs={"name": APPROVE}), {"press": [approve_at(HEAD), approve_at("e" * 40), other]}
        )

        answered = self.client.post(url, {"__retry_key": "example-press-each"}, follow=True)
        # Sent again, it acts once.
        self.client.post(url, {"__retry_key": "example-press-each"})

        merge = self.merge()
        self.assertEqual(merge.resource.spec["head_sha"], HEAD)
        self.assertFalse(self.runs().exists())
        # The approval that ran is its own call, recorded as the person who pressed.
        self.assertEqual(asked_by(OperationRequest, (merge,))[str(merge.pk)].actor, "operator")
        self.assertEqual(
            [message.level for message in answered.context["messages"] if message.level == messages.ERROR],
            [messages.ERROR],
        )

    def test_only_renovates_own_change_to_the_apps_it_names_with_a_playbook_that_runs_there_is_offered_approve(self):
        from ..app_update_approval import approval_of
        from ..app_updates import app_updates
        from ..automation_runs import resource_key
        from .procedures import APP as ELSEWHERE

        outside = {"path": ".github/workflows/ci.yml", "status": "modified", "additions": 1, "deletions": 1, "app": ""}
        renovates = pull(moves=[moved()])
        cases = (
            ("opened by another login", {"author": "example-writer"}, None),
            ("its head in a fork", {"head_repository": "example-fork/alpha"}, None),
            ("open against another branch", {"base_branch": "release"}, None),
            ("a file outside its apps", {"files": [*renovates["files"], outside], "changed_files": 2}, None),
            ("more files than HQ read", {"changed_files": 101}, None),
            ("files HQ has not read", {"files": None, "changed_files": 0}, None),
            ("its playbook switched off in HQ", {}, False),
            ("no playbook adopted to apply it", {}, ()),
            ("a playbook that never runs where the app does", {}, (applies(hosts=(ELSEWHERE,)),)),
        )
        for n, (case, changed, supplied) in enumerate(cases):
            with self.subTest(case):
                store(compose=["compose/app/compose.yaml"], updater=UPDATER, pull_requests=[renovates | changed])
                if supplied is False:
                    ManagedResource.objects.filter(key=resource_key(APPLY)).update(enabled=False)
                elif supplied is not None:
                    self.supply(*supplied)

                answer = self.press(key=f"example-refused-{n}")

                self.assertFalse(answer["ok"], answer)
                # The card holds Approve back for the reason the press is
                # refused, and sends it to Playbooks only when none is adopted.
                approval = approval_of(app_updates()[0])
                self.assertEqual((approval.held.said, approval.adopt), (answer["error"]["message"], supplied == ()))
                self.assertFalse(OperationRequest.objects.exists())

    def test_a_playbook_written_for_more_machines_applies_only_where_the_app_runs(self):
        from .procedures import APP as ELSEWHERE

        self.supply(applies(hosts=(APP, ELSEWHERE)))

        self.merged()

        self.assertEqual([run.input["hosts"] for run in self.applies()], [[APP]])

    def test_a_caller_kept_off_the_playbooks_run_may_not_approve_it(self):
        from django.contrib.auth import get_user_model

        from ..security import web_principal

        CapabilityRule.objects.create(subject="example-agent", capability=APPLY_RUN, rule="deny")
        self.press(principal=AGENT)

        approver, _ = get_user_model().objects.get_or_create(username=APPROVER)
        with self.assertRaises(PolicyDenied):
            approve(ApproveCommand(str(ApprovalRequest.objects.get().pk)), principal=web_principal(approver))
        self.assertFalse(OperationRequest.objects.exists())

    def test_a_merge_queues_one_run_of_its_commit_as_the_person_who_approved(self):
        merge = self.merged()

        (run,) = self.applies()
        self.assertEqual(run.input["operation"], APPLY)
        self.assertEqual(run.input["parameters"], {"revision": MERGED})
        self.assertEqual(run.input["hosts"], [APP])
        self.assertEqual(run.requested_actor, PERSON.actor)
        # Who asked, as every page reads it: from the row that wrote it.
        self.assertEqual(serialize_operation(run)["requested_actor"], PERSON.actor)
        self.assertEqual(set(run.filings.values_list("key")), set(merge.filings.values_list("key")))
        self.assertEqual(merge.result["then"], {"run": str(run.pk)})
        # The update links the run, and the run's chain holds the merge of the pull request it applies.
        from hq.platform.core.testing import operator

        from ..work_runs import run_url

        self.assertEqual(self.standing().url, run_url(str(run.pk)))
        self.assertTrue(self.standing().live)
        operator(self.client)
        page = self.client.get(run_url(str(run.pk)))
        # The run's own page draws the update it is a step of.
        (way,) = page.context["sequences"]
        self.assertEqual(way.at.title, "Apply")
        (steps,) = page.context["entries"]
        merging = [step for step in steps.lines if step.page.operation_id == str(merge.pk)]
        self.assertEqual(len(merging), 1)
        # The pull request's record only anchored the merge, so it is gone and the step opens the merge's own entry.
        self.assertFalse(ManagedResource.objects.filter(kind="github.pull_request").exists())
        self.assertEqual(merging[0].url, reverse("core:audit_detail", args=[merging[0].page.pk]))

    def merged_on_main(self):
        """Its pull request closed, and the default branch's head pinning what it merged."""

        image = {"path": "compose/app/compose.yaml", "service": "app", "image": PINNED}
        store(compose=["compose/app/compose.yaml"], head={"sha": MERGED}, compose_images=[image])

    def test_a_merge_whose_apply_fails_is_applied_at_main_in_one_press(self):
        self.merged()

        # The playbook's own words, however a machine wrote them.
        self.worked(success=False, events=stopped("Start the pull unit", STOPPED))

        standing = self.standing()
        # The apply is the person's to press again, at main.
        self.assertEqual(
            (standing.title, standing.tone, standing.taken, standing.live), ("Apply", "serious", False, False)
        )
        self.assertIn("Start the pull unit", standing.words)
        # Approved and merged already, so nothing presses Approve again before HQ reads the merge.
        self.assertIsNone(self.container_page().context["container"]["act"])
        self.merged_on_main()
        apply = self.client.get(reverse("control_plane:detail", args=["example-box-app"])).context["container"]["act"]
        from .test_containers import named, queued

        # Its card keeps how it went, the run's page named by its standing.
        (card,) = [item for item in queued() if "app" in named(item, "Container")]
        run, *said = [value for label, value in card.evidence if label == "Apply"]
        self.assertEqual(run.url, standing.url)
        self.assertIn("Failed", run.label)
        self.assertIn(STOPPED, said)
        self.assertEqual(self.client.post(apply.url, {"__retry_key": "example-apply"}).status_code, 302)
        again = self.applies().last()
        self.assertEqual((again.input["parameters"], again.input["hosts"]), ({"revision": MERGED}, [APP]))
        # Once asked, it is not offered again while it runs, and asks nothing of anyone.
        page = self.client.get(reverse("control_plane:detail", args=["example-box-app"]))
        self.assertIsNone(page.context["container"]["act"])
        (card,) = [item for item in queued() if "app" in named(item, "Container")]
        self.assertIsNotNone(card.under_way)

    def test_a_second_apply_while_one_runs_is_refused_with_that_run(self):
        from ..app_update_approval import APPLY as APPLY_UPDATE

        self.merged()
        self.worked(success=False, events=stopped("Start the pull unit", "The pull unit failed."))
        self.merged_on_main()
        payload = {"repository": "example/alpha", "app": "app", "head_sha": MERGED}

        first = run_capability(APPLY_UPDATE, payload, principal=PERSON, idempotency_key="example-apply-1").answer
        again = run_capability(APPLY_UPDATE, payload, principal=PERSON, idempotency_key="example-apply-2").answer

        self.assertTrue(first["ok"], first)
        self.assertFalse(again["ok"], again)
        self.assertEqual(again["error"]["details"]["holding"]["id"], first["operation"]["id"])
        self.assertEqual(self.applies().count(), 2)

    def test_no_press_is_offered_while_another_run_holds_its_playbook_or_its_machine(self):
        from ..work_runs import run_url
        from .procedures import RESTART_RUN, manifest

        self.supply(applies(), manifest(hosts=(APP,)))
        holders = {
            "playbook": (APPLY_RUN, {"hosts": [APP], "parameters": {"revision": "d" * 40}}),
            # Another playbook's run on the machine, before the one that applies has ever run.
            "machine": (RESTART_RUN, {"hosts": [APP], "parameters": {"service": "example"}}),
        }
        for holds, (capability, payload) in holders.items():
            with self.subTest(holds=holds), transaction.atomic():
                held = run_capability(capability, payload, principal=PERSON, idempotency_key=f"example-{holds}").answer
                self.assertTrue(held["ok"], held)

                page = self.container_page()
                # Drawn unusable, saying why, rather than refused once pressed.
                act, state = page.context["container"]["act"], page.context["container"]["state"]
                self.assertEqual(act.refusal, state.unoffered)
                # Its Approve step says what clears it, linked to the run in its way.
                (approve,) = [step for step in state.flow.steps if step.title == "Approve"]
                self.assertEqual(approve.standing.label, state.approval.clears)
                self.assertEqual(approve.standing.url, run_url(str(held["operation"]["id"])))
                transaction.set_rollback(True)

    def test_a_failed_apply_held_back_by_another_run_leads_with_its_update(self):
        from ..work_runs import run_url
        from .procedures import RESTART_RUN, manifest
        from .test_containers import named, queued

        self.supply(applies(), manifest(hosts=(APP,)))
        self.merged()
        applied = self.worked(success=False, events=stopped("Start the pull unit", STOPPED))
        self.merged_on_main()
        payload = {"hosts": [APP], "parameters": {"service": "example"}}
        held = run_capability(RESTART_RUN, payload, principal=PERSON, idempotency_key="example-in-the-way").answer
        self.assertTrue(held["ok"], held)

        self.container_page()
        (card,) = [item for item in queued() if "app" in named(item, "Container")]
        self.assertEqual(card.primary.label, "Open update")
        # The update it opens leads to the run it failed at.
        page = self.client.get(card.primary.url)
        self.assertContains(page, run_url(str(applied.pk)))

    def built_after(self, *commits):
        """The container page of thumb, built on example-box and released
        there by the apply of the merge, where its repository's head is
        ``commits[0]`` and ``commits`` are those since the last that changed
        compose/thumb/."""

        from .test_containers import built

        self.merged()
        released = {"project": "thumb", "service": "thumb", "image": "example-thumb:local", "running_digest": ""}
        self.worked(stated=receipt(apps=[{**released, "health": "healthy", "result": "ok", "changed": True}]))
        built(head={"sha": commits[0]}, builds=[{"app": "thumb", "commits": list(commits)}])
        return self.container_page("thumb").context["container"]

    def update_said(self, container):
        """The tone its band and its Containers row say its update in, "" for none."""

        from hq.domains.control_plane.container_tables import standing_cells

        _known, row = standing_cells(container["item"])
        return container["update"].tone, row.status.parts[0].tone if row.status else ""

    def test_an_app_built_on_its_host_changed_since_its_machine_released_it_is_applied_at_main(self):
        container = self.built_after("d" * 40, "e" * 40)

        self.assertEqual(container["state"].kind, "merged")
        self.assertEqual(self.update_said(container), ("attention", "attention"))
        self.assertEqual(self.client.post(container["act"].url, {"__retry_key": "example-apply"}).status_code, 302)
        again = self.applies().last()
        self.assertEqual((again.input["parameters"], again.input["hosts"]), ({"revision": "d" * 40}, [APP]))

    def test_an_app_built_on_its_host_released_at_or_after_its_last_change_is_current(self):
        container = self.built_after("d" * 40, MERGED, "e" * 40)

        self.assertEqual((container["state"], container["act"]), (None, None))
        self.assertEqual(self.update_said(container), ("good", "good"))

    def test_a_merge_whose_apply_passes_stands_applied(self):
        self.merged()

        self.worked(stated=receipt(apps=[{"project": "app", "result": "ok", "changed": True}]))

        # Past its apply, the update waits on HQ's next read of the container's health.
        self.assertEqual((self.standing().taken, self.standing().title), (True, "Health check"))
        # A closed update that applied offers nothing more on the container's page.
        self.merged_on_main()
        container = self.container_page().context["container"]
        self.assertEqual((container["state"].flow.at_work, container["act"]), (True, None))

    def test_an_apply_is_one_deployment_on_github_whose_event_its_step_reads(self):

        from hq.domains.control_plane.models import ManagedResource

        from ..app_updates import merged_of, update_state
        from ..inbound_testing import told
        from ..resource_operations import follow

        self.merged()
        run = str(self.started().pk)

        # Its start asks GitHub for a deployment of the commit to the machine, as the person who approved.
        (deployment,) = ManagedResource.objects.filter(kind="github.deployment")
        asked = {name: deployment.spec[name] for name in ("repository", "environment", "sha", "run", "state")}
        self.assertEqual(
            asked,
            {"repository": "example/alpha", "environment": APP, "sha": MERGED, "run": run, "state": "in_progress"},
        )
        asks = OperationRequest.objects.filter(resource=deployment, action=OperationRequest.Action.RECONCILE)
        self.assertEqual([each.requested_actor for each in asks], [PERSON.actor])
        made = claim_next_operation(CONTROLLER, capabilities=(("github.deployment", "reconcile"),))["operation"]
        generation = asks.get().input["generation"]
        report_operation(
            made["id"], ControllerReport(success=True, observed_generation=generation), controller_id=CONTROLLER
        )
        # Its end asks the same deployment for how it ended, once however often its end is told.
        run_ended(run, WORKER, ending="task_failed", task="Start the pull unit", host=APP)
        follow(OperationRequest.objects.get(pk=run))
        deployment.refresh_from_db()
        self.assertEqual((deployment.spec["run"], deployment.spec["state"], asks.all().count()), (run, "failure", 2))

        # What GitHub's event says of it is what the apply step reads.
        said = {"environment": APP, "run": run, "state": "failure"}
        for fact in ({**said, "run": "0" * 36}, said):
            told("example/alpha", "deployment_status.created", MERGED, fact)
        self.merged_on_main()
        steps = {step.title: step for step in update_state(merged_of("example/alpha", "app")[0]).flow.steps}
        (part,) = steps["Apply"].parts
        self.assertEqual((part.title, part.standing.state, part.told), (APP, "failed", True))
        self.assertEqual(part.standing.url, f"https://github.com/example/alpha/deployments/{APP}")

    def test_an_apply_s_deployment_reads_its_own_ask_after_a_later_apply_asks_on_its_machine(self):
        from django.utils import timezone

        from ..app_update_deployments import asked, deployed

        self.merged()
        first = self.started()
        done = {"state": OperationRequest.State.SUCCEEDED, "completed_at": timezone.now()}
        OperationRequest.objects.filter(action=OperationRequest.Action.RECONCILE).update(**done)
        # A later apply on the same machine asks for its own deployment, which waits.
        later = OperationRequest.objects.create(
            **done,
            resource=first.resource,
            action=OperationRequest.Action.RUN,
            requested_actor=first.requested_actor,
            requested_interface=first.requested_interface,
            idempotency_key="example-later-apply",
            input={**first.input, "parameters": {"revision": "d" * 40}},
        )
        asked(later, "success")

        self.assertEqual([(part.title, part.standing.state) for part in deployed(first)], [(APP, "done")])

    def test_a_deployment_hq_refuses_to_ask_for_as_its_apply_starts_is_said_on_the_apply(self):
        from django.test import override_settings

        from ..app_update_deployments import deployed

        self.merged()
        # A run page no deployment's log may link, so GitHub is asked for none.
        with override_settings(SEVERINO_SITE_HOST="example.com/" + "x" * 2000):
            run = self.started()

        said = "HQ cannot name the apply's deployment on GitHub."
        self.assertEqual(
            [(part.title, part.standing.state, part.standing.note) for part in deployed(run)], [(APP, "failed", said)]
        )

    def test_a_run_its_asker_correlates_with_an_update_is_never_one_of_its_steps(self):
        from ..app_updates import app_updates, update_state
        from .procedures import RESTART_RUN

        self.merged()
        self.worked(stated=receipt(apps=[{"project": "app", "result": "ok", "changed": True}]))
        self.supply(applies(), manifest(hosts=(APP,)))
        identity = update_state(app_updates()[0].containers[0]).identity

        payload = {"hosts": [APP], "parameters": {"service": "example"}, "correlation": identity}
        asked = run_capability(RESTART_RUN, payload, principal=PERSON, idempotency_key="example-correlated").answer

        self.assertTrue(asked["ok"], asked)
        self.assertEqual(self.standing().title, "Health check")

    def test_an_apply_that_fails_asks_its_containers_read_and_keeps_its_failure_beside_what_it_left(self):
        from hq.domains.control_plane.models import ReadRequest

        from .test_containers import inventory, running

        self.merged()

        applied = self.worked(success=False, events=stopped("Start the pull unit", STOPPED))

        self.assertTrue(ReadRequest.objects.filter(kind="portainer.container").exists())
        # The read that answers finds the release before still running, healthy.
        inventory("portainer.container", [{**running("app", RUNNING), "status": "Up 2 days (healthy)"}])
        self.merged_on_main()
        from ..app_updates import merged_of, update_state
        from ..work_runs import run_url

        steps = {step.title: step.standing for step in update_state(merged_of("example/alpha", "app")[0]).flow.steps}
        self.assertEqual((steps["Apply"].state, steps["Apply"].url), ("failed", run_url(str(applied.pk))))
        # Its health is the release's it failed to start, so it waits for that release to run.
        self.assertEqual(steps["Health check"].state, "idle")

    def test_a_failed_apply_that_stated_readings_says_them_and_not_its_failed_task_s_message(self):
        from ..app_updates import app_updates, update_state

        self.merged()
        failed = {"project": "app", "result": "failed", "changed": True}
        events = stopped("Require the pull released every app", STOPPED)
        self.worked(success=False, events=events, stated=receipt(ok=False, apps=[failed]))

        (update,) = app_updates()
        (apply,) = [step for step in update_state(update.containers[0]).flow.steps if step.title == "Apply"]
        self.assertEqual(apply.standing.state, "failed")
        self.assertNotIn(STOPPED, f"{apply.standing.note} {apply.standing.stated}")
        self.assertTrue(apply.standing.note, "the readings say what failed")

    def test_an_apply_whose_pull_did_not_release_every_app_does_not_stand_applied(self):
        self.merged()

        rolled = {"project": "app", "result": "rolled_back", "changed": True}
        self.worked(stated=receipt(ok=False, apps=[rolled]))

        standing = self.standing()
        self.assertNotEqual(standing.tone, "good")
        self.assertNotIn("applied", standing.words.lower())
        self.assertIn("Rolled back", standing.words)

    def test_an_apply_says_the_machines_last_pull_as_attempted_and_an_unchanged_app_as_left_alone(self):
        from ..labels import short_commit
        from ..work_runs import run_rows

        self.merged()
        # The machine's last pull was of another commit, so the apps it names were left as they ran.
        # Each service of an app is its own record, named apart from the app's others.
        apps = [
            {"project": "app", "result": "ok", "changed": False},
            {"project": "web", "service": "web", "result": "ok", "changed": True},
            {"project": "web", "service": "proxy", "result": "ok", "changed": False},
        ]
        applied = self.worked(stated=receipt(last="7" * 40, ok=False, apps=apps))

        words = {reading.kind: reading.records for reading in run_rows((applied,))[0].evidence.readings}
        ((_title, said, tone),) = words["apps.receipt"]
        self.assertIn(short_commit("7" * 40), said)
        self.assertNotIn("Applied", said)
        self.assertNotIn(tone, ("good", "serious"))
        self.assertEqual(
            [said for _title, said, _tone in words["apps.pull"]], ["Left as it was", "Released", "Left as it was"]
        )
        titles = [title for title, _said, _tone in words["apps.pull"]]
        self.assertEqual(len(set(titles)), 3, titles)
        self.assertIn("proxy", titles[2])

    def test_an_applied_runs_result_says_what_it_released_and_leaves_the_revision_to_its_detail(self):
        from ..labels import short_commit
        from ..work_runs import run_rows

        self.merged()
        released = {"project": "web", "image": "example/web:1.2", "result": "ok", "health": "healthy", "changed": True}
        (run,) = run_rows((self.worked(stated=receipt(apps=[released])),))
        result = run.note
        self.assertTrue(result.startswith("Released web 1.2"), result)
        self.assertIn("healthy", result)
        self.assertNotIn(short_commit(MERGED), result)

    def test_a_container_read_running_an_older_pin_after_it_applied_is_applied_again(self):
        from django.utils import timezone

        from hq.domains.control_plane.provider_inventory import ProviderInventory

        self.merged()
        self.worked()
        self.merged_on_main()

        ProviderInventory.objects.filter(kind="portainer.container").update(observed_at=timezone.now())

        apply = self.container_page().context["container"]["act"]
        self.assertIsNotNone(apply)
        self.assertEqual(self.client.post(apply.url, {"__retry_key": "example-apply"}).status_code, 302)
        self.assertEqual(self.applies().count(), 2)

    def test_a_replayed_settle_queues_no_second_run(self):
        from ..resource_operations import follow

        merge = self.merged()

        follow(merge)

        self.assertEqual(self.applies().count(), 1)

    def test_a_refused_merge_queues_no_run(self):
        self.merged(success=False, status={"refused": "head_moved"})

        self.assertFalse(self.applies().exists())
        # Said on the update, and pressed again once its head is reviewed.
        standing = self.standing()
        self.assertIn("head moved", standing.words)
        self.assertFalse(standing.taken)
        # Its step's name said once, its words linked to the pull request GitHub refused.
        self.assertEqual(standing.words.casefold().count(standing.title.casefold()), 1)
        self.assertTrue(standing.url)

    def test_a_merge_github_refused_is_merged_by_the_next_approval_at_that_head(self):
        self.merged(success=False, status={"refused": "not_mergeable"})

        self.assertTrue(self.press(key="example-approve-2")["ok"])

        self.assertEqual(self.merges().filter(state=OperationRequest.State.QUEUED).count(), 1)
        self.assertEqual((self.standing().live, self.standing().taken), (True, True))

    def test_a_merge_commit_that_is_no_sha_queues_no_run(self):
        merge = self.merged(status={"merge_sha": "not-a-sha"})

        self.assertFalse(self.applies().exists())
        self.assertIn("refused", merge.result["then"])
        self.assertEqual(self.standing().tone, "serious")

    def test_a_person_who_may_no_longer_run_its_playbook_has_nothing_applied(self):
        from django.contrib.auth import get_user_model

        from ..roles import Role, assign

        self.press()
        assign(get_user_model().objects.get(username=PERSON.actor), Role.VIEWER)

        merge = self.settle()

        self.assertFalse(self.applies().exists())
        self.assertIn("refused", merge.result["then"])

    def test_a_new_adoption_since_the_approval_runs_nothing(self):
        from .procedures import NEXT_REVISION

        self.press()
        self.supply(applies(revision=NEXT_REVISION))

        merge = self.settle()

        self.assertFalse(self.applies().exists())
        self.assertIn("refused", merge.result["then"])


# The branch HQ proposes the app's not-root fix from, and the commit it makes there.
PROPOSED = "hq/harden/app-app-not-root"
COMMITTED = "e" * 40


class ProposedFixTests(TestCase):
    """One press of Fix proposes a container's hardening change as a pull
    request from a branch of HQ's own, and once every check on the commit HQ
    made passes, merges and applies it as that person."""

    merges = ApproveUpdateTests.merges
    merge = ApproveUpdateTests.merge
    runs = ApproveUpdateTests.runs
    applies = ApproveUpdateTests.applies
    worked = ApproveUpdateTests.worked
    settle = ApproveUpdateTests.settle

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

    def propose(self, key="example-propose-1", principal=PERSON):
        payload = {"address": f"{APP}:app", "check": "not-root"}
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
        # Every step is the person's who pressed Fix.
        self.assertEqual({each.requested_actor for each in OperationRequest.objects.all()}, {PERSON.actor})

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
