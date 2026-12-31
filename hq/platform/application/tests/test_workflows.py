"""Every workflow's promises, in any order of the events that move it.

An app update moves through GitHub's reads of its pull request, a person's
press, an agent's ask held for a person and decided, the controller's merge,
the worker's apply and the container read after it, while the clock runs on.
Each event comes through the door it comes through in HQ, with a fake GitHub,
worker and clock. After every step that wrote or moved the clock, what the
operator's Notifications, an agent's and the workflow answer are built from keeps
four promises: one row for each instance and each held request, filed with its
work; at most one next action on a row, the reader's only where its group says
so; every press offered opens on its own instance, and nothing else does; and an
instance has ended, or its row says what it waits on, and leaves only once ended for
``OUTCOME_SHOWN``. A broken promise prints the shortest order of events that
breaks it.
"""

import re
from contextlib import nullcontext, suppress
from dataclasses import replace
from datetime import timedelta
from hashlib import sha1
from http import HTTPStatus
from operator import attrgetter
from unittest import mock, skipUnless
from urllib.parse import urlsplit
from uuid import UUID

from django.test import TestCase, tag
from django.urls import resolve
from django.utils import timezone

from hq.domains.control_plane.bridge_actions import ACTIONS
from hq.domains.control_plane.models import (
    ApprovalRequest,
    OperationRequest,
    ProviderConnection,
    WorkflowInstance,
)
from hq.domains.control_plane.observations.caddy import SERVER_KIND
from hq.domains.control_plane.observations.github import PULL_REQUEST_KIND, REPOSITORY_KIND, WORKFLOW_RUN_KIND
from hq.domains.control_plane.provider_adapters.github import DEPLOYMENT_KIND, WRITTEN_BRANCH
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.projects.models import Project
from hq.platform.application.inventory_testing import store
from hq.platform.core import revisions
from hq.platform.core.example_estate.sweep import amend
from hq.platform.core.isolation_testing import forget_this_process
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import declare, one_example, run_ended

from .. import app_update_approval, automation_adoption, resource_operations
from ..approvals import lapse_expired
from ..automation_runs import APPLY as APPLY_PREVIEW, capability_name
from ..capabilities import run_capability
from ..claims import refuse_report, release_lapsed
from ..controller import ControllerReport, claim_next_operation, renew_operation, report_operation
from ..dashboard import readable_notifications
from ..derived_inputs import owed
from ..firewall_change import REMOVE, SET
from ..head_moves_testing import ACCOUNT, github_account_of, move, ran_at
from ..held_answer import pending
from ..instance_rows import close_ended, handed, named_by, rows as every_row, steps_said
from ..instances import OUTCOME_SHOWN, instances, opened
from ..projection import projected, projection_scope
from ..read_requests import ASKED_OF
from ..record_errors import HostRefusal, Refused
from ..repository_forms import SEND, forms_due
from ..resource_operations import follow
from ..security import AGENT_SURFACES, OPERATOR_INTERFACES, Principal, internal_principal, web_principal
from ..site_flow import SITE as SITES
from ..site_loads import folders_moved
from ..site_publish import PUBLISH, REMOVE as REMOVE_SITE
from ..web_writes import RETRY_KEY_FIELD
from ..work_runs import CANCEL, run_url
from .procedures import (
    APP as ELSEWHERE,
    BACK,
    FREE,
    HOST_APPLY,
    MACHINE,
    NEXT_REVISION,
    READY,
    SCHEDULE,
    catalog,
    reported,
)
from .test_app_update_approval import AGENT, APP, APPLY, PERSON, applies, last_pull
from .workflow_orders import (
    CHECKS,
    DECISIONS,
    HEAD,
    HEADS,
    MERGED,
    MOVED,
    OPENINGS,
    PATH,
    REJECT_PREVIEW,
    ROOT,
    SITE,
    Git,
    disk_reading,
    line,
    restart_reading,
    said,
    walk_each,
)
from .workflow_promises import WORKER, Promises, instance_named, pressable, refused_after

try:
    from hypothesis import settings, stateful
    from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule
    from hypothesis.strategies import data, sampled_from
except ImportError:  # pragma: no cover - the image does not carry them
    HYPOTHESIS = False
else:
    HYPOTHESIS = True

CONTROLLER = "controller-example"
APPROVE = "app_update.approve"


# Who asked work, through which door, by which held request, and the instance it is filed in.
_asked = attrgetter("requested_actor", "requested_interface", "requested_person_key", "approval_id", "instance_id")


def _serve(folders: dict[str, dict[str, str]]) -> None:
    """What a sweep reads of each server's Caddy, which runs on its folder of ``folders``."""

    said = {"running": True, "outdated": ""}
    store(SERVER_KIND, *({"connection_ref": server, "installed": held, **said} for server, held in folders.items()))


def _apart(said: dict) -> dict | None:
    """``said``, a run or a pull request as HQ read it, unless it is of what a form's workflow wrote."""

    return None if said["branch"].startswith(WRITTEN_BRANCH) else said


