"""Every workflow's promises, in any order of the events that move it.

An app update moves through GitHub's reads of its pull request, a person's
press, an agent's ask held for a person and decided, the controller's merge,
the worker's apply and the container read after it, while the clock runs on.
Each event comes through the door it comes through in HQ, with a fake GitHub,
worker and clock. After every step that wrote or moved the clock, what the
operator's Needs you, an agent's and the workflow answer are built from keeps
four promises: one row for each instance and each held request, filed with its
work; at most one next action on a row, the reader's only where its group says
so; every press offered opens on its own instance, and nothing else does; and an
instance has ended, or its row says what it waits on, and leaves only once ended for
``OUTCOME_SHOWN``. A broken promise prints the shortest order of events that
breaks it.
"""

import json
from collections import Counter
from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
from operator import attrgetter
from unittest import mock, skipUnless
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from django.db import transaction
from django.db.models import F
from django.test import TestCase, tag

from hq.domains.control_plane.models import ApprovalRequest, ApprovalState, OperationRequest, WorkflowInstance
from hq.domains.control_plane.provider_adapters.github import DEPLOYMENT_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.inventory_testing import store
from hq.platform.core.database import read_version
from hq.platform.core.example_estate.automation import numbered
from hq.platform.core.isolation_testing import forget_this_process
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import run_ended

from .. import automation_adoption, automation_heads
from ..action_links import READ_NOW_CAPABILITY
from ..approvals import lapse_expired
from ..automation_runs import APPLY as APPLY_PREVIEW, NEVER_STARTED, applying, capability_name, resource_key
from ..capabilities import run_capability
from ..controller import ControllerReport, claim_next_operation, release_lapsed, renew_operation, report_operation
from ..dashboard import readable_queue
from ..decisions import Doing, decision, doing
from ..derivation_testing import frozen
from ..github_estate_testing import check_runs
from ..held_answer import pending
from ..instance_rows import asker, close_ended, handed, newest, rows as every_row, steps_said, under_way, way
from ..instances import OUTCOME_SHOWN, filed_for, instances, opened
from ..projection import projection_scope
from ..record_errors import HostRefusal, RecordNotFound
from ..resource_operations import follow, refusal
from ..security import AGENT_SURFACES, OPERATOR_INTERFACES, Principal, web_principal
from ..sequence_reads import addressed, get_sequence, list_sequences
from ..sequence_steps import INSTANCE, PERSON as BY_PERSON, Sequence
from ..sequences import named as named_spec
from ..web_writes import RETRY_KEY_FIELD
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
from .test_app_update_approval import AGENT, APP, APPLY, PERSON, applies, receipt

try:
    from hypothesis import settings, stateful
    from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule
    from hypothesis.strategies import data, sampled_from
except ImportError:  # pragma: no cover - the image does not carry them
    HYPOTHESIS = False
else:
    HYPOTHESIS = True

CONTROLLER = "controller-example"
WORKER = "worker-example"
APPROVE = "app_update.approve"
HEAD, MOVED, MERGED = "f" * 40, "e" * 40, "c" * 40
CHECKS = {
    "passing": check_runs(scan="success"),
    "running": check_runs(scan=""),
    "failing": check_runs(scan="failure"),
}
# The heads of the playbooks' branch HQ reads, each changing the file the previewed playbook runs.
HEADS = ("a" * 40, "b" * 40)
GIB = 1 << 30

# A held request's decisions, which a row offers beside each other as its one next action.
_DECISIONS = ("approval.approve", "approval.reject")


def _ended(sequence) -> bool:
    """Whether nothing is left to move: every step done, or one failed that no press of the person's takes on."""

    at = sequence.at
    return at is None or (at.standing.state == "failed" and sequence.next is None)


# When the machine's restart flag was written: one waiting period, one restart.
SINCE = "2026-01-01T03:00:00Z"


def _stamp(moment) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _boot(now, long_ago: bool) -> dict:
    """What a check of the machine's start states: up a minute, or since long before its flag."""

    up = timedelta(days=400) if long_ago else timedelta(minutes=1)
    boot = {"system_state": "running", "came_back": True, "units_failed": [], "oom_kills": 0}
    return {"readings": {MACHINE: {"host.boot": [{**boot, "uptime_seconds": int(up.total_seconds())}]}}}


def recap(changed: int) -> dict:
    """What a play states it changed on the machine, or would in check mode."""

    return {
        "readings": {
            MACHINE: {"host.recap": [{"host": MACHINE, "ok": 9, "changed": changed, "unreachable": 0, "failed": 0}]}
        }
    }


