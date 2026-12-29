"""One approval of an app update merges its pull request at the head a person
reviewed, and then applies the merge's commit through the adopted playbook
that applies app updates, as that person, once. Each step that ends badly says so on the
update, and stops what comes after it."""

from datetime import timedelta
from itertools import pairwise
from types import SimpleNamespace
from unittest import mock

from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from pydantic import MISSING

from hq.domains.control_plane.models import (
    ApprovalRequest,
    CapabilityRule,
    ManagedResource,
    OperationRequest,
)
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.inventory_testing import store
from hq.platform.core.testing import run_ended

from ..app_update_approval import APPLY as APPLY_UPDATE
from ..app_updates import update_said
from ..approvals import APPROVE as APPROVE_HELD
from ..capabilities import enveloped, refusal, run_capability
from ..controller import ControllerReport, claim_next_operation, report_operation
from ..instance_rows import REFUSED, THEN
from ..machines import Machine
from ..quoted import Quoted
from ..security import Capability, Principal
from .consent import decided, pressed
from .procedures import APPROVER, AT_REVISION, Supply, manifest, text
from .test_app_updates import PINNED, RUNNING, UPDATER, arranged, moved, pull
from .test_github_estate import store as github

APPROVE = "app_update.approve"
# The machine the update's container runs on, which the playbook that applies it runs on.
APP = "example-box"
APPLY = "example.apps_apply"
APPLY_RUN = f"automation.{APPLY}.run"
CONTROLLER = "controller-example"
WORKER = "worker-example"
HEAD = "f" * 40
MERGED = "c" * 40
# What the machine last applied.
APPLIED = "e" * 40
# A failed task's message as a playbook may write it, with the record it held.
STOPPED = "The host did not apply it: {'apps': [{'project': 'app', 'result': 'failed'}]}"
PERSON = Principal("example-operator", "web", frozenset({Capability.READ, Capability.MANAGE_INFRASTRUCTURE}))
AGENT = Principal("example-agent", "mcp", frozenset({Capability.READ, Capability.MANAGE_INFRASTRUCTURE}))
# The task an apply stops on when the host refuses the start, and what it says.
REFUSED_TASK = "Require sudo to let the deploy login start the pull unit"
REFUSED_SAID = "sudo does not let the deploy login start the pull unit."


def applies(hosts=(APP,), **fields):
    return manifest(id=APPLY, **{"inputs": AT_REVISION, **fields}, hosts=hosts, fixes=("container-image-update",))


def receipt(revision=MERGED, *, last=MERGED, ok=True, unit="success", apps=()):
    """What the applier states of the machine's last pull beside ``revision``,
    with the apps the machine releases, and each app it released when that pull was of it."""

    pull = {"revision": revision, "last_attempt": last, "ok": ok, "unit_result": unit}
    readings = {"apps.receipt": [{**pull, "releases": sorted({each["project"] for each in apps})} if apps else pull]}
    return {"readings": {APP: {**readings, **({"apps.pull": list(apps)} if apps else {})}}}


def publishes(name, *ports):
    """The last read of the machine's containers finding ``name`` publishing ``ports``."""

    held = ProviderInventory.objects.get(kind="portainer.container")
    held.records = [{**each, "ports": [*ports]} if each["name"] == name else each for each in held.records]
    held.save(update_fields=["records"])


def last_pull(*names, revision=APPLIED, ago=timedelta(0)):
    """The machine's last pull, which released each app of ``names`` at ``revision``."""

    from ..automation_runs import resource_key

    OperationRequest.objects.create(
        resource=ManagedResource.objects.get(key=resource_key(APPLY)),
        action=OperationRequest.Action.RUN,
        state=OperationRequest.State.SUCCEEDED,
        completed_at=timezone.now() - ago,
        requested_actor=PERSON.actor,
        requested_interface=PERSON.interface,
        idempotency_key="example-last-pull",
        input={"operation": APPLY, "hosts": [APP], "parameters": {"revision": revision}, "generation": 1},
        result={"stated": receipt(apps=[{"project": name, "result": "ok", "changed": False} for name in names])},
    )


