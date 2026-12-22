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
from unittest import mock, skipUnless
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from django.db import transaction
from django.db.models import F
from django.test import TestCase, tag

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.host import PROVIDER as HOST
from hq.domains.control_plane.provider_adapters.github import DEPLOYMENT_KIND
from hq.platform.core.database import read_version
from hq.platform.core.example_estate.automation import numbered
from hq.platform.core.isolation_testing import forget_this_process
from hq.platform.core.testing import run_ended

from .. import automation_sources
from ..approvals import lapse_expired
from ..automation_runs import APPLY as APPLY_PREVIEW, capability_name
from ..capabilities import run_capability
from ..controller import ControllerReport, claim_next_operation, report_operation
from ..dashboard import readable_queue
from ..decisions import Doing, decision, doing
from ..derivation_testing import frozen
from ..held_answer import pending
from ..instance_rows import close_ended, rows as every_row, steps_said, under_way, way
from ..instances import OUTCOME_SHOWN, filed_for, instances, opened
from ..projection import projection_scope
from ..record_errors import HostRefusal, RecordNotFound
from ..security import AGENT_SURFACES, OPERATOR_INTERFACES, Principal, web_principal
from ..sequence_reads import get_sequence, list_sequences
from ..sequence_steps import INSTANCE, PERSON, PERSON as BY_PERSON, Sequence
from ..sequences import SequenceSpec, StepSpec, Then, named as named_spec
from ..web_writes import RETRY_KEY_FIELD
from ..workflow_pages import instance_of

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
    "passing": {"state": "success", "total": 1, "failing": [], "running": 0},
    "running": {"state": "pending", "total": 1, "failing": [], "running": 1},
    "failing": {"state": "failure", "total": 1, "failing": ["scan"], "running": 0},
}
# The machine whose restart waits, as the controller that runs on it reports it.
MACHINE = "example-box"
NODE = f"machine:{MACHINE}"


def _manifests():
    """The playbooks of a machine's restart, of a fix pressed from a finding,
    and of one HQ previews at each head of its branch."""

    from typing import Annotated

    from pydantic import Field

    from ..contracts import Closed
    from .procedures import manifest
    from .test_app_update_approval import Revision

    class At(Closed):
        restart_schedule_at: Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$", max_length=5)]

    class Nothing(Closed):
        pass

    reads = {"effect": "read", "retry": "safe", "input_type": Nothing, "investigates": ("reboot-pending",)}
    return (
        manifest(id="example.restart_schedule", input_type=At, fixes=("reboot-pending",)),
        manifest(id="example.reboot_readiness", **reads),
        manifest(id="example.reboot_verify", readings=("host.boot",), **reads),
        manifest(id="example.free_space", input_type=Nothing, fixes=("filesystem-nearly-full",)),
        manifest(id="example.host_apply", input_type=Revision, hosts=(MACHINE,), previews_head=True),
    )


SCHEDULE, READY, BACK, FREE, HOST_APPLY = _manifests()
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
    from .test_app_update_approval import receipt

    return receipt(apps=[{"project": "app", "result": "ok", "changed": True}])


def _usable(item):
    """Each command a row offers its reader to run now."""

    return [link for link in decision(item)["actions"] if link.capability and not link.refusal]


def _named(url: str) -> str:
    """The instance a press's address names, "" for none."""

    return next(iter(parse_qs(urlsplit(url).query).get(INSTANCE, ())), "")