if HYPOTHESIS:

    class Workflows(Promises, RuleBasedStateMachine):
        """HQ with a fake GitHub, worker and clock, and the promises held between them."""

        def __init__(self, test: TestCase):
            super().__init__()
            self.test = test
            self.asked = 0
            self._example = one_example()
            self.clock, self.drawn = self._example.__enter__()
            # What no event of the walk changes, in its place by the time one happens.
            self.fixed = {*vars(self), "fixed"} - {"asked"}
            assert self._written() == (2, 0, 0), f"an example began with another's work: {self._written()}"
            # Signed in afresh: the browser's cookie outlives the rollback, and
            # a session an example timed out would leave the next one signed out.
            test.client.force_login(test.user)
            self.merged = False
            # The head of the playbooks' branch as HQ last read it, and each head the worker scanned.
            self.head, self.scanned = "", set()
            # The playbooks' repository, the commit its machine is at, and what git held as each save was pressed.
            self.git, self.machine, self.saw = Git(), ROOT, {}
            # What each server's Caddy holds of its folder, and each port the machine's ever served the site at, and when.
            self.serves, self.served = self.git.folders, set()
            # The sites it serves of that folder, by name.
            self.stood: dict[str, dict] = {MACHINE: {}, ELSEWHERE: {}}
            # Each move of that branch, newest first, and each commit no person HQ knows merged there.
            self.moves, self.strangers = [], set()
            # Each reader's Notifications as the last step left it, by reader.
            self.notified: dict[str, list] = {}
            # Each press a reader was ever offered, by reader: one no row offers now is stale.
            self.offered: dict[str, set[tuple[str, str]]] = {}
            # Each instance a person pressed or asked in, listed at the last step.
            self.listed: set[UUID] = set()
            # What each press the person was offered was offered holding, by its address: its target and fields.
            self.calls: dict[str, tuple[str, dict]] = {}
            # Where HQ stood as the promises were last judged (``_stands``), None before the first.
            self.judged: tuple | None = None
            # How each run ended whose worker died before HQ heard, as its journal holds it.
            self.journal: dict[str, str] = {}
            # Each call's task that read as ended, by its id, for good.
            self.answered: set[str] = set()
            # Each run and how it stood when workers with no claim to it tried it.
            self.tried: set[tuple[UUID, str, bool]] = set()
            # Each scan a person pressed Adopt on, by its id.
            self.pressed: set[int] = set()
            # Whether it serves the site as HQ was last told, None where HQ stopped before it said what follows.
            self.serving: bool | None = False
            # Each run of a form's workflow, each open pull request of what one wrote, and each commit read passed there.
            self.ran, self.proposed, self.passed = [], [], set()

        def teardown(self):
            self._example.__exit__(None, None, None)

        @initialize(opening=sampled_from(tuple(OPENINGS)))
        def opens_on(self, opening):
            self.promises_hold()
            for event, *given in OPENINGS[opening]:
                getattr(self, event)(*given)
                self.promises_hold()

        # What GitHub and Portainer say.

        @precondition(lambda self: not self.merged)
        @rule(checks=sampled_from(sorted(CHECKS)), head=sampled_from((HEAD, MOVED)))
        def github_reads_the_pull_request(self, checks, head):
            from .test_app_updates import UPDATER, moved, pull
            from .test_github_estate import store as github

            opened = pull(moves=[moved()]) | {"check_runs": CHECKS[checks], "head": head}
            github(compose=["compose/app/compose.yaml"], updater=UPDATER, pull_requests=[opened], **self._branch)
            self._read_forms()

        @precondition(lambda self: self.merged)
        @rule()
        def github_reads_the_merge_on_main(self):
            from .test_app_updates import PINNED
            from .test_github_estate import store as github

            image = {"path": "compose/app/compose.yaml", "service": "app", "image": PINNED}
            github(compose=["compose/app/compose.yaml"], compose_images=[image], **self._branch)
            self._read_forms()
            self.github_reads_the_playbooks_head(self.git.tip)

        @rule(release=sampled_from(("new", "old")))
        def portainer_reads_the_container(self, release):
            from .test_app_updates import PINNED, RUNNING
            from .test_containers import running

            image = PINNED if release == "new" else RUNNING
            store("portainer.container", *[{**running("app", image), "status": "Up 1 minute (healthy)"}])

        # What a person and an agent do.

        @precondition(lambda self: self._presses())
        @rule(data=data())
        def person_presses(self, data):
            """Any one of the presses the rows offer, however many they offer."""

            self._post(data.draw(sampled_from(sorted(self._presses())), label="press"))

        def person_presses_the_first(self, of=""):
            """The first press offered, or the first that names an instance ``of`` a workflow, which starts its work."""

            url, before = min(url for url in self._presses() if instance_named(url).startswith(of)), self._written()
            self._post(url)
            assert self._written() != before, f"{url} was offered and did nothing"

        @precondition(lambda self: self._stale())
        @rule(door=sampled_from(("web", "api")))
        def person_presses_a_stale_link(self, door):
            """A link a row offered once, pressed after from its page, or sent
            as the call it was offered with by the person's API token: the
            instance it names files it only while that instance still offers
            its press."""

            capability, url = min(self._stale())
            try:
                opened(instance_named(url), capability, self.test.person)
            except HostRefusal:
                offers = False
            else:
                offers = True
            before = self._written()
            if door == "api":
                self._call(capability, url)
            else:
                self._post(url)
            assert offers or self._written() == before, f"a press its instance no longer offers wrote work: {url}"

        @rule(asker=sampled_from(("agent", "other_agent")), head=sampled_from((HEAD, MOVED)))
        def agent_asks_to_approve(self, asker, head):
            """Either agent, so one instance may hold a request of each."""

            payload = {"repository": "example/alpha", "number": 7, "head_sha": head}
            self._ask(APPROVE, payload, getattr(self.test, asker))

        @precondition(lambda self: self._held())
        @rule(decides=sampled_from(DECISIONS))
        def person_decides(self, decides):
            held = self._held()[0]
            links = [
                link
                for item in self.notified[self.test.person.actor]
                if held == item["asked"]
                for link in pressable(item)
                if link.capability == decides
            ]
            if links:
                # A refusal's note is its asker's alone to read.
                note = {"note": f"Not now ({self._key()})"} if decides == "approval.reject" else {}
                self._post(links[0].url, **note)

        @precondition(lambda self: self._held())
        @rule()
        def agent_withdraws(self):
            held = pending(principal=self.test.person, limit=None)[0]
            asker = next(
                each for each in (self.test.agent, self.test.other_agent) if each.actor == held.requested_actor
            )
            self._ask("approval.withdraw", {"approval_id": str(held.pk)}, asker)

        # What the controller and the worker do.

        @precondition(lambda self: self._work(OperationRequest.Action.MERGE, OperationRequest.State.QUEUED))
        @rule()
        def controller_claims_the_merge(self):
            self._acting(
                lambda: claim_next_operation(
                    CONTROLLER, capabilities=(("github.pull_request", "merge"),), attempt=self._key()
                )
            )

        @precondition(lambda self: self._held_runs(OperationRequest.Action.MERGE))
        @rule(success=sampled_from((True, False)), breaks=sampled_from((False, True)))
        def controller_reports_the_merge(self, success, breaks=False):
            """The merge's end, followed twice: it queues once the run approved,
            at the commit GitHub made and as who asked, or says why it can't,
            and queues none where GitHub merged nothing, the playbook moved or
            an error of HQ's own ``breaks`` what follows, whose end is recorded all the same."""

            merge = self._held_runs(OperationRequest.Action.MERGE)[0]
            if merge.instance.workflow == "form":
                self._merges_the_form(merge, success)
                return
            applies = OperationRequest.objects.filter(input__operation=APPLY, instance__workflow="app_update")
            before = set(applies.values_list("pk", flat=True))
            if success and MERGED not in self.git.commits:
                self.git.lands(self.git.paths(self.git.tip), MERGED, MERGED)
            assert self.merged or not before, "an update was applied before GitHub merged it"
            revision = next(each.revision for each in self.test.supply.procedures if each.id == APPLY)
            sets_up = bool(self.scanned)
            due = success and handed(merge)["revision"] == revision and not breaks and not sets_up
            status = {"merge_sha": MERGED, "onto": self.git.before(MERGED)} if success else {"refused": "head_moved"}
            report = ControllerReport(success=success, observed_generation=merge.input["generation"], status=status)
            stops = {"side_effect": RuntimeError("example")} if breaks else {"wraps": app_update_approval.release_after}
            with mock.patch.object(app_update_approval, "release_after", **stops):
                self._acting(lambda: report_operation(str(merge.pk), report, controller_id=CONTROLLER))
                self.merged = self.merged or success
                merge.refresh_from_db()
                self._acting(lambda: follow(merge))
            assert merge.completed_at, f"{merge} was reported, and its end is not recorded"
            queued = [run for run in applies if run.pk not in before]
            assert len(queued) <= due, f"a merge that was to queue {int(due)} runs queued {len(queued)}"
            assert success == bool(queued or refused_after(merge) or (success and sets_up)), (
                "a merge alone queues its apply, says why not or leaves it to its machine's setup"
            )
            of = {"operation": APPLY, "revision": revision, "hosts": [APP], "parameters": {"revision": MERGED}}
            for run in queued:
                assert run.input | of == run.input, f"approved {of}, queued {run.input}"
                assert _asked(run) == _asked(merge), f"asked by {_asked(merge)}, queued by {_asked(run)}"

        @rule()
        def worker_arrives(self):
            """The playbook worker's timer starts each worker HQ names: it
            reports what its journal holds, arrives, as its claim notes it,
            and takes the next run waiting, where one does."""

            from ..automation_runs import READ_PROFILE, run_profile
            from ..cadence import WORKER_WORK, note_automation
            from ..controller import waiting_profiles
            from ..playbook_reach import login_profile

            profiles = {READ_PROFILE, *(login_profile(each) for each in self.test.supply.procedures)}
            started = self._acting(lambda: waiting_profiles(tuple(profiles), capabilities=WORKER_WORK))
            for run in OperationRequest.objects.filter(pk__in=self.journal):
                if run.state == OperationRequest.State.QUEUED:
                    # Safe to repeat, so it was put back to run again, and its late report is refused.
                    del self.journal[str(run.pk)]
                    continue
                recent = self.clock.at - run.updated_at < timedelta(hours=1)
                assert run_profile(run) in started or not recent, f"no worker starts for the report of {run}"
                if run_profile(run) in started:
                    self._report(run, self.journal.pop(str(run.pk)))
            for profile in profiles:
                note_automation(profile)
            claims = (("automation.operation", "run"),)
            self._acting(lambda: claim_next_operation(WORKER, capabilities=claims, attempt=self._key()))

        @precondition(lambda self: self._held_runs())
        @rule()
        def worker_renews(self):
            """A run goes on for as long as its worker says so, however late: only a cancel stops it."""

            run = self._held_runs()[0]
            going = self._acting(lambda: renew_operation(str(run.pk), controller_id=WORKER))
            assert going["continue"], f"{run} is told to stop: {going}"

        @precondition(lambda self: self._held_runs())
        @rule(ending=sampled_from(("succeeded", "task_failed")))
        def worker_dies_with_a_report(self, ending):
            """The run ended while HQ was away, and its worker stopped before HQ was back."""

            self.journal[str(self._held_runs()[0].pk)] = ending

        @rule()
        def hq_gives_up_lapsed_work(self):
            """What HQ does before any claim: put back or end the work whose lease ran out."""

            self._acting(lambda: release_lapsed(self.clock.at))

        @precondition(lambda self: self._held_runs())
        @rule(ending=sampled_from(("succeeded", "otherwise", "unstated", "task_failed")))
        def worker_reports_a_run(self, ending):
            """The worker's report of the run it holds, as its playbook states
            what it found: a check, the locks that hold off a restart (one
            blocking ``otherwise``), and the machine's start (long before
            ``otherwise``); the apply, what it released; or nothing, ``unstated``."""

            self._report(self._held_runs()[0], ending)

        @precondition(lambda self: self._held_runs())
        @rule()
        def worker_reports_what_hq_refuses(self):
            """The run did all it was asked, and HQ cannot read its report."""

            run = self._held_runs()[0]
            if run in self._setups_here():
                self.machine = run.input["parameters"]["revision"]
            self._acting(lambda: refuse_report(str(run.pk), "Unread.", controller_id=WORKER))

        def _report(self, run, ending):
            """The report of ``run``, which it then reads as, whatever HQ took it for."""

            given_up = run.completed_at is not None
            told, at = said(run, ending, self.clock.at), run.input.get("parameters", {}).get("revision")
            if run.input["operation"] == HOST_APPLY.id and "stated" in told:
                stated = told["stated"] if at in HEADS else self.git.recap(self.machine, at, ending)
                records = stated["readings"][MACHINE]["host.recap"]
                ran = [each for each in records if each["host"] in run.input["hosts"]]
                told = {"stated": {"readings": {run.input["hosts"][-1]: {"host.recap": ran}}}}
            beside = {each.pk for each in self._setups()}
            self._acting(lambda: run_ended(str(run.pk), WORKER, **told))
            if ending != "task_failed" and run in self._setups_here():
                self.machine = at
            for alone in self._setups().exclude(pk__in=beside):
                self._applied_alone_as_pressed(alone, at)
            run.refresh_from_db()
            failed = ending == "task_failed"
            assert run.state == (OperationRequest.State.FAILED if failed else OperationRequest.State.SUCCEEDED)
            ends = AuditLog.objects.filter(
                object_id=str(run.pk), action__in=(AuditLog.Action.DONE, AuditLog.Action.FAILED)
            )
            assert ends.count() == 1 + given_up, f"{run} was given up: {given_up}, and its log ends {list(ends)}"
            # Each machine has the one connection, named for it.
            reads = "check" in run.input or run.resource.spec["effect"] == "read"
            due = set() if reads else set(run.input["hosts"])
            rows = [row for row in owed() if row.kind == ASKED_OF and row.asked_at >= run.completed_at]
            asked = {row.subject for row in rows}
            assert asked == due, f"{run} may have moved {due}, and its end asked for {asked}"

        # What the machine says of its restart.

        @rule(stands=sampled_from(("waiting", "scheduled", "none", "unread")))
        def machine_reads_its_restart(self, stands):
            """The machine's restart reading, swept: its flag since ``SINCE``,
            with a restart scheduled an hour on, or gone, or not answered."""

            from hq.platform.core.example_estate import doors

            from ..inventory_testing import store
            from ..restart_flow import ask_due
            from ..security import internal_principal

            now = self.clock.at
            if stands == "unread":
                ProviderInventory.objects.filter(kind="host.reboot").update(reachable=False, error="unreachable")
            else:
                store("host.reboot", restart_reading(stands, now), controller_id=MACHINE)
            with doors.controller("sweep"):
                self._acting(lambda: ask_due(("host.reboot",), principal=internal_principal("controller")))

        @rule()
        def agent_asks_to_schedule_the_restart(self):
            self._ask(
                capability_name(SCHEDULE.id), {"hosts": [MACHINE], "parameters": {"restart_schedule_at": "03:00"}}
            )

        @rule()
        def person_runs_a_playbook_no_workflow_takes(self):
            """The person's own run, from its command's page, which nobody has to approve."""

            from ..command_routes import command_url
            from .procedures import RESTART_RUN

            sent = {
                "hosts": [MACHINE],
                "parameters.service": "web",
                RETRY_KEY_FIELD: self._key(),
                "__confirm_effect": "on",
            }
            self._acting(lambda: self.test.client.post(command_url(RESTART_RUN), sent))

        @rule()
        def agent_asks_a_run_no_workflow_takes(self):
            from .procedures import RESTART_RUN, run_payload

            self._ask(RESTART_RUN, run_payload())

        @rule(playbook=sampled_from((APPLY, HOST_APPLY.id)))
        def playbook_adopted_anew(self, playbook):
            """A playbook adopted at a newer revision, the others as they were:
            the one that applies app updates, or the one HQ previews at each head."""

            anew = {"revision": NEXT_REVISION}
            now = self.test.supply.procedures
            self.test.supply(*(each.model_copy(update=anew) if each.id == playbook else each for each in now))

        def playbook_leaves_its_repository(self):
            self.left = self.test.supply.procedures
            self.test.supply(*(each for each in self.left if each.id != HOST_APPLY.id))
            self._acting(close_ended)
            left = every_row().filter(workflow="head_apply").exclude(ended_as="superseded")
            assert not left, f"{list(left)} failed at a playbook that is gone, and did not end superseded"

        def playbook_comes_back(self):
            self.test.supply(*self.left)

        @rule()
        def report_is_stored(self):
            """What HQ does once a report is stored: end what ended."""

            self._acting(close_ended)

        # What a machine's disk says, and the fix pressed from its finding.

        @rule(full=sampled_from((True, False)))
        def machine_reads_its_disk(self, full):
            """The machine's filesystem reading, nearly full or with room,
            then HQ's look at what is open that follows a stored report."""

            from ..inventory_testing import store
            from ..problems import note_open_problems

            store("host.filesystem", disk_reading(full, self.clock.at), controller_id=MACHINE)
            self._acting(note_open_problems)

        @rule()
        def agent_asks_to_free_space(self):
            self._ask(capability_name(FREE.id), {"hosts": [MACHINE], "parameters": {}})

        # The playbooks' branch, its scan, and the preview HQ runs at each head.

        @rule(head=sampled_from(HEADS))
        def github_reads_the_playbooks_head(self, head, by=ACCOUNT):
            """HQ reads the branch's head, and the sweep that read it previews each playbook due."""

            if head != (before := self.head or ROOT):
                self.moves.insert(0, move(before, head, account=by))
            self.head = self.git.tip = head
            amend(REPOSITORY_KIND, change=self._branch, repository="example/alpha")
            self._preview_heads()

        @precondition(lambda self: self.head and self.head not in self.scanned)
        @rule()
        def worker_scans_the_head(self):
            """The worker's scan of the head, asked as HQ reads it, claimed and
            reported with what it read, which a preview waits for."""

            from hq.platform.core import bindings

            from ..automation_runs import READ_PROFILE
            from ..automation_sources import SCAN, queue_scan
            from ..cadence import note_automation
            from ..security import internal_principal

            # The worker that scans is the one that arrived to.
            note_automation(READ_PROFILE)
            hq = internal_principal("controller")
            with bindings.audit_operation(operation=SCAN, principal=hq):
                self._acting(lambda: queue_scan(principal=hq, once=self.head))
            claimed = self._acting(lambda: claim_next_operation(WORKER, capabilities=(("automation.source", "scan"),)))
            assert claimed, f"no scan of {self.head} to claim"
            # The app's folder is among what the setup's paths take, so its release follows the setup.
            files = [{"path": path, "object": named} for path, named in self.git.files(self.head).items()]
            supplied = map(reported, self.test.supply.procedures)
            found = catalog(*supplied, revision=self.head, files=files, repository="example/alpha")
            generation = claimed["resource"]["generation"]
            report = ControllerReport(success=True, observed_generation=generation, catalog=found)
            self._acting(lambda: report_operation(claimed["operation"]["id"], report, controller_id=WORKER))
            self.scanned.add(self.head)
            at_head = [each for each in self._previews() if each.input["parameters"]["revision"] == self.head]
            assert at_head or self.strangers or not self._supplied(), f"{self.head} changes HQ's playbooks unpreviewed"

        @precondition(lambda self: self.scanned)
        @rule(command=sampled_from((automation_adoption.ADOPT, automation_adoption.REJECT)))
        def person_decides_the_scan(self, command):
            """The Playbooks page's own presses, beside the approval of a head."""

            scan = automation_adoption.scan_result()
            if command == automation_adoption.ADOPT:
                self.pressed.add(scan.pk)
            with suppress(HostRefusal):
                self._ask(command, {"proposal": scan.pk}, self.test.person)

        @precondition(lambda self: self._every_preview())
        @rule()
        def person_applies_the_preview(self):
            """The press a preview's page draws, which HQ does not refuse: the
            oldest preview's first, so one a newer replaced that still draws
            it is caught. Where none is drawn, the newest preview's, as a page
            left open since posts it."""

            from ..command_routes import command_url

            drawn = [press for preview in self._every_preview() for press in self._drawn_applies(preview)]
            stale = (command_url(APPLY_PREVIEW), {"operation_id": str(self._every_preview()[-1].pk)})
            url, sends = drawn[0] if drawn else stale
            sent = {**sends, RETRY_KEY_FIELD: self._key(), "__confirm_effect": "on"}
            answer = self._acting(lambda: self.test.client.post(url, sent))
            assert not drawn or answer.status_code == HTTPStatus.FOUND, (
                f"a press a preview's page draws is refused: {answer.context['view'].submit.refusal}"
            )

        @rule()
        def person_previews_a_playbook_no_workflow_takes(self):
            """A preview at no head, applied from its page like any other."""

            from .procedures import RESTART_RUN, run_payload

            self._ask(RESTART_RUN, run_payload(MACHINE, check=True), self.test.person)

        @precondition(lambda self: self._previews())
        @rule()
        def agent_asks_to_apply_the_preview(self):
            self._ask(APPLY_PREVIEW, {"operation_id": str(self._previews()[-1].pk)})

        @precondition(lambda self: self._previews())
        @rule(by=sampled_from(("person", "agent", "other_agent")))
        def preview_is_rejected(self, by):
            """Whoever turns the newest preview down while its page offers to
            apply it, it is refused to who applies it after, saying why."""

            preview, reason = self._previews()[-1], f"Stops the resolver ({self._key()})"
            named, waits = {"operation_id": str(preview.pk)}, self._drawn_applies(preview)
            who = getattr(self.test, by)
            drawn = [
                link.url
                for item in (self.notified[who.actor] if by == "person" else ())
                for link in pressable(item)
                if link.capability == REJECT_PREVIEW
            ]
            if drawn:
                answer = self._post(drawn[0], **named, reason=reason)
                assert answer.status_code == HTTPStatus.FOUND, "a Reject its row draws is refused"
            elif isinstance(said := self._ask(REJECT_PREVIEW, {**named, "reason": reason}, who), Refused):
                assert not waits, f"{who.actor} may not reject {preview}, which waits: {said.said}"
                return
            for asker in (self.test.person, self.test.agent):
                refused = self._ask(APPLY_PREVIEW, named, asker)
                assert isinstance(refused, Refused), f"{asker.actor} applies what {who.actor} rejected: {refused}"
                assert reason in refused.said, f"{asker.actor} is not told why: {refused.said}"

        def _at_the_head(self, hosts=HOST_APPLY.hosts) -> dict:
            return {"hosts": list(hosts), "parameters": self._previews()[-1].input["parameters"]}

        @precondition(lambda self: self._previews())
        @rule()
        def agent_asks_to_run_the_head(self):
            """The other command that applies a head: a run of its playbook, asked by name."""

            self._ask(capability_name(HOST_APPLY.id), self._at_the_head())

        @precondition(lambda self: self._previews())
        @rule(hosts=sampled_from((HOST_APPLY.hosts, (MACHINE,), (ELSEWHERE,))))
        def person_runs_the_head(self, hosts=HOST_APPLY.hosts):
            self._ask(capability_name(HOST_APPLY.id), self._at_the_head(hosts), self.test.person)

        def person_runs_the_playbook_at(self, head):
            """At a commit HQ previewed nothing at, since it changes none of the playbook's files."""

            given = {"hosts": list(HOST_APPLY.hosts), "parameters": {"revision": head}}
            self._ask(capability_name(HOST_APPLY.id), given, self.test.person)

        @precondition(lambda self: self._previews())
        @rule()
        def person_previews_the_head(self):
            self._ask(capability_name(HOST_APPLY.id), {**self._at_the_head(), "check": True}, self.test.person)

        @precondition(lambda self: self.git.before(self.git.tip))
        @rule()
        def person_rolls_back(self):
            self.person_runs_the_playbook_at(self.git.before(self.git.tip))

        @precondition(lambda self: self._work(OperationRequest.Action.RUN, OperationRequest.State.QUEUED))
        @rule()
        def person_cancels_a_run(self):
            run = self._work(OperationRequest.Action.RUN, OperationRequest.State.QUEUED)[-1]
            self._ask(CANCEL, {"operation_id": str(run.pk)}, self.test.person)

        # A path of the machine's firewall, changed in git by HQ or by hand.

        @rule(by=sampled_from(("person", "agent")), how=sampled_from(("port", "reason", "remove", "undo")))
        def path_is_changed(self, by, how):
            """The path pressed otherwise than git holds it, taken out, or left as the commit before had it."""

            path = self.git.paths(self.git.tip).get(PATH) or self.git.paths(ROOT)[PATH]
            sends = {
                "port": path | {"ports": [8443] if path["ports"] == [8080] else [8080]},
                "reason": path | {"reason": f"It fixes #12 for @example ({self._key()})."},
                "remove": None,
                "undo": self.git.paths(self.git.before(self.git.tip) or ROOT).get(PATH),
            }[how]
            named = {"server": MACHINE, "name": PATH}
            self._ask(SET if sends else REMOVE, named | (sends or {}), getattr(self.test, by))

        @precondition(lambda self: self._work(OperationRequest.Action.SAVE, OperationRequest.State.QUEUED))
        @rule(success=sampled_from((True, True, False)), hq=sampled_from(("hears", "hears", "refuses", "breaks")))
        def controller_saves_the_path(self, success, hq="hears"):
            """Its commit on the branch, where git still holds the path as it was asked over, and HQ's
            read of that. HQ ``refuses`` the report, or ``breaks`` as it writes what the commit says."""

            claims = (("github.firewall_path", "save"),)
            says = "hq.platform.application.firewall_change.landing"
            fails = AttributeError("'NoneType' object has no attribute 'spec'")
            breaks = mock.patch(says, side_effect=fails) if hq == "breaks" else nullcontext()
            logs = self.test.assertLogs("severino.operations", "ERROR") if hq == "breaks" else nullcontext()
            waits = self._work(OperationRequest.Action.SAVE, OperationRequest.State.QUEUED)
            with breaks, logs:
                claim = self._acting(lambda: claim_next_operation(CONTROLLER, capabilities=claims, attempt=self._key()))
            if hq == "breaks":
                left = self._work(OperationRequest.Action.SAVE, OperationRequest.State.QUEUED)
                assert claim["operation"] is None, f"HQ cannot say {waits}, and hands it out: {claim}"
                assert not left, f"{left} is offered first at every claim, and HQ cannot say it"
                ends = [OperationRequest.objects.get(pk=each.pk).result["message"] for each in waits]
                assert set(ends) == {resource_operations.BROKE}, f"an error of HQ's own is told as {ends}"
                return
            self._says_itself(claim["input"]["body"])
            save, tip = self._held_runs(OperationRequest.Action.SAVE)[0], self.git.tip
            status = {}
            if success and self.git.paths(tip).get(PATH) == save.input["was"]:
                commit = self.git.lands(self.git.changed(tip, save.input))
                merged = {
                    "at": self.clock.at.isoformat(),
                    "number": 8,
                    "url": "https://github.com/example/alpha/pull/8",
                }
                status = {"merged": {**merged, "commit": commit}, "commit": commit}
            if hq == "refuses":
                named = {"operation": str(save.pk), "controller-id": CONTROLLER}
                report = next(each for each in ACTIONS if each.name == "report")
                with suppress(ValueError):
                    self._acting(lambda: report.serve(named, {"success": "unread"}))
                save.refresh_from_db()
                last = "The change may be in git."
                assert save.result["message"].endswith(last), f"{save} may be in git, and says {save.result}"
            else:
                report = ControllerReport(
                    success=bool(status), observed_generation=save.input["generation"], status=status
                )
                self._acting(lambda: report_operation(str(save.pk), report, controller_id=CONTROLLER))
            self.github_reads_the_playbooks_head(self.git.tip)

        def _says_itself(self, body):
            """The words of its pull request: why the path is open, who asked, and its page, with a
            reason that would mention someone or close an issue held in a code span and split."""

            save = self._held_runs(OperationRequest.Action.SAVE)[0]
            assert save.requested_actor in body, body
            assert body.endswith(f"/jobs/workflows/{save.instance_id}/"), body
            written = save.input["now"] or save.input["was"]
            held = "".join(re.findall("`([^`]*)`", body)).replace("\N{ZERO WIDTH SPACE}", "")
            assert written["reason"] in held, body
            assert not re.search(r"[@#]\w", body), body

        # A form of the same repository's, whose workflow writes a commit.

        @rule(by=sampled_from(("person", "agent")))
        def form_is_sent(self, by):
            given = {"name": "notes", "image": "ghcr.io/example/notes:1", "port": "8090", "size": "small"}
            values = [{"name": name, "value": value} for name, value in given.items()]
            sent = {"repository": "example/alpha", "form": "new-app", "values": values}
            self._ask(SEND, sent, getattr(self.test, by))

        @precondition(lambda self: self._work(OperationRequest.Action.WRITE, OperationRequest.State.QUEUED))
        @rule(success=sampled_from((True, True, False)))
        def controller_writes_the_form(self, success):
            """Its workflow started, in place of its last try, or the commit a run left opened as a pull request."""

            claims = (("github.workflow", "write"),)
            self._acting(lambda: claim_next_operation(CONTROLLER, capabilities=claims, attempt=self._key()))
            write, status = self._held_runs(OperationRequest.Action.WRITE)[0], {}
            branch, url, of = named_by(write)["branch"], "https://github.com/example/alpha", write.input["run"]
            self.proposed = [each for each in self.proposed if each["branch"] != write.input["drops"]]
            if success and not of:
                run = len(self.ran) + 1
                said = {"name": "New app", "event": "workflow_dispatch", "status": "in_progress", "conclusion": ""}
                self.ran = [*self.ran, {"id": run, "branch": branch, **said}]
                status = {"run": run, "run_url": f"{url}/actions/runs/{run}"}
            elif success and self.ran[of - 1]["conclusion"] == "success":
                head = sha1(branch.encode(), usedforsecurity=False).hexdigest()
                status = {"number": 20 + of, "committed": head, "url": f"{url}/pull/{20 + of}", "files": 3}
                at = {"number": 20 + of, "url": status["url"], "head": head, "branch": branch, "base_branch": "main"}
                self.proposed = [*self.proposed, at | {"head_repository": "example/alpha", "changed_files": 3}]
            self._reports(write, bool(status), status)
            self._read_forms()

        @precondition(lambda self: any(not each["conclusion"] for each in self.ran))
        @rule(conclusion=sampled_from(("success", "failure")))
        def github_ends_a_run(self, conclusion):
            ended = {"status": "completed", "conclusion": conclusion}
            self.ran = [each if each["conclusion"] else each | ended for each in self.ran]
            self._read_forms()

        @precondition(lambda self: self.proposed)
        @rule(checks=sampled_from(sorted(CHECKS)))
        def github_checks_the_form(self, checks):
            self.proposed = [each | {"check_runs": CHECKS[checks]} for each in self.proposed]
            self.passed |= {each["head"] for each in self.proposed if checks == "passing"}
            self._read_forms()

        def _merges_the_form(self, merge, success):
            """What it wrote on the branch, a file of the setup among it, so the head it makes is previewed."""

            status = {"refused": "head_moved"}
            if success:
                self.proposed = [each for each in self.proposed if each["head"] != merge.input["head_sha"]]
                status = {"onto": self.git.tip, "merge_sha": self.git.lands(self.git.paths(self.git.tip), self._key())}
            self._reports(merge, success, status)
            self._read_forms()
            self.github_reads_the_playbooks_head(self.git.tip)

        def _reports(self, work, success, status):
            report = ControllerReport(success=success, observed_generation=work.input["generation"], status=status)
            self._acting(lambda: report_operation(str(work.pk), report, controller_id=CONTROLLER))

        def _read_forms(self):
            """A sweep's read of the runs and pull requests of what the forms' workflows wrote."""

            named = {"connection_ref": "github", "repository": "example/alpha"}
            for kind, held in ((WORKFLOW_RUN_KIND, self.ran), (PULL_REQUEST_KIND, self.proposed)):
                amend(kind, *(named | each for each in held), change=_apart)
            self._acting(lambda: forms_due((REPOSITORY_KIND,)))

        # A site of the machine's Caddy, a line of its folder in git.

        @rule(by=sampled_from(("person", "agent")), how=sampled_from(("publish", "remove", "undo")))
        def site_is_changed(self, by, how):
            """The site put at another port, taken out, or left as its page's Undo has it, where that offers one."""

            site = {"hostname": SITE, "server": MACHINE, "upstream": "3001" if SITE not in self.git.sites else "3002"}
            command, sends = (PUBLISH, site) if how == "publish" else (REMOVE_SITE, {"hostname": SITE})
            if how == "undo":
                row = every_row().filter(workflow=SITES.name, key=SITE).last()
                back = row and SITES.takes_back and SITES.takes_back(row)
                press = SITES.once_ended(row) if back or (row and row.ended_at) else None
                if press is None:
                    return
                command, sends = press.capability, dict(press.given)
            self._ask(command, sends, getattr(self.test, by))

        @rule(server=sampled_from((MACHINE, ELSEWHERE)))
        def a_caddyfile_lands(self, server=MACHINE):
            """Someone's own change of what every site of ``server`` is served by."""

            self.git.caddyfiles[server] = f"{int(self.git.caddyfiles[server], 16) + 1:040x}"
            self._read_sites()

        @precondition(lambda self: self.git.sites)
        @rule(takes=sampled_from((True, False)))
        def a_merge_changes_the_site(self, takes):
            """Someone's own: whom the site lets in, which ``takes`` its line from the server, or its note alone."""

            site = self.git.sites[SITE]
            other = {"snippet": "sso" if site["snippet"] == "app" else "app"} if takes else {"note": self._key()}
            self.git.sites = {SITE: {**site, **other}}
            self._read_sites()

        def every_server_holds_git(self):
            """Where an opening that settled ends: no server is left behind its folder."""

            assert self.serves == self.git.folders, f"{self.serves}, and git holds {self.git.folders}"

        @rule(read=sampled_from((True, False)))
        def the_caddyfile_goes_back(self, read):
            """That change reverted in git to the one the machine serves by, which HQ may not have ``read`` yet."""

            self.git.caddyfiles[MACHINE] = self.serves[MACHINE]["caddyfile"]
            if read:
                self._read_sites()

        @precondition(lambda self: self._work(OperationRequest.Action.PUBLISH, OperationRequest.State.QUEUED))
        @rule()
        def the_folder_is_read_again(self):
            """A sweep's read that finds what the last one did, whatever ran on the machine since."""

            self._read_sites()

        @rule()
        def controller_takes_a_publish(self):
            """The next one claimed, which has said nothing yet."""

            if not self._work(OperationRequest.Action.PUBLISH, OperationRequest.State.CLAIMED):
                claims = (("caddy.route", "publish"),)
                self._acting(lambda: claim_next_operation(CONTROLLER, capabilities=claims, attempt=self._key()))

        @rule(ends=sampled_from(("loads", "loads", "refuses", "unreachable")))
        def controller_publishes(self, ends):
            """The line merged where git still holds it as it was asked over, and the server's word of the
            folder: it ``loads`` that, waits for approval of what that takes from it, or refuses it and
            has the line put back. One HQ has it compare alone waits, and loads nothing.
            One that ``forgets`` is a report HQ stopped in before it said what follows."""

            self.controller_takes_a_publish()
            if not (taken := self._work(OperationRequest.Action.PUBLISH, OperationRequest.State.CLAIMED)):
                return  # A run has the machine.
            work, server = taken[0], taken[0].input["server"]
            was, now, at = work.input["was"], work.input["now"], self.clock.at.isoformat()
            status, before, url = {}, dict(self.git.sites), "https://github.com/example/alpha/pull/9"
            if was != now and self.git.sites.get(SITE) == was:
                self.git.sites = {SITE: now} if now else {}
                # Of no other's name: the branch's own are counted (``Git.lands``).
                commit = sha1(self._key().encode(), usedforsecurity=False).hexdigest()
                status["merged"] = {"at": at, "number": 9, "url": url, "commit": commit}
            folder, held = self.git.folders[server], self.serves[server]
            sites, stood = self.git.sites_of(server), self.stood[server]
            waits_for = self.git.waits_for(server, held["caddyfile"], stood)
            # A change asked in HQ is approved there, where the server holds the site as it was asked over.
            alike = was != now and folder["caddyfile"] == held["caddyfile"]
            own = alike and (line(stood.get(SITE)), line(sites.get(SITE))) == (line(was), line(now))
            if own or waits_for == work.input["approved"]:
                waits_for = ""
            if work.input.get("compares") and folder != held:
                waits_for, ends = waits_for or folder["caddyfile"], "loads" if ends == "refuses" else ends
            if ends != "unreachable":
                status["judged"] = folder
            if ends == "refuses":
                status["refused"] = {"file": "Caddyfile", "line": 1, "said": "it does not adapt"}
                if "merged" in status:
                    self.git.sites = before
                    status["put_back"] = status["merged"]
            elif ends != "unreachable" and waits_for:
                changes = {"was": None, "now": {"caddyfile": "", "sites": ""}}
                status |= {"waits_for": waits_for, "changes": changes}
            elif ends != "unreachable":
                answered = [{"name": name, "answers": True} for name in sites]
                status |= {"applied": {"at": at}, "answered": {"at": at, "sites": answered}}
                self.serves, self.stood = {**self.serves, server: folder}, {**self.stood, server: dict(sites)}
                if server == MACHINE:
                    self.served |= {(site["upstream"], self.clock.at) for site in self.git.sites.values()}
                    self.serving = SITE in self.git.sites if ends == "loads" else None
            success = ends in ("loads", "forgets")
            report = ControllerReport(
                success=success,
                observed_generation=work.input["generation"],
                status=status,
                message="" if success else "It did not load it",
            )
            forgets = mock.patch(f"{resource_operations.__name__}.follow") if ends == "forgets" else nullcontext()
            with forgets:
                self._acting(lambda: report_operation(str(work.pk), report, controller_id=CONTROLLER))
            if ends != "forgets":
                self._read_sites()

        @precondition(lambda self: self._work(OperationRequest.Action.PUBLISH, OperationRequest.State.QUEUED))
        @rule()
        def person_cancels_the_publish(self):
            run = self._work(OperationRequest.Action.PUBLISH, OperationRequest.State.QUEUED)[-1]
            self._ask(CANCEL, {"operation_id": str(run.pk)}, self.test.person)

        @precondition(lambda self: self._names())
        @rule()
        def controller_settles_a_name(self):
            work = self._names()[0]
            claims = ((work.resource.kind, work.action),)
            self._acting(lambda: claim_next_operation(CONTROLLER, capabilities=claims, attempt=self._key()))
            report = ControllerReport(success=True, observed_generation=work.input["generation"], status={})
            self._acting(lambda: report_operation(str(work.pk), report, controller_id=CONTROLLER))

        @staticmethod
        def _names() -> list[OperationRequest]:
            """The work that writes or takes away a name, not yet claimed."""

            queued = OperationRequest.objects.filter(state=OperationRequest.State.QUEUED)
            return list(queued.filter(resource__kind="adguard.rewrite").order_by("created_at"))

        def _read_sites(self):
            """A sweep's read of the folder in git and of what the server holds of it."""

            amend(REPOSITORY_KIND, change={**self.git.record, "read_at": self.clock.at.isoformat()})
            _serve(self.serves)
            self._acting(lambda: folders_moved((REPOSITORY_KIND,), principal=internal_principal("controller")))

        @precondition(lambda self: self.head)
        @rule(changes=sampled_from(("more", "path")))
        def a_commit_lands(self, changes):
            """Someone's own, of another file the playbook reads or of the path by hand."""

            paths = self.git.paths(self.git.tip)
            if changes == "path":
                paths = {PATH: {**self.git.paths(ROOT)[PATH], "ports": [len(self.git.commits)]}}
            self.git.lands(paths, self._key() if changes == "more" else "")
            self.github_reads_the_playbooks_head(self.git.tip)

        @precondition(lambda self: self.head)
        @rule()
        def a_merge_no_person_made_lands(self):
            """Merged as an app, with nobody's decision in HQ behind it."""

            self.git.lands(self.git.paths(self.git.tip), self._key())
            self.strangers.add(self.git.tip)
            self.github_reads_the_playbooks_head(self.git.tip, "1000001")

        @property
        def _branch(self) -> dict:
            """What a read of the playbooks' repository holds of it, its branch at the head HQ last read."""

            return {**self.git.record, "head": {"sha": self.head or ROOT}, "moves": self.moves[:30]}

        # The clock.

        @rule(minutes=sampled_from((1, 16, 6 * 60, 25 * 60)))
        def time_passes(self, minutes):
            self.clock.shift(timedelta(minutes=minutes))
            # The hourly sweep that marks a request past its window lapsed.
            lapse_expired()

        # The promises.

        @invariant()
        def promises_hold(self):
            if self._stands() == self.judged:
                return
            for save in OperationRequest.objects.filter(action=OperationRequest.Action.SAVE):
                self.saw.setdefault(save.pk, self.git.tip)
            with projection_scope():
                listed = instances()
                for reader in (self.test.person, self.test.agent):
                    notified = readable_notifications(reader)
                    offered = self._one_row_each(reader, notified, listed)
                    self._one_next_action(reader, notified)
                    self._presses_open_their_instance(reader, notified)
                    self.offered.setdefault(reader.actor, set()).update(offered)
                    if reader is self.test.person:
                        self._a_commit_is_approved_once(offered)
                        self._each_says_what_it_waits_on(listed, notified)
                    self.notified[reader.actor] = notified
                self.listed = {each.row.pk for each in listed.values()}
                self._presses_wait_their_turn()
                self._a_head_is_applied_once()
                self._a_rejected_head_waits_on_nobody()
                self._only_a_person_previews_a_strangers_head()
                self._a_head_names_each_server_that_loaded()
                self._one_head_waits_for_each_playbook()
                self._a_person_decides_what_is_adopted()
                self._an_applied_head_is_previewed_no_more()
                self._the_playbooks_page_adopts_what_waits()
                self._no_failure_outlives_its_work_done_again()
                self._holds_are_their_askers(listed)
                self._an_app_is_released_by_its_setup()
                self._a_record_made_for_work_goes_with_it()
                self._a_path_is_never_left_locked()
                self._a_path_is_applied_by_its_own_machine()
                self._a_site_is_never_left_locked()
                self._a_name_is_a_served_sites()
                self._a_form_lands_only_what_passed()
            self._calls_are_answered_once_their_work_ended()
            self._runs_are_their_claimants()
            self.judged = self._stands()

        # Reading HQ.

        def _stands(self) -> tuple:
            """Everything the promises are read from: each table's revision,
            the clock and the playbooks supplied."""

            return revisions.read(), self.clock.at, automation_adoption.generation()

        def _presses(self) -> set[str]:
            """Each press the operator's rows offered as the last step left them, by its address."""

            return {
                link.url
                for item in self.notified.get(self.test.person.actor, ())
                for link in pressable(item)
                if link.capability not in (*DECISIONS, REJECT_PREVIEW)
            }

        def _stale(self) -> set[tuple[str, str]]:
            """Each press, by its command and address, a row once offered the operator and offers no more."""

            ever = self.offered.get(self.test.person.actor, set())
            return {(capability, url) for capability, url in ever if instance_named(url) and url not in self._presses()}

        def _held(self) -> list[str]:
            return [str(held.pk) for held in pending(principal=self.test.person, limit=None)]

        def _held_runs(self, action: str = OperationRequest.Action.RUN) -> list[OperationRequest]:
            """The work of ``action`` its claimant has yet to report, its lease run out or not, but what a dead worker's journal holds."""

            held = OperationRequest.objects.filter(action=action).exclude(claim_attempt="")
            return list(held.exclude(pk__in=self.journal).order_by("created_at"))

        @staticmethod
        def _filed():
            """All work but an apply's own ask of its deployment on GitHub, a part of the apply's step filed in nothing."""

            return OperationRequest.objects.exclude(resource__kind=DEPLOYMENT_KIND)

        def _asked_work(self) -> list[OperationRequest]:
            """The work a person or an agent asked that has not ended, or that
            ended, or was settled by a later step, within ``OUTCOME_SHOWN``."""

            def ended(work):
                own = work.completed_at or self._lapsed(work)
                said = steps_said(work.instance) if work.instance is not None else ()
                return own and max([own, *(step.ended for step in said if step.ended)])

            asked = self._filed().filter(requested_interface__in=OPERATOR_INTERFACES | AGENT_SURFACES)
            return [work for work in asked if (end := ended(work)) is None or self.clock.at - end < OUTCOME_SHOWN]

        @staticmethod
        def _listed(work: OperationRequest, listed) -> bool:
            return any(each.row.pk == work.instance_id for each in listed.values())

        def _lapsed(self, work: OperationRequest):
            """When the lease of ``work``'s claim ran out, None while it holds or nothing claimed it."""

            lease = work.lease
            return lease.expires_at if lease is not None and lease.expires_at <= self.clock.at else None

        @staticmethod
        @projected
        def _previews() -> list[OperationRequest]:
            """Each preview of the playbook HQ previews at each head, oldest first."""

            runs = OperationRequest.objects.filter(input__operation=HOST_APPLY.id, input__check=True)
            return list(runs.order_by("created_at"))

        @staticmethod
        def _setups():
            """Each run that acts of the playbook HQ previews at each head."""

            return OperationRequest.objects.filter(input__operation=HOST_APPLY.id).exclude(input__has_key="check")

        def _setups_here(self):
            """Each of those on the machine whose firewall it is, and not on another alone."""

            return self._setups().filter(hosts__host=MACHINE)

        def _supplied(self) -> bool:
            """Whether the playbook HQ previews at each head is in its repository."""

            return any(each.id == HOST_APPLY.id for each in self.test.supply.procedures)

        @staticmethod
        def _every_preview() -> list[OperationRequest]:
            """Each preview, of any playbook, oldest first."""

            return list(OperationRequest.objects.filter(input__check=True).order_by("created_at"))

        def _drawn_applies(self, preview: OperationRequest) -> list[tuple[str, dict[str, str]]]:
            """Each press the page of ``preview`` draws that applies it, by its address and what it posts."""

            from ..command_routes import command_url

            # The clock may have moved past the session's end.
            self.test.client.force_login(self.test.user)
            page = self.test.client.get(run_url(str(preview.pk)))
            return [
                (action.url, dict(action.sends))
                for action in page.context["page"].actions
                if action.sends.get("operation_id")
                and not action.refusal
                and urlsplit(action.url).path == urlsplit(command_url(APPLY_PREVIEW)).path
            ]

        def _preview_heads(self):
            from ..automation_heads import preview_heads

            self._acting(preview_heads)

        @staticmethod
        def _work(action, state) -> list[OperationRequest]:
            return list(OperationRequest.objects.filter(action=action, state=state).order_by("created_at"))

        @staticmethod
        def _written() -> tuple[int, int, int]:
            return (OperationRequest.objects.count(), ApprovalRequest.objects.count(), WorkflowInstance.objects.count())

        # Acting through a door.

        def _key(self) -> str:
            self.asked += 1
            return f"example-{self.asked}"

        def _acting(self, act):
            # No two acts that change a row are at one moment, so the newest work is one;
            # after one that changed none, HQ stands where it was last judged.
            stood = self._stands()
            self.clock.shift(timedelta(seconds=1))
            with self.test.captureOnCommitCallbacks(execute=True):
                answer = act()
            if self._stands()[0] == stood[0]:
                self.clock.at = stood[1]
            return answer

        def _ask(self, capability: str, payload: dict, asker: Principal | None = None, **named):
            """A call of ``capability`` by an agent's credential, or ``asker``'s."""

            asks = {"principal": asker or self.test.agent, "idempotency_key": self._key()}
            return self._acting(lambda: run_capability(capability, payload, **asks, **named))

        def _call(self, capability: str, url: str):
            """The press at ``url`` as the person's API token sends it: the
            call it was offered with, naming the instance its address names."""

            from ..security import API_INTERFACE
            from ..sequence_reads import _call as call_of

            target, held = self.calls.get(url, ("", {}))
            call = call_of(held or target or {}, instance_named(url))
            payload = call.get("payload", {})
            if capability == capability_name(SCHEDULE.id):
                payload = {**payload, "parameters": {"restart_schedule_at": "03:00"}}
            named = {"target": call.get("target"), "instance": call.get("instance")}
            return self._ask(capability, payload, replace(self.test.person, interface=API_INTERFACE), **named)

        def _post(self, url: str, **given: str):
            """``url`` pressed as the person's browser presses it: a control
            posts alone, and a form posts what it opens holding, confirmed."""

            sent = {RETRY_KEY_FIELD: self._key(), "__confirm_effect": "on", **given}
            if (route := resolve(urlsplit(url).path)).url_name == "playbooks_adopt":
                self.pressed.add(route.kwargs["proposal"])
            elif route.url_name == "caddyfiles_approve":
                # Its page sends the files it shows.
                sent |= self.calls[url][1]
            if (name := instance_named(url)) and url.startswith("/commands/"):
                capability = urlsplit(url).path.strip("/").split("/")[-1]
                try:
                    held = opened(name, capability, self.test.person)
                except HostRefusal:
                    held = {}
                sent |= held
                sent |= (
                    {"parameters.restart_schedule_at": "03:00"} if capability == capability_name(SCHEDULE.id) else {}
                )
            return self._acting(lambda: self.test.client.post(url, sent))