def _released() -> dict:
    return receipt(apps=[{"project": "app", "result": "ok", "changed": True}])


# Who asked work, through which door, by which held request, and the instance it is filed in.
_asked = attrgetter("requested_actor", "requested_interface", "requested_person_key", "approval_id", "instance_id")


def _usable(item):
    """Each command a row offers its reader to run now."""

    return [link for link in decision(item)["actions"] if link.capability and not link.refusal]


def _named(url: str) -> str:
    """The instance a press's address names, "" for none."""

    return next(iter(parse_qs(urlsplit(url).query).get(INSTANCE, ())), "")


def _way(name: str, reader: Principal) -> Sequence | None:
    """The way of the instance ``name`` as ``reader`` may read it, or of its subject while no work is filed in it."""

    try:
        return addressed(name, reader).way
    except RecordNotFound:
        return None


def _altered(call):
    """``call`` naming something else in each thing it names, one at a time."""

    if isinstance(call, str):
        return ["example-forged"]
    return [
        {**call, field: ["example-forged"] if isinstance(value, list) else "example-forged"}
        for field, value in call.items()
    ]


# Where an example opens: events of the walk's own, each with what it is given, in
# an order the walk alone seldom takes, so each promise is asked where it could break.
OPENINGS = {
    "nothing asked": (),
    "an agent's apply of a head and its run of the playbook there, applied by a person": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_apply_the_preview",),
        ("agent_asks_to_run_the_head",),
        ("person_applies_the_preview",),
    ),
    "a head applied by a person's own run of its playbook": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_apply_the_preview",),
        ("person_runs_the_head",),
        ("person_applies_the_preview",),
    ),
    "a merge refused": (
        ("github_reads_the_pull_request", "passing", HEAD),
        ("person_presses_the_first",),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", False),
        ("time_passes", 16),
    ),
    "an agent's update whose merge was refused, pressed again by a person": (
        ("github_reads_the_pull_request", "passing", HEAD),
        ("agent_asks_to_approve", "agent", HEAD),
        ("person_decides", _DECISIONS[0]),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", False),
        ("person_presses_the_first", "app_update:"),
    ),
    # Its pull request is unread past its reading's age as the merge's controller goes quiet.
    "a merge whose controller went quiet while HQ read nothing": (
        ("github_reads_the_pull_request", "passing", HEAD),
        ("agent_asks_to_approve", "agent", HEAD),
        ("person_decides", _DECISIONS[0]),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", False),
        ("person_presses_the_first", "app_update:"),
        ("time_passes", 25 * 60),
        ("controller_claims_the_merge",),
        ("time_passes", 16),
    ),
    "an agent's update approved, merged and applied": (
        ("agent_asks_to_approve", "agent", HEAD),
        ("person_decides", _DECISIONS[0]),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", True),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
    ),
    "a merge whose playbook was adopted anew before it landed": (
        ("person_presses_the_first",),
        ("controller_claims_the_merge",),
        ("playbook_adopted_anew", APPLY),
        ("controller_reports_the_merge", True),
    ),
    # The machine is unread past its reading's age with a restart left to schedule.
    "a restart that waited again while HQ read nothing": (
        ("machine_reads_its_restart", "waiting"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_schedule_the_restart",),
        ("machine_reads_its_restart", "none"),
        ("time_passes", 25 * 60),
        ("machine_reads_its_restart", "waiting"),
        ("agent_asks_to_schedule_the_restart",),
        ("worker_arrives",),
        ("time_passes", 25 * 60),
    ),
    "a restart whose machine went unread among other work": (
        ("machine_reads_its_restart", "waiting"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_schedule_the_restart",),
        ("machine_reads_its_restart", "none"),
        ("time_passes", 25 * 60),
        ("agent_asks_a_run_no_workflow_takes",),
        ("agent_asks_a_run_no_workflow_takes",),
        ("agent_asks_a_run_no_workflow_takes",),
        ("agent_asks_to_free_space",),
        ("agent_asks_a_run_no_workflow_takes",),
        ("machine_reads_its_restart", "waiting"),
        ("agent_asks_a_run_no_workflow_takes",),
        ("person_runs_a_playbook_no_workflow_takes",),
        ("agent_asks_to_schedule_the_restart",),
        ("portainer_reads_the_container", "new"),
        ("worker_arrives",),
        ("agent_asks_a_run_no_workflow_takes",),
        ("agent_asks_a_run_no_workflow_takes",),
        ("time_passes", 25 * 60),
    ),
    "a finding that came back, whose request is taken back": (
        ("machine_reads_its_disk", True),
        ("person_presses_the_first", "finding_run:"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("time_passes", 16),
        ("machine_reads_its_disk", False),
        ("report_is_stored",),
        ("machine_reads_its_disk", True),
        ("agent_asks_to_free_space",),
        ("agent_withdraws",),
        ("time_passes", 16),
    ),
    "a run whose worker went quiet, ended by the next to arrive": (
        ("person_runs_a_playbook_no_workflow_takes",),
        ("worker_arrives",),
        ("time_passes", 6 * 60),
        ("report_is_stored",),
        ("worker_arrives",),
    ),
    "a run whose worker died with its end untold, given up on by another's claim": (
        ("person_runs_a_playbook_no_workflow_takes",),
        ("worker_arrives",),
        ("worker_dies_with_a_report", "succeeded"),
        ("time_passes", 16),
        ("worker_arrives",),
    ),
    "an update applied while HQ gave its run up": (
        ("agent_asks_to_approve", "agent", HEAD),
        ("person_decides", _DECISIONS[0]),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", True),
        ("worker_arrives",),
        ("time_passes", 16),
        ("hq_gives_up_lapsed_work",),
        ("worker_reports_a_run", "succeeded"),
    ),
    "a head applied, then the apps it changes released": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_apply_the_preview",),
        ("person_decides", _DECISIONS[0]),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
    ),
    "an approved apply whose worker went quiet, then a newer head": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_apply_the_preview",),
        ("person_decides", _DECISIONS[0]),
        ("worker_arrives",),
        ("time_passes", 25 * 60),
        ("github_reads_the_playbooks_head", HEADS[1]),
        ("worker_scans_the_head",),
    ),
}