def _way(name: str, reader: Principal) -> Sequence | None:
    """The way of the instance ``name`` as ``reader`` may read it, or of its subject while no work is filed in it."""

    workflow, _, key = name.partition(":")
    spec, row = named_spec(workflow), instance_of(name)
    if row is not None:
        return way(spec, row, reader)
    found = spec.subject_of(key, reader)
    return spec.of(found[1], key) if found is not None else None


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
    "a merge refused": (
        ("github_reads_the_pull_request", "passing", HEAD),
        ("person_presses_the_first",),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", False),
        ("time_passes", 16),
    ),
    "a restart asked, then not needed": (
        ("machine_reads_its_restart", "waiting"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_schedule_the_restart",),
        ("machine_reads_its_restart", "none"),
        ("time_passes", 25 * 60),
    ),
    "a finding's fix that cleared it": (
        ("machine_reads_its_disk", True),
        ("person_presses_the_first", "finding_run:"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("time_passes", 16),
        ("machine_reads_its_disk", False),
        ("report_is_stored",),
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
            self._manifests = test.supply.manifests, test.supply.generation
            forget_this_process()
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
            self._head = mock.patch(f"{automation_sources.__name__}.source_head", lambda: self.head)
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

        def teardown(self):
            self._head.stop()
            transaction.set_rollback(True)
            self._savepoint.__exit__(None, None, None)
            manifests, generation = self._manifests
            if self.test.supply.generation != generation:
                # The process builds its playbooks' commands from the catalog
                # adopted last, which the rollback leaves as this example
                # adopted it: adopted again as the test supplied it.
                self.test.supply(*manifests)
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
            from .test_github_estate import store

            opened = pull(moves=[moved()]) | {"checks": CHECKS[checks], "head": head}
            store(compose=["compose/app/compose.yaml"], updater=UPDATER, pull_requests=[opened])

        @precondition(lambda self: self.merged)
        @rule()
        def github_reads_the_merge_on_main(self):
            from .test_app_updates import PINNED
            from .test_github_estate import store

            image = {"path": "compose/app/compose.yaml", "service": "app", "image": PINNED}
            store(compose=["compose/app/compose.yaml"], head={"sha": MERGED}, compose_images=[image])

        @rule(release=sampled_from(("new", "old")))
        def portainer_reads_the_container(self, release):
            from .test_app_updates import PINNED, RUNNING
            from .test_containers import inventory, running

            image = PINNED if release == "new" else RUNNING
            inventory("portainer.container", [{**running("app", image), "status": "Up 1 minute (healthy)"}])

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

        @rule(data=data(), head=sampled_from((HEAD, MOVED)))
        def agent_asks_to_approve(self, data, head):
            """Either agent, so one instance may hold a request of each."""

            asker = data.draw(sampled_from((self.test.agent, self.test.other_agent)), label="asker")
            payload = {"repository": "example/alpha", "number": 7, "head_sha": head}
            self._ask(APPROVE, payload, asker)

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
                self._post(links[0].url)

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
            self._acting(lambda: claim_next_operation(CONTROLLER, capabilities=(("github.pull_request", "merge"),)))

        @precondition(lambda self: self._held_runs(OperationRequest.Action.MERGE))
        @rule(success=sampled_from((True, False)))
        def controller_reports_the_merge(self, success):
            merge = self._held_runs(OperationRequest.Action.MERGE)[0]
            status = {"merge_sha": MERGED} if success else {"refused": "head_moved"}
            report = ControllerReport(success=success, observed_generation=merge.input["generation"], status=status)
            self._acting(lambda: report_operation(str(merge.pk), report, controller_id=CONTROLLER))
            self.merged = self.merged or success

        @rule()
        def worker_arrives(self):
            """The playbook worker's timer starts it: it arrives, as its claim
            notes it, and takes the next run waiting, where one does."""

            from ..automation_runs import READ_PROFILE
            from ..cadence import note_automation
            from ..playbook_reach import login_profile

            for profile in {READ_PROFILE, *(login_profile(each) for each in self.test.supply.manifests)}:
                note_automation(profile)
            self._acting(lambda: claim_next_operation(WORKER, capabilities=(("automation.operation", "run"),)))

        @precondition(lambda self: self._held_runs())
        @rule(ending=sampled_from(("succeeded", "otherwise", "task_failed")))
        def worker_reports_a_run(self, ending):
            """The worker's report of the run it holds, as its playbook states
            what it found: a check, the locks that hold off a restart (one
            blocking ``otherwise``), and the machine's start (long before
            ``otherwise``); the apply, what it released."""

            run = self._held_runs()[0]
            if ending == "task_failed":
                said = {"ending": ending, "task": "Do what it does", "host": MACHINE}
                self._acting(lambda: run_ended(str(run.pk), WORKER, **said))
                return
            otherwise = ending == "otherwise"
            from .test_app_update_approval import APPLY

            stated = {
                READY.id: {"message": f"{int(otherwise)} blocking and 1 delaying shutdown locks"},
                BACK.id: {"stated": _boot(self.clock.at, otherwise)},
                APPLY: {"stated": _released()},
                # What its play would change, or did: nothing ``otherwise``.
                HOST_APPLY.id: {"stated": recap(int(not otherwise))},
            }.get(run.input["operation"], {})
            self._acting(lambda: run_ended(str(run.pk), WORKER, **stated))

        # What the machine says of its restart.

        @rule(stands=sampled_from(("waiting", "scheduled", "none")))
        def machine_reads_its_restart(self, stands):
            """The machine's restart reading, swept: its flag since ``SINCE``,
            with a restart scheduled an hour on, or gone."""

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

        @rule(playbook=sampled_from(("apps", "host")))
        def playbook_adopted_anew(self, playbook):
            """A playbook adopted at a newer revision, the others as they were:
            the one that applies app updates, or the one HQ previews at each head."""

            from .procedures import NEXT_REVISION
            from .test_app_update_approval import applies

            if playbook == "apps":
                anew = applies(revision=NEXT_REVISION)
            else:
                anew = HOST_APPLY.model_copy(update={"revision": NEXT_REVISION})
            self.test.supply(*(anew if each.id == anew.id else each for each in self.test.supply.manifests))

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
            reported with what it read, which a preview waits for; then the
            sweep that follows it."""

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
            files = [{"path": HOST_APPLY.playbook, "object": self.head}]
            catalog = {
                "repository": "example/automation",
                "branch": "main",
                "revision": self.head,
                "verification": {"verified": True, "reason": "valid", "author": "example-author"},
                "procedures": [],
                "files": files,
                "unpinned": [],
                "reaches": [],
            }
            generation = claimed["resource"]["generation"]
            report = ControllerReport(success=True, observed_generation=generation, catalog=catalog)
            self._acting(lambda: report_operation(claimed["operation"]["id"], report, controller_id=WORKER))
            self.scanned.add(self.head)
            self._preview_heads()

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
                self._holds_are_their_askers()
            self.judged = self._stands()

        def _holds_are_their_askers(self) -> None:
            """No workflow, by its list, its record or its row, tells an agent of a request another asked for."""

            other, waits = self.test.other_agent, pending(principal=self.test.person, limit=None)
            held = {str(each.pk) for each in waits if each.requested_actor != other.actor}
            told = [readable_queue(other), list_sequences(principal=other)]
            for name, key in ApprovalRequest.objects.filter(pk__in=held).values_list(
                "instance__workflow", "instance__key"
            ):
                with suppress(RecordNotFound):
                    told.append(get_sequence(f"{name}:{key}", principal=other))
            said = json.dumps(told, default=str)
            leaked = [pk for pk in held if pk in said]
            assert not leaked, f"{other.actor} is told of requests {leaked}, which it did not ask for"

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
                split = OperationRequest.objects.exclude(approval=None).exclude(instance=F("approval__instance"))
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
                    if link.capability in _DECISIONS:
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
            # has been shown, whichever finding its row is. Another opened
            # under its name since is not it.
            for row in every_row().filter(pk__in=self.listed - {each.row.pk for each in listed.values()}):
                left = way(named_spec(row.workflow), row, self.test.person)
                assert left is None or _ended(left), f"{row.name} left Needs you with a step left: {left.at}"

        # Reading HQ.

        def _stands(self) -> tuple:
            """Everything the promises are read from: this connection's writes
            and rollbacks, whichever table they are to, the clock, the
            playbooks supplied and the head GitHub answers."""

            return read_version(), self.clock.at, self.test.supply.generation, self.head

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
            """The work of ``action`` its claimant holds a live lease on: one whose lease ran out is not its to report."""

            claimed = self._work(action, OperationRequest.State.CLAIMED)
            return [run for run in claimed if run.lease_expires_at and run.lease_expires_at > self.clock.at]

        def _asked_work(self) -> list[OperationRequest]:
            """The work a person or an agent asked that has not ended, or that
            ended, or was settled by a later step, within ``OUTCOME_SHOWN``.
            An apply's own ask of its deployment on GitHub is a part of the
            apply's step, filed in nothing."""

            def ended(work):
                own = work.completed_at or self._lapsed(work)
                said = steps_said(work.instance) if work.instance is not None else ()
                return own and max([own, *(step.ended for step in said if step.ended)])

            asked = OperationRequest.objects.filter(requested_interface__in=OPERATOR_INTERFACES | AGENT_SURFACES)
            asked = asked.exclude(resource__kind=DEPLOYMENT_KIND)
            return [work for work in asked if (end := ended(work)) is None or self.clock.at - end < OUTCOME_SHOWN]

        @staticmethod
        def _listed(work: OperationRequest, listed) -> bool:
            return work.instance is not None and work.instance.name in listed

        def _lapsed(self, work: OperationRequest):
            """When the lease of ``work``'s claim ran out, None while it holds or nothing claimed it."""

            lease = work.lease_expires_at if work.claimed_at else None
            return lease if lease is not None and lease <= self.clock.at else None

        @staticmethod
        def _previews() -> list[OperationRequest]:
            """Each preview of the playbook HQ previews at each head, oldest first."""

            runs = OperationRequest.objects.filter(input__operation=HOST_APPLY.id, input__check=True)
            return list(runs.order_by("created_at"))

        def _preview_heads(self):
            from hq.platform.core import bindings

            from ..automation_sources import PREVIEW_HEAD, preview_heads
            from ..security import internal_principal

            hq = internal_principal("controller")
            with bindings.audit_operation(operation=PREVIEW_HEAD, principal=hq):
                self._acting(lambda: preview_heads(principal=hq))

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

        def _post(self, url: str):
            """``url`` pressed as the person's browser presses it: a control
            posts alone, and a form posts what it opens holding, confirmed."""

            sent = {RETRY_KEY_FIELD: self._key(), "__confirm_effect": "on"}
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


@tag("walk")
@skipUnless(HYPOTHESIS, "hypothesis is a development tool")
class WorkflowTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model

        from hq.platform.core.testing import managing_everything, operator

        from ..machines import Machine
        from .procedures import Supply, manifest
        from .test_app_update_approval import AGENT, APP, PERSON, applies
        from .test_app_updates import arranged, moved, pull

        super().setUp()
        managing_everything()
        operator(self.client, username=PERSON.actor)
        arranged(pull(moves=[moved()]))
        self.supply = Supply(self, applies(), SCHEDULE, READY, BACK, FREE, HOST_APPLY, manifest())
        self.supply.machines = (*self.supply.machines, Machine(APP))
        self.user = get_user_model().objects.get(username=PERSON.actor)
        self.person = web_principal(self.user)
        self.agent = AGENT
        self.other_agent = replace(AGENT, actor="example-other-agent")
        # What the promises read of the estate every example opens on, stored
        # before any of them writes, so each is served it.
        forget_this_process()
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

    def test_a_workflow_whose_work_no_step_asks_for_or_two_steps_follow_is_refused(self):
        merges = Then("merge", lambda _work: {})
        merge = StepSpec("Merge", lambda _subject: None, HOST, stalls_after=timedelta(hours=1), then=merges)
        press = StepSpec("Approve", lambda _subject: None, PERSON)
        for steps in ((merge,), (press, replace(merge, asked=press), replace(merge, title="Again", asked=press))):
            with self.assertRaises(ValueError):
                SequenceSpec("example", steps, about=str, subject=lambda _filed: None)