@tag("walk")
@skipUnless(HYPOTHESIS, "hypothesis is a development tool")
class WorkflowTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model

        from hq.platform.core.testing import managing_everything, operator

        from ..machines import Machine
        from .procedures import Supply, manifest
        from .test_app_updates import arranged, moved, pull

        super().setUp()
        managing_everything()
        github_account_of(operator(self.client, username=PERSON.actor))
        # The apps' repository holds the playbooks' heads, each of which changes the app.
        arranged(pull(moves=[moved()]), head={"sha": ROOT}, **Git().record)
        # The one that sets the machine up alone reads its firewall.
        others = (applies(hosts=(APP, ELSEWHERE)), SCHEDULE, READY, BACK, FREE, manifest())
        apart = {"paths": ("**", "!firewall/**")}
        self.supply = Supply(self, HOST_APPLY, *(each.model_copy(update=apart) for each in others))
        self.supply.machines = (*self.supply.machines, Machine(APP))
        for name in {MACHINE, *(each.name for each in self.supply.machines)}:
            ProviderConnection.objects.create(
                connection_ref=name, provider="ssh", endpoint=f"{name}:22", observed_at=timezone.now()
            )
        # What the machine ran before any of it: its app, released at the commit it is at.
        last_pull("app", revision=ROOT, ago=timedelta(days=3))
        # A run of the setup began there too, from which who moved the branch since is read.
        ran_at(HOST_APPLY.id, ROOT, state=OperationRequest.State.CANCELLED)
        self.user = get_user_model().objects.get(username=PERSON.actor)
        self.person = web_principal(self.user)
        self.agent = AGENT
        self.other_agent = replace(AGENT, actor="example-other-agent")
        # A provider nobody connected, asked on every sweep: what HQ never reads holds nothing open.
        url = "https://github.com/example/alpha"
        Project.objects.create(name="Example", slug="example", repository_url=url, dependency_updates=True)
        _serve(Git().folders)
        # HQ writes names in the site's domain, since it wrote one there.
        declare("example-name", "adguard.rewrite", {"domain": "other.example.com", "answer": "192.0.2.10"})
        ProviderInventory.objects.create(
            controller_id="controller-example", kind="calendar.feed", connected=False, observed_at=timezone.now()
        )
        # What the promises read of the estate every example opens on, stored
        # before any of them writes, so each is served it.
        forget_this_process()
        automation_adoption.catch_up()
        with projection_scope():
            instances()
            for reader in (self.person, self.agent, self.other_agent):
                readable_notifications(reader)

    def test_every_order_of_a_workflow_keeps_its_promises(self):
        # Each opening is walked every time, whatever the examples draw.
        walk = Workflows(self)
        walk.promises_hold()
        walk_each(walk)
        walk.teardown()
        # The weekly run searches (fuzz.yml); any other draws a few orders, the
        # same ones on CI. What must always be caught has an opening.
        drawn = settings(max_examples=200 if settings.get_current_profile_name() == "search" else 5, deadline=None)
        stateful.run_state_machine_as_test(lambda: Workflows(self), settings=drawn)