def on_branch(*landed, **held):
    """The app's repository with each commit ``landed``, newest first, that
    changed the app since the machine's last pull, and its ``held`` fields."""

    history = [
        {"sha": sha, "subject": "Change app", "parents": [parent], "apps": ["app"]}
        for sha, parent in pairwise((*landed, APPLIED))
    ]
    history.append({"sha": APPLIED, "apps": ["app"]})
    head = {"sha": history[0]["sha"]}
    github(compose=["compose/app/compose.yaml"], updater=UPDATER, head=head, history=history, **held)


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
        return enveloped(run_capability(APPROVE, payload, principal=principal, idempotency_key=key))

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

    def test_the_preview_shows_each_pin_and_each_name_the_apply_interrupts_through_the_container_it_restarts(self):
        from hq.platform.core.testing import connection, declare, operator

        from ..approval_review import preview

        # The app's container is the DNS server, through the connection whose
        # endpoint is in it, and the origin of one name.
        declare("example-box", "machine", {"name": APP, "addresses": ["192.0.2.5"]})
        spec = {
            "host": APP,
            "name": "app",
            "connection_ref": "example-portainer",
        }
        declare("example-box-app", "portainer.container", spec)
        publishes("app", 3000, 8080)
        connection("adguard", endpoint="http://192.0.2.5:3000")
        spec = {"domain": "hq.example.com", "answer": "192.0.2.10", "connection_ref": "example-adguard"}
        declare("example-hq-dns", "adguard.rewrite", spec)
        route = {"connection_ref": "example-caddy", "domain": "wiki.example.com", "upstream": "192.0.2.5:8080"}
        store("caddy.route", route)
        # A second DNS server elsewhere resolves what it holds.
        connection("adguard", "example-adguard-2", endpoint="http://192.0.2.99:3000")
        spec = {"domain": "other.example.com", "answer": "192.0.2.20", "connection_ref": "example-adguard-2"}
        declare("example-elsewhere", "adguard.rewrite", spec)
        self.press(principal=AGENT)

        shown = preview(ApprovalRequest.objects.get())

        self.assertEqual(shown.more_url, "https://github.com/example/alpha/pull/7/files")
        self.assertEqual([(row.label, row.after) for row in shown.rows], [("app", "v1.2.1")])
        unknown, downtime = shown.facts
        self.assertEqual((unknown.label, unknown.said.text), ("Not compared", "All apps on example-box"))
        named = [name.text for _join, name in downtime.said.parts.joined()]
        self.assertEqual((downtime.label, named), ("Downtime", ["hq.example.com", "wiki.example.com"]))
        # The press says so before it is made.
        operator(self.client)
        page = self.client.get(reverse("control_plane:detail", args=["example-box-app"]))
        self.assertIn("Downtime: 2 names", page.context["view"].container.state.approval.said)

    def test_a_card_names_every_other_app_its_pull_releases_and_a_merge_of_one_more_stales_it(self):
        from hq.platform.core.testing import connection, declare, operator

        from ..approval_review import change_said, preview
        from ..notification_sources import INFRASTRUCTURE, raised

        # Two apps run beside the update's own, and the machine states it releases web, never kuma.
        # Web is the machine's proxy, whose routes HQ reads through its login, and serves one name itself.
        declare("example-box", "machine", {"name": APP, "addresses": ["192.0.2.5"]})
        spec = {"host": APP, "name": "web", "connection_ref": "example-portainer"}
        declare("example-box-web", "portainer.container", spec)
        publishes("web", 443, 8080)
        connection("ssh", "example-caddy", endpoint="192.0.2.5:22")
        route = {"connection_ref": "example-caddy", "domain": "web.example.com", "upstream": "192.0.2.5:8080"}
        store("caddy.route", route)
        names = ("app", "web", "kuma")
        files = [{"host": APP, "name": name, "config_files": [f"/srv/apps/{name}/compose.yaml"]} for name in names]
        store("portainer.compose_project", *files)
        last_pull(*names[:2])

        def on_main(*landed, pulls=(), since=APPLIED, **pins):
            shas = [*(f"{index:040x}" for index, _app in enumerate(landed)), MERGED, since]
            history = [
                {"sha": sha, "subject": f"Change {app}", "parents": [parent], "apps": [app]}
                for (sha, parent), app in zip(pairwise(shas), [*landed, "kuma"], strict=True)
            ]
            history.append({"sha": since, "apps": list(names)})
            images = [{"path": f"compose/{name}/compose.yaml", "image": image} for name, image in pins.items()]
            compose = [f"compose/{name}/compose.yaml" for name in names]
            repository = {"compose": compose, "compose_images": images, "head": {"sha": shas[0]}, "history": history}
            github(**repository, updater=UPDATER, pull_requests=pulls)

        def held():
            return ApprovalRequest.objects.latest("created_at")

        def facts():
            return {fact.label: fact.said.text for fact in preview(held()).facts}

        opened, others = [pull(moves=[moved()])], {"kuma": "example/kuma:2"}
        on_main(pulls=opened, **others)
        self.press(principal=AGENT)
        self.assertEqual(str(change_said(held())), "app: v1.2.0 to v1.2.1")

        # Web's own update merges on GitHub between the look and the press.
        others["web"] = "example/web:1.1.0"
        on_main(pulls=opened, **others)
        self.assertEqual(decided(ApprovalRequest.objects.get()), ApprovalRequest.State.STALE)
        self.press(principal=AGENT, key="example-approve-again")
        reached = {
            "Also releases": "web 1.1.0",
            "Downtime": "web.example.com",
        }
        self.assertEqual(facts(), reached)
        self.assertIn("also releases web", change_said(held()))

        # A commit to an app it never releases moves nothing; one to an app it
        # does, its pin where it was, stales the ask and is named in the next.
        on_main("kuma", pulls=opened, **others)
        waiting = held().pk
        self.press(principal=AGENT, key="example-approve-still")
        self.assertEqual(held().pk, waiting)
        on_main("web", "kuma", pulls=opened, **others)
        self.assertEqual(decided(held()), ApprovalRequest.State.STALE)
        self.press(principal=AGENT, key="example-approve-commit")
        self.assertEqual(facts(), {**reached, "Adds": "1 commit"})
        (commit,) = (each for fact in preview(held()).facts if fact.label == "Adds" for each in fact.detail)
        self.assertIsInstance(commit.label, Quoted)
        self.assertEqual((commit.label, commit.detail), ("Change web", "web"))
        # So does a run of the playbook at that commit, asked for by itself.
        asked = {"parameters": {"revision": f"{0:040x}"}, "hosts": [APP]}
        ran = enveloped(run_capability(APPLY_RUN, asked, principal=AGENT, idempotency_key="example-run"))
        self.assertEqual(ran["status"], "awaiting_approval", ran)
        self.assertEqual(facts(), {"Adds": "1 commit"})
        # Last released before the history HQ holds, it says it cannot tell.
        on_main(pulls=opened, since="9" * 40, **others)
        self.press(principal=AGENT, key="example-approve-unknown")
        self.assertEqual(facts(), {**reached, "Not compared": "2 apps"})

        # The update's own merged on GitHub too, its apply says the same.
        on_main(app=PINNED, **others)
        payload = {"repository": "example/alpha", "app": "app", "head_sha": MERGED}
        asked = enveloped(run_capability(APPLY_UPDATE, payload, principal=AGENT, idempotency_key="example-apply"))
        self.assertEqual(asked["status"], "awaiting_approval", asked)
        self.assertEqual(facts(), reached)
        # So do the row and the page a person presses it on.
        (row,) = (each for each in raised(INFRASTRUCTURE) if each.claim == "Update app")
        self.assertIn("also releases web", row.gist)
        operator(self.client)
        page = self.client.get(row.primary.url, follow=True).content.decode().replace("<wbr>", "")
        for words in (*reached, *reached.values()):
            self.assertIn(words, page)
        # Web taken back since it was asked, the page an open update is applied from says so.
        on_main(app=PINNED, kuma=others["kuma"])
        self.assertNotContains(self.client.get(row.primary.url, follow=True), "Also releases")

    def test_one_press_over_several_approves_each_as_drawn_and_one_whose_head_moved_is_refused_and_said(self):
        from django.contrib import messages

        from hq.platform.core.testing import operator

        from ..history import asked_by
        from ..notifications import PRESS_EACH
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

    def test_a_caller_kept_off_the_playbooks_run_may_not_approve_it(self):
        from django.contrib.auth import get_user_model

        from ..security import web_principal

        CapabilityRule.objects.create(subject="example-agent", capability=APPLY_RUN, rule="deny")
        self.press(principal=AGENT)

        approver, _ = get_user_model().objects.get_or_create(username=APPROVER)
        answer = pressed(
            APPROVE_HELD, approval_id=str(ApprovalRequest.objects.get().pk), principal=web_principal(approver)
        )
        self.assertEqual(answer["error"]["code"], "denied_by_policy")
        self.assertFalse(OperationRequest.objects.exists())

    def merged_on_main(self):
        """Its pull request closed, and the default branch's head pinning what it merged."""

        image = {"path": "compose/app/compose.yaml", "service": "app", "image": PINNED}
        github(compose=["compose/app/compose.yaml"], head={"sha": MERGED}, compose_images=[image])

    def act(self, container):
        """The press the container's update is the person's to make, None for none."""

        state = container.state
        return state.control("/") if state else None

    def test_an_apply_is_one_deployment_on_github_whose_event_its_step_reads(self):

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
        self.merged_on_main()
        said = {"environment": APP, "run": run, "state": "failure"}
        for fact in ({**said, "run": "0" * 36}, said):
            told("example/alpha", "deployment_status.created", MERGED, fact)
        steps = {step.title: step for step in update_state(merged_of("example/alpha", "app")[0]).flow.steps}
        (part,) = steps["Apply"].parts
        self.assertEqual((part.title, part.standing.state), (APP, "failed"))
        self.assertEqual(part.standing.url, f"https://github.com/example/alpha/deployments/{APP}")

    def test_an_apply_s_deployment_reads_its_own_ask_after_a_later_apply_asks_on_its_machine(self):
        from django.utils import timezone

        from ..app_release_runs import ask_deployment, deployed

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
        ask_deployment(later, (APP,))

        self.assertEqual([(part.title, part.standing.state) for part in deployed(first)], [(APP, "done")])

    def test_a_deployment_hq_refuses_to_ask_for_as_its_apply_starts_is_said_on_the_apply(self):
        from django.test import override_settings

        from ..app_release_runs import deployed

        self.merged()
        # A run page no deployment's log may link, so GitHub is asked for none.
        with override_settings(SEVERINO_SITE_HOST="example.com/" + "x" * 2000):
            run = self.started()

        said = "HQ cannot name the apply's deployment on GitHub."
        self.assertEqual(
            [(part.title, part.standing.state, part.standing.note) for part in deployed(run)], [(APP, "failed", said)]
        )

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
        ((_title, said, tone, _lines),) = words["apps.receipt"]
        self.assertIn(short_commit("7" * 40), said)
        self.assertNotIn("Applied", said)
        self.assertNotIn(tone, ("good", "serious"))
        self.assertEqual([said for _title, said, *_ in words["apps.pull"]], ["Unchanged", "Released", "Unchanged"])
        titles = [title for title, *_ in words["apps.pull"]]
        self.assertEqual(len(set(titles)), 3, titles)
        self.assertIn("proxy", titles[2])

    def test_an_agents_ask_goes_stale_once_its_head_moved_or_a_press_is_under_way_which_refuses_the_next(self):
        self.press(principal=AGENT)
        with transaction.atomic():
            github(updater=UPDATER, pull_requests=[pull(moves=[moved()]) | {"head": "e" * 40}])
            self.assertEqual(decided(ApprovalRequest.objects.get()), ApprovalRequest.State.STALE)
            self.assertFalse(OperationRequest.objects.exists())
            transaction.set_rollback(True)

        self.assertTrue(self.press()["ok"])
        self.assertEqual(ApprovalRequest.objects.get().state, ApprovalRequest.State.STALE)
        for asker, key in ((PERSON, "example-approve-2"), (AGENT, "example-approve-agent")):
            again = self.press(principal=asker, key=key)
            self.assertFalse(again["ok"], again)
            self.assertEqual(again["error"]["details"]["holding"]["id"], str(self.merge().pk))
            # Said as the page that draws the press says it.
            self.assertEqual(
                again["error"]["message"],
                refusal(APPROVE, {"repository": "example/alpha", "number": "7", "head_sha": HEAD}).said,
            )
        self.assertEqual(ApprovalRequest.objects.count(), 1)

    def test_a_merge_that_ends_as_nothing_approved_applies_nothing(self):
        from django.contrib.auth import get_user_model

        from ..roles import Role, assign

        def no_longer_may():
            assign(get_user_model().objects.get(username=PERSON.actor), Role.VIEWER)

        # A playbook that would take any text as its commit.
        self.supply(applies(inputs={"revision": text(r"^.*$", 40)}))
        for case, since, settled in (
            ("GitHub named no commit", lambda: None, {"status": {"merge_sha": "not-a-sha"}}),
            ("who approved may no longer run its playbook", no_longer_may, {}),
        ):
            with self.subTest(case), transaction.atomic():
                self.press()
                since()
                self.settle(**settled)

                self.assertFalse(self.applies().exists())
                self.assertFalse(self.standing().taken)
                transaction.set_rollback(True)

    def test_a_commit_that_lands_before_the_merge_is_never_applied_on_its_approval(self):
        last_pull("app")
        named, late, opened = "1" * 40, "2" * 40, {"pull_requests": [pull(moves=[moved()])]}
        for onto, applied in ((named, True), (late, False), ("", False)):
            with self.subTest(onto=onto), transaction.atomic():
                on_branch(named, **opened)
                self.press()
                on_branch(late, named, **opened)
                merge = self.settle(status={"merge_sha": MERGED, "onto": onto})

                self.assertEqual(self.applies().exclude(idempotency_key="example-last-pull").exists(), applied)
                said = str((merge.result.get(THEN) or {}).get(REFUSED, ""))
                self.assertEqual("New commits since approval" in said, not applied)
                transaction.set_rollback(True)

    def test_a_failed_apply_is_applied_at_main_in_one_press(self):
        from ..app_updates import merged_of, update_state
        from ..work_runs import run_url
        from .test_containers import running

        self.merged()
        applied = self.worked(success=False, events=stopped("Start the pull unit", STOPPED))

        # Merged already, so nothing presses Approve again before HQ reads the merge.
        self.assertIsNone(self.act(self.container_page().context["view"].container))
        # The read that answers finds the release before still running, healthy.
        store("portainer.container", *[{**running("app", RUNNING), "status": "Up 2 days (healthy)"}])
        self.merged_on_main()
        steps = {step.title: step.standing for step in update_state(merged_of("example/alpha", "app")[0]).flow.steps}
        self.assertEqual((steps["Apply"].state, steps["Apply"].url), ("failed", run_url(str(applied.pk))))
        # Its health is the release's it failed to start, so it waits for that release to run.
        self.assertEqual(steps["Health check"].state, "idle")

        page = self.client.get(reverse("control_plane:detail", args=["example-box-app"]))
        apply = self.act(page.context["view"].container)
        self.assertEqual(self.client.post(apply.url, {"__retry_key": "example-apply"}).status_code, 302)
        again = self.applies().last()
        self.assertEqual((again.input["parameters"], again.input["hosts"]), ({"revision": MERGED}, [APP]))
        # Asked a second time while it runs, it is refused with that run.
        payload = {"repository": "example/alpha", "app": "app", "head_sha": MERGED}
        second = enveloped(run_capability(APPLY_UPDATE, payload, principal=PERSON, idempotency_key="example-second"))
        self.assertEqual(second["error"]["details"]["holding"]["id"], str(again.pk))

    def test_either_press_with_no_playbook_to_apply_it_says_so_and_links_where_one_is_adopted(self):
        from ..app_updates import update_state
        from ..containers.running import running_containers

        self.supply()
        for press, arrange in (("Change approval", lambda: None), ("Apply", self.merged_on_main)):
            with self.subTest(press):
                arrange()
                (app,) = (item for item in running_containers() if item.running.name == "app")
                step = update_state(app).flow.yours
                self.assertEqual((step.title, step.standing.url), (press, reverse("control_plane:playbooks")))
                self.assertIn("No adopted playbook applies app updates", step.detail)

    def test_an_app_built_on_its_host_is_applied_at_main_only_while_changed_since_its_release(self):
        from hq.domains.control_plane.container_tables import standing_cells
        from hq.domains.control_plane.playbook_models import SourceProposal

        from .procedures import commits_scanned
        from .test_containers import built

        self.merged()
        released = {"project": "thumb", "service": "thumb", "image": "example-thumb:local", "running_digest": ""}
        self.worked(stated=receipt(apps=[{**released, "health": "healthy", "result": "ok", "changed": True}]))
        self.container_page("thumb")
        head, dockerfile = "d" * 40, "compose/thumb/Dockerfile"
        history = [{"sha": head, "parents": [MERGED], "apps": ["thumb"]}, {"sha": MERGED, "apps": ["thumb"]}]
        for case, files, tone in (
            ("only its words changed", {dockerfile: "a", "compose/thumb/README.md": "b"}, ""),
            ("what it is built from changed", {dockerfile: "b"}, "attention"),
        ):
            with self.subTest(case):
                SourceProposal.objects.all().delete()
                OperationRequest.objects.filter(action=OperationRequest.Action.SCAN).delete()
                commits_scanned({MERGED: {dockerfile: "a"}, head: files})
                built(head={"sha": head}, history=history)
                page = self.client.get(reverse("control_plane:detail", args=["example-box-thumb"]))
                container = page.context["view"].container
                _known, row = standing_cells(container.item)
                self.assertEqual((update_said(container.item).tone, bool(row.status)), (tone, bool(tone)))
                self.assertEqual(self.act(container) is None, not tone)

        self.client.post(self.act(container).url, {"__retry_key": "example-apply"})
        again = self.applies().last()
        self.assertEqual((again.input["parameters"], again.input["hosts"]), ({"revision": "d" * 40}, [APP]))

    def test_an_applied_update_offers_nothing_until_its_container_is_read_running_an_older_pin(self):
        from django.utils import timezone

        from hq.domains.control_plane.provider_inventory import ProviderInventory

        self.merged()
        self.worked(stated=receipt(apps=[{"project": "app", "result": "ok", "changed": True}]))
        self.assertEqual((self.standing().taken, self.standing().title), (True, "Health check"))
        self.merged_on_main()
        self.assertIsNone(self.act(self.container_page().context["view"].container))

        ProviderInventory.objects.filter(kind="portainer.container").update(observed_at=timezone.now())

        page = self.client.get(reverse("control_plane:detail", args=["example-box-app"]))
        self.assertIsNotNone(self.act(page.context["view"].container))

    def test_an_apply_that_did_not_end_well_never_stands_applied_and_an_app_it_released_stays_released(self):
        from ..app_release_runs import applied_at

        for result, unit, success in (
            ("rolled_back", "exit-code", True),
            ("failed", "exit-code", False),
            ("ok", "exit-code", True),
            ("ok", "exit-code", False),
            # Its start was refused: only the task's own message says so.
            ("ok", "success", False),
        ):
            with self.subTest(result, unit=unit, success=success), transaction.atomic():
                self.merged()
                app = {"project": "app", "result": result, "changed": True}
                events = () if success else stopped("Require the pull released every app", STOPPED)
                # An app is released once every service of it is.
                stated = receipt(ok=result == "ok", unit=unit, apps=[{**app, "service": "web", "result": "ok"}, app])
                self.worked(success=success, events=events, stated=stated)

                standing = self.standing()
                self.assertNotEqual(standing.tone, "good")
                self.assertNotIn("applied", standing.words.lower())
                self.assertEqual(STOPPED in standing.words, unit == "success", standing.words)
                self.assertEqual("exit-code" in standing.words, result == "ok" and unit != "success", standing.words)
                self.assertEqual(applied_at(APP, "app"), MERGED if result == "ok" else "")
                self.assertEqual(ManagedResource.objects.get(kind="github.deployment").spec["state"], "failure")
                transaction.set_rollback(True)