if HYPOTHESIS:

    class Workflows(RuleBasedStateMachine):
        """HQ with a fake GitHub, worker and clock, and the promises held between them."""

        def __init__(self, test: TestCase):
            super().__init__()
            self.test = test
            self.asked = 0
            self._clock = frozen()
            self.clock = self._clock.__enter__()
            # Every id drawn as the example before drew it, so the same steps reach the same records.
            self._ids = numbered()
            self._ids.__enter__()
            forget_this_process()
            automation_adoption.catch_up()
            # One savepoint per example, rolled back in teardown; opened last (``test_record_life``).
            self._savepoint = transaction.atomic()
            self._savepoint.__enter__()
            assert self._written() == (0, 0, 0), f"an example began with another's work: {self._written()}"
            # Signed in afresh: the browser's cookie outlives the rollback, and
            # a session an example timed out would leave the next one signed out.
            test.client.force_login(test.user)
            self.merged = False
            # The head of the playbooks' branch as HQ last read it, and each head the worker scanned.
            self.head, self.scanned = "", set()
            self._head = mock.patch(f"{automation_heads.__name__}.source_head", lambda: self.head)
            self._head.start()
            # Each reader's Needs you as the last step left it, by reader.
            self.queues: dict[str, list] = {}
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
            # Each run and how it stood when workers with no claim to it tried it.
            self.tried: set[tuple[UUID, str, bool]] = set()

        def teardown(self):
            self._head.stop()
            transaction.set_rollback(True)
            self._savepoint.__exit__(None, None, None)
            # The process builds its playbooks' commands from the catalog it
            # read last, which this example may have adopted and rolled back.
            automation_adoption.catch_up()
            self._ids.__exit__(None, None, None)
            self._clock.__exit__(None, None, None)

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
            github(compose=["compose/app/compose.yaml"], updater=UPDATER, pull_requests=[opened])

        @precondition(lambda self: self.merged)
        @rule()
        def github_reads_the_merge_on_main(self):
            from .test_app_updates import PINNED
            from .test_github_estate import store as github

            image = {"path": "compose/app/compose.yaml", "service": "app", "image": PINNED}
            github(compose=["compose/app/compose.yaml"], head={"sha": MERGED}, compose_images=[image])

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
            """The first press offered, or the first that names an instance ``of`` a workflow."""

            self._post(min(url for url in self._presses() if _named(url).startswith(of)))

        @precondition(lambda self: self._stale())
        @rule(door=sampled_from(("web", "api")))
        def person_presses_a_stale_link(self, door):
            """A link a row offered once, pressed after from its page, or sent
            as the call it was offered with by the person's API token: the
            instance it names files it only while that instance still offers
            its press."""

            capability, url = min(self._stale())
            try:
                opened(_named(url), capability, self.test.person)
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
        @rule(decides=sampled_from(_DECISIONS))
        def person_decides(self, decides):
            held = self._held()[0]
            links = [
                link
                for item in self.queues[self.test.person.actor]
                if held == item["asked"]
                for link in _usable(item)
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
        @rule(success=sampled_from((True, False)))
        def controller_reports_the_merge(self, success):
            """The merge's end, followed twice: it queues once the run approved,
            at the commit GitHub made and as who asked, or says why it can't,
            and queues none where GitHub merged nothing or the playbook moved."""

            merge = self._held_runs(OperationRequest.Action.MERGE)[0]
            applies = OperationRequest.objects.filter(input__operation=APPLY)
            before = set(applies.values_list("pk", flat=True))
            assert self.merged or not before, "an update was applied before GitHub merged it"
            revision = next(each.revision for each in self.test.supply.procedures if each.id == APPLY)
            due = success and handed(merge)["revision"] == revision
            status = {"merge_sha": MERGED} if success else {"refused": "head_moved"}
            report = ControllerReport(success=success, observed_generation=merge.input["generation"], status=status)
            self._acting(lambda: report_operation(str(merge.pk), report, controller_id=CONTROLLER))
            self.merged = self.merged or success
            merge.refresh_from_db()
            self._acting(lambda: follow(merge))
            queued = [run for run in applies if run.pk not in before]
            assert len(queued) <= due, f"a merge that was to queue {int(due)} runs queued {len(queued)}"
            assert success == bool(queued or refusal(merge)), "a merge alone queues its apply or says why not"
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

        def _report(self, run, ending):
            """The report of ``run``, which it then reads as, whatever HQ took it for."""

            given_up = run.completed_at is not None
            self._acting(lambda: run_ended(str(run.pk), WORKER, **self._said(run, ending)))
            run.refresh_from_db()
            failed = ending == "task_failed"
            assert run.state == (OperationRequest.State.FAILED if failed else OperationRequest.State.SUCCEEDED)
            said = AuditLog.objects.filter(
                object_id=str(run.pk), action__in=(AuditLog.Action.DONE, AuditLog.Action.FAILED)
            )
            assert said.count() == 1 + given_up, f"{run} was given up: {given_up}, and its log ends {list(said)}"

        def _said(self, run, ending) -> dict:
            if ending == "task_failed":
                return {"ending": ending, "task": "Do what it does", "host": MACHINE}
            otherwise = ending == "otherwise"
            stated = {
                READY.id: {"message": f"{int(otherwise)} blocking and 1 delaying shutdown locks"},
                BACK.id: {"stated": _boot(self.clock.at, otherwise)},
                APPLY: {"stated": _released()},
                # What its play would change, or did: nothing ``otherwise``.
                HOST_APPLY.id: {"stated": recap(int(not otherwise))},
            }.get(run.input["operation"], {})
            return {} if ending == "unstated" else stated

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
            reading = {"pending": stands != "none", "read_at": _stamp(now)}
            if stands != "none":
                reading |= {"since": SINCE, "packages": ["linux-image-generic"]}
            if stands == "scheduled":
                reading |= {"scheduled_action": "reboot", "scheduled_at": _stamp(now + timedelta(hours=1))}
            if stands == "unread":
                ProviderInventory.objects.filter(kind="host.reboot").update(reachable=False, error="unreachable")
            else:
                store("host.reboot", reading, controller_id=MACHINE)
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

            free = GIB // 2 if full else 40 * GIB
            disk = {"mount": "/", "free_bytes": free, "total_bytes": 64 * GIB, "read_at": _stamp(self.clock.at)}
            store("host.filesystem", disk, controller_id=MACHINE)
            self._acting(note_open_problems)

        @rule()
        def agent_asks_to_free_space(self):
            self._ask(capability_name(FREE.id), {"hosts": [MACHINE], "parameters": {}})

        # The playbooks' branch, its scan, and the preview HQ runs at each head.

        @rule(head=sampled_from(HEADS))
        def github_reads_the_playbooks_head(self, head):
            """HQ reads the branch's head, and the sweep that read it previews each playbook due."""

            self.head = head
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
            files = [{"path": path, "object": self.head} for path in (HOST_APPLY.playbook, "compose/app/compose.yaml")]
            supplied = map(reported, self.test.supply.procedures)
            found = catalog(*supplied, revision=self.head, files=files, repository="example/alpha")
            generation = claimed["resource"]["generation"]
            report = ControllerReport(success=True, observed_generation=generation, catalog=found)
            self._acting(lambda: report_operation(claimed["operation"]["id"], report, controller_id=WORKER))
            # What the head changes runs once a person adopts it.
            scan = OperationRequest.objects.get(pk=claimed["operation"]["id"])
            self._ask(automation_adoption.ADOPT, {"proposal": scan.result["proposal"]}, self.test.person)
            self.scanned.add(self.head)

        @precondition(lambda self: self._previews())
        @rule()
        def person_applies_the_preview(self):
            """The press on the newest preview's page, which its Approve step links to, as the person's browser posts it."""

            from ..command_routes import command_url

            sent = {
                "operation_id": str(self._previews()[-1].pk),
                RETRY_KEY_FIELD: self._key(),
                "__confirm_effect": "on",
            }
            self._acting(lambda: self.test.client.post(command_url(APPLY_PREVIEW), sent))

        @precondition(lambda self: self._previews())
        @rule()
        def agent_asks_to_apply_the_preview(self):
            self._ask(APPLY_PREVIEW, {"operation_id": str(self._previews()[-1].pk)})

        def _at_the_head(self) -> dict:
            return {"hosts": list(HOST_APPLY.hosts), "parameters": self._previews()[-1].input["parameters"]}

        @precondition(lambda self: self._previews())
        @rule()
        def agent_asks_to_run_the_head(self):
            """The other command that applies a head: a run of its playbook, asked by name."""

            self._ask(capability_name(HOST_APPLY.id), self._at_the_head())

        @precondition(lambda self: self._previews())
        @rule()
        def person_runs_the_head(self):
            self._ask(capability_name(HOST_APPLY.id), self._at_the_head(), self.test.person)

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
            with projection_scope():
                listed = instances()
                for reader in (self.test.person, self.test.agent):
                    queue = readable_queue(reader)
                    offered = self._one_row_each(reader, queue, listed)
                    self._one_next_action(reader, queue)
                    self._presses_open_their_instance(reader, queue)
                    self.offered.setdefault(reader.actor, set()).update(offered)
                    if reader is self.test.person:
                        self._each_says_what_it_waits_on(listed, queue)
                    self.queues[reader.actor] = queue
                self.listed = {each.row.pk for each in listed.values()}
                self._presses_wait_their_turn()
                self._a_head_is_applied_once()
                self._holds_are_their_askers(listed)
            self._runs_are_their_claimants()
            self.judged = self._stands()

        def _runs_are_their_claimants(self) -> None:
            """A run is renewed and reported by the worker that claimed it, until it says how it ended, and nobody else."""

            for run in OperationRequest.objects.filter(action=OperationRequest.Action.RUN):
                claimed = run.claim_attempt != ""
                if (run.pk, run.state, claimed) in self.tried:
                    continue
                self.tried.add((run.pk, run.state, claimed))
                for worker in {"worker-other", run.claimed_by or WORKER} - ({run.claimed_by} if claimed else set()):
                    with suppress(ValueError):
                        going = renew_operation(str(run.pk), controller_id=worker)["continue"]
                        assert not going, f"{worker} renewed a run it holds no claim to, {run.state}"
                    with suppress(ValueError):
                        run_ended(str(run.pk), worker)
                        raise AssertionError(f"{worker} reported a run it holds no claim to, {run.state}")

        def _holds_are_their_askers(self, listed) -> None:
            """No workflow, by its list, its record or its row, tells an agent
            of a request another asked for, waiting or decided: neither its
            note nor how it was decided, nor who asked one nobody approved.
            Its own asker is told why it was refused."""

            other = self.test.other_agent
            queue = readable_queue(other)
            told, hidden, own = [queue, list_sequences(principal=other)], set(), set()
            for row in every_row().filter(approvals__isnull=False).distinct():
                asked = [held for held in row.requests if held.requested_actor == other.actor]
                own |= {held.decision_note for held in asked}
                theirs = [held for held in row.requests if held not in asked]
                # Once it has a run, a change's own workflow is every reader's, and is named by its request.
                pages = {f"/approvals/{held.pk}" if row.runs else str(held.pk) for held in theirs}
                hidden |= pages | {held.decision_note for held in theirs}
                if not asked and not row.runs:
                    hidden.add(str(row.pk))
                # The steps that stand as a request does, which its reader alone is told.
                whole = way(named_spec(row.workflow), row, self.test.person)
                as_asked = {step.title for step in whole.steps if step.held in {str(held.pk) for held in theirs}}
                # Its name reads its newest time through, whose steps are another's once it has gone through again.
                again = newest(row.workflow, row.key) != row
                for address in (str(row.pk), row.name):
                    with suppress(RecordNotFound):
                        told.append(read := get_sequence(address, principal=other))
                        if again and address == row.name:
                            continue
                        words = {step["standing"]["label"] for step in read["steps"] if step["title"] in as_asked}
                        assert not words & set(ApprovalState.labels), f"{other.actor} is told {words}"
                if row.ended_at and not row.runs and (held := row.requests[0]) in theirs:
                    read = get_sequence(str(row.pk), principal=self.test.agent)
                    assert any(held.decision_note in step["standing"]["note"] for step in read["steps"]), (
                        f"{held.requested_actor} is not told why {held} was refused"
                    )
            said = json.dumps(told, default=str, ensure_ascii=False)
            leaked = [each for each in hidden - own - {""} if each in said]
            assert not leaked, f"{other.actor} is told {leaked} of requests it did not ask for"
            for item in queue:
                if (each := listed.get(item["instance"])) is None or not each.row.requests:
                    continue
                first = each.row.requests[-1]
                assert (
                    first.requested_actor == other.actor
                    or first.state == ApprovalState.APPROVED
                    or first.requested_actor not in item["asked_by"]
                ), f"{other.actor} is told who asked {first}, which nobody approved"

        def _one_row_each(self, reader: Principal, queue, listed) -> set[tuple[str, str]]:
            waits = pending(principal=self.test.person, limit=None)
            among = {name for name, held in Counter(held.instance.name for held in waits).items() if held > 1}
            # Several requests in one instance are a row each; anything else in it is one row.
            named = [item["instance"] for item in queue if item["instance"]]
            alone = [item["instance"] for item in queue if not (item["asked"] and item["instance"] in among)]
            twice = sorted({name for name in alone if name and alone.count(name) > 1})
            assert not twice, f"{reader.actor} reads two rows of one instance: {twice}"
            pairs = [Counter(link.capability for link in _usable(item)).most_common(1) for item in queue]
            assert all(count == 1 for pair in pairs for _name, count in pair), (
                f"a row offers one decision twice: {pairs}"
            )
            if reader is self.test.person:
                rowless = sorted(set(listed) - set(named))
                assert not rowless, f"an instance with no row on Needs you: {rowless}"
                unlisted = sorted(str(work.pk) for work in self._asked_work() if not self._listed(work, listed))
                assert not unlisted, f"work asked with no instance on Needs you: {unlisted}"
                split = self._filed().exclude(approval=None).exclude(instance=F("approval__instance"))
                assert not split, f"work filed in another workflow than the request that asked it: {split}"
            asked = sorted(item["asked"] for item in queue if item["asked"])
            waiting = sorted(str(held.pk) for held in pending(principal=reader, limit=None))
            if reader is self.test.person:
                assert asked == waiting, f"{reader.actor} reads held requests {asked}, of {waiting} waiting"
            else:
                assert len(asked) == len(set(asked)), f"{reader.actor} reads a held request twice: {asked}"
            return {(link.capability, link.url) for item in queue for link in _usable(item)}

        def _one_next_action(self, reader: Principal, queue) -> None:
            for item in queue:
                usable = _usable(item)
                presses = {link.capability for link in usable if link.capability not in _DECISIONS}
                assert len(presses) <= 1, f"{item['key']} offers {reader.actor} {sorted(presses)}"
                assert not (presses and item["asked"]), f"{item['key']} offers a press beside the request that asks it"
                if usable:
                    group = doing(item)
                    assert group in (Doing.RUN, Doing.APPROVE), (
                        f"{item['key']} offers {reader.actor} {[link.capability for link in usable]} under {group}"
                    )

        def _presses_open_their_instance(self, reader: Principal, queue) -> None:
            for item in queue:
                for link in _usable(item):
                    # A read asked for starts no work to file (``derived._filed``).
                    if link.capability in (*_DECISIONS, READ_NOW_CAPABILITY):
                        continue
                    name = _named(link.url)
                    assert name, f"{item['key']} offers {link.capability} with no instance"
                    assert name == item["instance"] or not item["instance"], (
                        f"{item['key']} of {item['instance']} offers a press of {name}"
                    )
                    held = opened(name, link.capability, reader)
                    if reader is self.test.person:
                        self.calls[link.url] = (link.target, held)
                    call = link.target or held
                    assert filed_for(link.capability, call, reader, name), f"{link.capability} is no press of {name}"
                    # A key no subject has now is one forged, or one whose subject is gone.
                    forged = [
                        (link.capability, call, f"{name.partition(':')[0]}:example-forged"),
                        *((link.capability, each, name) for each in _altered(call)),
                        *((each, call, name) for each in self._other_commands(reader, queue, name)),
                        *((link.capability, call, each) for each in self._other_instances(queue, link)),
                    ]
                    for capability, named, instance in forged:
                        try:
                            filed_for(capability, named, reader, instance)
                        except HostRefusal:
                            continue
                        raise AssertionError(
                            f"{capability} on {named} is filed under {instance}, which offers no such press"
                        )

        def _a_head_is_applied_once(self) -> None:
            """No request to apply a head waits once that head's apply was
            asked, by whichever command, nor is one apply of a preview queued over another."""

            waiting = pending(principal=self.test.person, limit=None)
            applies = [held for held in waiting if held.resource_key == resource_key(HOST_APPLY.id)]
            for held in applies:
                assert held.instance is not None, f"{held} is a step of no head"
                assert held.instance.workflow == "head_apply", f"{held} is filed on {held.instance}"
                since = held.instance.operations.filter(created_at__gte=held.created_at).exclude(input__has_key="check")
                assert not since, f"{held} waits though its head's apply was asked"
            for release in OperationRequest.objects.filter(instance__workflow="head_apply", input__operation=APPLY):
                setup = release.instance.operations.filter(input__operation=HOST_APPLY.id).exclude(
                    input__has_key="check"
                )
                assert setup.filter(state=OperationRequest.State.SUCCEEDED).exists(), f"{release} follows no setup"
            for preview in self._previews():
                since = preview.instance.operations.filter(created_at__gt=preview.created_at).exclude(NEVER_STARTED)
                acted = since.exclude(input__has_key="check").order_by("created_at")
                assert not acted.filter(idempotency_key=applying(preview))[:1] or acted[0].idempotency_key == applying(
                    preview
                ), f"{preview} was applied over a run that applied its head"

        def _presses_wait_their_turn(self) -> None:
            """A press a row once offered opens only while its instance waits on the person, whatever moved it since."""

            for capability, url in self._stale():
                spec = named_spec(_named(url).partition(":")[0])
                if spec.offering is not None:
                    # A finding or a machine offers its own.
                    continue
                sequence = _way(_named(url), self.test.person)
                if sequence is None or sequence.yours is None:
                    with suppress(HostRefusal):
                        opened(_named(url), capability, self.test.person)
                        raise AssertionError(f"{capability} opens on {_named(url)}, which waits on nobody")

        @staticmethod
        def _other_commands(reader: Principal, queue, name: str) -> set[str]:
            """The commands the rows offer that ``name`` does not."""

            offered = {(link.capability, _named(link.url)) for item in queue for link in _usable(item)}
            here = {capability for capability, instance in offered if instance == name}
            return {capability for capability, instance in offered if instance} - here

        @staticmethod
        def _other_instances(queue, link) -> set[str]:
            """The instances the rows offer another press of ``link``'s command, or another command, on."""

            offered = {(_named(each.url), each.capability, each.target) for item in queue for each in _usable(item)}
            same = {name for name, *press in offered if press == [link.capability, link.target]}
            return {name for name, *_press in offered if name} - same

        def _each_says_what_it_waits_on(self, listed, queue) -> None:
            rows = {item["instance"]: item for item in queue if item["instance"]}
            for name, item in rows.items():
                # The page names who started it, whoever pressed since; a held request's own row, who asks that.
                started = asker(listed[name].row, self.test.person) if name in listed and not item["held"] else ""
                assert not (item["asked_by"] and started) or item["asked_by"] == started, (
                    f"{name} was started by {started}, and its row names {item['asked_by']}"
                )
            for name in listed.keys() | rows.keys():
                sequence = listed[name].sequence if name in listed else _way(name, self.test.person)
                if sequence is None or _ended(sequence):
                    continue
                at, item = sequence.at, rows.get(name, {})
                # While its work moves the step it stands at, only its row's own words say so.
                moving = name in listed and sequence.under_way and under_way(listed[name].row)
                says = (
                    item.get("under_way")
                    or item.get("until")
                    or item.get("asked")
                    or item.get("held")
                    or (item and any(link.capability for link in decision(item)["actions"]))
                    or (not moving and (at.by != BY_PERSON or at.until))
                )
                assert says, f"{name} stands at {at.title} with a row that says it waits on nothing"
            # An instance a person pressed or asked in is listed while its
            # subject stands and it has a step left, else until its outcome
            # has been shown, whichever finding its row is. One that stands on a
            # reading out of date waits on HQ's next read alone. Another opened
            # under its name since is not it.
            for row in every_row().filter(pk__in=self.listed - {each.row.pk for each in listed.values()}):
                left = way(named_spec(row.workflow), row, self.test.person)
                assert left is None or left.unread or _ended(left), (
                    f"{row.name} left Needs you with a step left: {left.at}"
                )

        # Reading HQ.

        def _stands(self) -> tuple:
            """Everything the promises are read from: this connection's writes
            and rollbacks, whichever table they are to, the clock, the
            playbooks supplied and the head GitHub answers."""

            return read_version(), self.clock.at, automation_adoption.generation(), self.head

        def _presses(self) -> set[str]:
            """Each press the operator's rows offered as the last step left them, by its address."""

            return {
                link.url
                for item in self.queues.get(self.test.person.actor, ())
                for link in _usable(item)
                if link.capability not in _DECISIONS
            }

        def _stale(self) -> set[tuple[str, str]]:
            """Each press, by its command and address, a row once offered the operator and offers no more."""

            ever = self.offered.get(self.test.person.actor, set())
            return {(capability, url) for capability, url in ever if _named(url) and url not in self._presses()}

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
            return work.instance is not None and work.instance.name in listed

        def _lapsed(self, work: OperationRequest):
            """When the lease of ``work``'s claim ran out, None while it holds or nothing claimed it."""

            lease = work.lease
            return lease.expires_at if lease is not None and lease.expires_at <= self.clock.at else None

        @staticmethod
        def _previews() -> list[OperationRequest]:
            """Each preview of the playbook HQ previews at each head, oldest first."""

            runs = OperationRequest.objects.filter(input__operation=HOST_APPLY.id, input__check=True)
            return list(runs.order_by("created_at"))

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
            # No two acts are at one moment, so the newest work is one.
            self.clock.shift(timedelta(seconds=1))
            with self.test.captureOnCommitCallbacks(execute=True):
                return act()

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
            call = call_of(held or target or {}, _named(url))
            payload = call.get("payload", {})
            if capability == capability_name(SCHEDULE.id):
                payload = {**payload, "parameters": {"restart_schedule_at": "03:00"}}
            named = {"target": call.get("target"), "instance": call.get("instance")}
            return self._ask(capability, payload, replace(self.test.person, interface=API_INTERFACE), **named)

        def _post(self, url: str, **given: str):
            """``url`` pressed as the person's browser presses it: a control
            posts alone, and a form posts what it opens holding, confirmed."""

            sent = {RETRY_KEY_FIELD: self._key(), "__confirm_effect": "on", **given}
            if (name := _named(url)) and url.startswith("/commands/"):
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


@tag("walk", "heavy")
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
        operator(self.client, username=PERSON.actor)
        # The apps' repository holds the playbooks' heads, each of which changes the app.
        arranged(pull(moves=[moved()]), history=[{"sha": sha, "apps": ["app"]} for sha in HEADS])
        self.supply = Supply(self, applies(hosts=(APP, ELSEWHERE)), SCHEDULE, READY, BACK, FREE, HOST_APPLY, manifest())
        self.supply.machines = (*self.supply.machines, Machine(APP))
        self.user = get_user_model().objects.get(username=PERSON.actor)
        self.person = web_principal(self.user)
        self.agent = AGENT
        self.other_agent = replace(AGENT, actor="example-other-agent")
        # What the promises read of the estate every example opens on, stored
        # before any of them writes, so each is served it.
        forget_this_process()
        automation_adoption.catch_up()
        with projection_scope():
            instances()
            for reader in (self.person, self.agent, self.other_agent):
                readable_queue(reader)

    def test_every_order_of_a_workflow_keeps_its_promises(self):
        # Each opening is walked every time, whatever the examples draw.
        for opening in OPENINGS:
            walk = Workflows(self)
            try:
                walk.opens_on(opening)
            finally:
                walk.teardown()
        # CI's run is derandomized, so it replays the same orders every time. A
        # mechanism only a drawn order breaks may pass them: what must always
        # be caught has an opening.
        stateful.run_state_machine_as_test(lambda: Workflows(self), settings=settings(max_examples=35, deadline=None))