class ChangesSetupTests(TestCase):
    def test_an_approval_that_changes_a_setup_says_its_release_follows_that_and_is_bound_to_it(self):
        from hq.platform.core import seeds
        from hq.platform.core.example_estate.automation import HOST_APPLY
        from hq.platform.core.testing import operator

        from .. import app_release_runs
        from ..approval_review import preview
        from ..automation_adoption import catch_up, operation_registry

        seeds.plant("app-update-changes-setup", operator(username=PERSON.actor))
        catch_up()
        held = ApprovalRequest.objects.get(capability=APPROVE)
        title = operation_registry()[HOST_APPLY].title
        self.assertIn(("Released after", title), [(fact.label, fact.said.text) for fact in preview(held).facts])
        # Without that setup its approval would release the app at once, which nobody read.
        left = {name: each for name, each in operation_registry().items() if name != HOST_APPLY}
        with mock.patch.object(app_release_runs, "operation_registry", lambda: left):
            self.assertEqual(decided(held), ApprovalRequest.State.STALE)


class AheadOfSetupTests(TestCase):
    """A commit an update releases before its machine's setup applied it is
    said so, until that setup applied it or found nothing to change, and never
    where HQ cannot tell."""

    @classmethod
    def setUpTestData(cls):
        from hq.platform.core import seeds
        from hq.platform.core.testing import operator

        seeds.plant("app-update-ahead-of-setup", operator(username=PERSON.actor))

    def setUp(self):
        from ..automation_adoption import catch_up

        catch_up()

    def test_apps_that_move_by_one_commit_are_said_together_and_the_commit_once(self):
        from ..app_releases import APPLIES, UNKNOWN
        from ..app_update_approval import carried_said, release_said

        moves = {"https://example.com/commit/1": "Move the example network"}
        first = {APPLIES: {"example-a": moves, "example-b": moves}, UNKNOWN: {"example-c": "App folder not read"}}
        ((_label, released), *_) = release_said(
            {"commits": {"host-01": first, "host-02": {APPLIES: {"example-d": moves}}}}
        )
        self.assertEqual(
            [str(line).replace("\N{NO-BREAK SPACE}", " ") for line in released.each],
            [
                "example-a and example-b on host-01 and example-d on host-02 · Move the example network",
                "example-c on host-01 · App folder not read",
            ],
        )
        ((_label, applied), *_) = carried_said(first)
        self.assertEqual([commit.detail for commit in applied.each], ["example-a and example-b"])

    def test_a_commit_is_said_ahead_of_its_setup_only_while_hq_knows_the_machine_lacks_it(self):
        from hq.domains.control_plane.playbook_models import SourceProposal
        from hq.platform.core.example_estate.automation import EARLIER_HEAD, NEWEST_HEAD
        from hq.platform.core.example_estate.names import MACHINE

        from ..app_update_approval import reached
        from ..app_updates import app_updates

        setups = OperationRequest.objects.filter(resource__key__endswith="host_apply")
        applied, previewed = setups.exclude(input__has_key="check"), setups.filter(input__check=True)
        in_sync = {"host.recap": [{"host": MACHINE, "ok": 40, "changed": 0, "unreachable": 0, "failed": 0}]}
        at = {"revision": NEWEST_HEAD}

        def said():
            return "setup not applied" in str(reached(app_updates()[0].containers))

        self.assertTrue(said())
        for why, change in {
            "a later run of the setup applied it, on another machine too": lambda: previewed.update(
                input={**applied.get().input, "parameters": at, "hosts": [MACHINE, "other.example.com"]}
            ),
            "a preview found nothing to change": lambda: previewed.update(
                result={"stated": {"readings": {MACHINE: in_sync}}}
            ),
            "the setup never ran there": applied.delete,
            "its last apply is older than the history read": lambda: applied.update(
                input={**applied.get().input, "parameters": {"revision": "0" * 40}}
            ),
            "its parent was never scanned": SourceProposal.objects.filter(revision=EARLIER_HEAD).delete,
        }.items():
            with self.subTest(why), transaction.atomic():
                change()
                self.assertFalse(said())
                transaction.set_rollback(True)
        self.assertTrue(said())

    def test_only_a_setup_whose_paths_take_a_file_of_the_apps_folders_goes_on_to_release_them(self):
        from hq.platform.core.example_estate.automation import HOST_APPLY, NEWEST_HEAD, SETUP_ROLE

        from ..app_release_runs import release_of
        from ..automation_adoption import operation_registry

        setup = operation_registry()[HOST_APPLY]
        for paths, releases in ((setup.paths, True), (("**",), True), ((SETUP_ROLE,), False)):
            with self.subTest(paths):
                found = release_of(setup.model_copy(update={"paths": paths}), NEWEST_HEAD)
                self.assertEqual(bool(found), releases)
