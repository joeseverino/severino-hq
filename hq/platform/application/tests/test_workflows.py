"""Every workflow's promises, in any order of the events that move it.

An app update moves through GitHub's reads of its pull request, a person's
press, an agent's ask held for a person and decided, the controller's merge,
the worker's apply and the container read after it, while the clock runs on.
Each event comes through the door it comes through in HQ, with a fake GitHub,
worker and clock. After every step, what the operator's Needs you, an agent's
and the workflow answer are built from keeps four promises: one row for each
instance and each held request; at most one next action on a row, the reader's
only where its group says so; every press offered opens on its own instance,
and nothing else does; and an instance has ended, or its row says what it
waits on, and leaves only once ended for ``OUTCOME_SHOWN``. A broken promise
prints the shortest order of events that breaks it.
"""

from datetime import timedelta
from unittest import skipUnless
from urllib.parse import parse_qs, urlsplit

from django.db import transaction
from django.test import TestCase

from hq.domains.control_plane.models import ApprovalRequest, Filing, OperationRequest
from hq.platform.core.example_estate.automation import numbered
from hq.platform.core.testing import run_ended

from ..approvals import lapse_expired, pending
from ..automation_runs import capability_name
from ..capabilities import run_capability
from ..controller import ControllerReport, claim_next_operation, report_operation
from ..dashboard import readable_queue
from ..decisions import Doing, decision, doing
from ..derivation_testing import frozen
from ..instances import OUTCOME_SHOWN, instances, way
from ..projection import projection_scope
from ..record_errors import PolicyError
from ..security import Principal, web_principal
from ..sequences import INSTANCE, PERSON as BY_PERSON, opened
from ..web_writes import RETRY_KEY_FIELD

try:
    from hypothesis import settings
    from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule, run_state_machine_as_test
    from hypothesis.strategies import sampled_from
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


def _restart_manifests():
    from typing import Annotated

    from pydantic import Field

    from ..contracts import Closed
    from .procedures import manifest

    class At(Closed):
        restart_schedule_at: Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$", max_length=5)]

    class Nothing(Closed):
        pass

    reads = {"effect": "read", "retry": "safe", "input_type": Nothing, "investigates": ("reboot-pending",)}
    return (
        manifest(id="example.restart_schedule", input_type=At, fixes=("reboot-pending",)),
        manifest(id="example.reboot_readiness", **reads),
        manifest(id="example.reboot_verify", readings=("host.boot",), **reads),
    )


SCHEDULE, READY, BACK = _restart_manifests()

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


def _released() -> dict:
    from .test_app_update_approval import receipt

    return receipt(apps=[{"project": "app", "result": "ok", "changed": True}])


def _usable(item):
    """Each command a row offers its reader to run now."""

    return [link for link in decision(item)["actions"] if link.capability and not link.refusal]


def _named(url: str) -> str:
    """The instance a press's address names, "" for none."""

    return next(iter(parse_qs(urlsplit(url).query).get(INSTANCE, ())), "")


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
            # One savepoint per example, rolled back in teardown; opened last (``test_record_life``).
            self._savepoint = transaction.atomic()
            self._savepoint.__enter__()
            assert self._written() == (0, 0, 0), f"an example began with another's work: {self._written()}"
            # Signed in afresh: the browser's cookie outlives the rollback, and
            # a session an example timed out would leave the next one signed out.
            test.client.force_login(test.user)
            self.merged = False
            # Each reader's Needs you as the last step left it, by reader.
            self.queues: dict[str, list] = {}
            # Each press a reader was ever offered, by reader: one no row offers now is stale.
            self.offered: dict[str, set[tuple[str, str]]] = {}
            # Each instance a person pressed or asked in, listed at the last step.
            self.listed: set[str] = set()

        def teardown(self):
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
        @rule()
        def person_presses(self):
            self._post(min(self._presses()))

        @precondition(lambda self: self._stale())
        @rule()
        def person_presses_a_stale_link(self):
            """A link a row offered once, pressed after: the instance it names
            files it only while that instance still offers its press."""

            capability, url = min(self._stale())
            try:
                opened(_named(url), capability, self.test.person)
            except PolicyError:
                offers = False
            else:
                offers = True
            before = self._written()
            self._post(url)
            assert offers or self._written() == before, f"a press its instance no longer offers wrote work: {url}"

        @rule(head=sampled_from((HEAD, MOVED)))
        def agent_asks_to_approve(self, head):
            payload = {"repository": "example/alpha", "number": 7, "head_sha": head}
            self._acting(
                lambda: run_capability(APPROVE, payload, principal=self.test.agent, idempotency_key=self._key())
            )

        @precondition(lambda self: self._held())
        @rule(decides=sampled_from(_DECISIONS))
        def person_decides(self, decides):
            held = self._held()[0]
            links = [
                link
                for item in self.queues[self.test.person.actor]
                if held in item["asked"]
                for link in _usable(item)
                if link.capability == decides
            ]
            if links:
                self._post(links[0].url)

        @precondition(lambda self: self._held())
        @rule()
        def agent_withdraws(self):
            payload = {"approval_id": self._held()[0]}
            self._acting(
                lambda: run_capability(
                    "approval.withdraw", payload, principal=self.test.agent, idempotency_key=self._key()
                )
            )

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
            payload = {"hosts": [MACHINE], "parameters": {"restart_schedule_at": "03:00"}}
            name = capability_name(SCHEDULE.id)
            self._acting(lambda: run_capability(name, payload, principal=self.test.agent, idempotency_key=self._key()))

        @rule()
        def agent_asks_a_run_no_workflow_takes(self):
            from .procedures import RESTART_RUN, run_payload

            payload = run_payload()
            self._acting(
                lambda: run_capability(RESTART_RUN, payload, principal=self.test.agent, idempotency_key=self._key())
            )

        @rule()
        def playbook_adopted_anew(self):
            """The playbook that applies app updates adopted at a newer revision, the others as they were."""

            from .procedures import NEXT_REVISION
            from .test_app_update_approval import applies

            self.test.supply(applies(revision=NEXT_REVISION), *self.test.supply.manifests[1:])

        # The clock.

        @rule(minutes=sampled_from((1, 16, 6 * 60, 25 * 60)))
        def time_passes(self, minutes):
            self.clock.shift(timedelta(minutes=minutes))
            # The hourly sweep that marks a request past its window lapsed.
            lapse_expired()

        # The promises.

        @invariant()
        def promises_hold(self):
            with projection_scope():
                listed = instances()
                for reader in (self.test.person, self.test.agent):
                    queue = readable_queue(reader)
                    offered = self._one_row_each(reader, queue, listed)
                    self._one_next_action(reader, queue)
                    self._presses_open_their_instance(reader, queue)
                    self._stale_refused(reader, offered)
                    if reader is self.test.person:
                        self._each_says_what_it_waits_on(listed, queue)
                    self.queues[reader.actor] = queue
                self.listed = set(listed)

        def _one_row_each(self, reader: Principal, queue, listed) -> set[tuple[str, str]]:
            named = [item["instance"] for item in queue if item["instance"]]
            twice = sorted({name for name in named if named.count(name) > 1})
            assert not twice, f"{reader.actor} reads two rows of one instance: {twice}"
            if reader is self.test.person:
                rowless = sorted(set(listed) - set(named))
                assert not rowless, f"an instance with no row on Needs you: {rowless}"
            asked = sorted(pk for item in queue for pk in item["asked"])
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
                    opened(name, link.capability, reader)
                    forged = f"{name.partition(':')[0]}:example-forged"
                    try:
                        opened(forged, link.capability, reader)
                    except PolicyError:
                        continue
                    raise AssertionError(f"{link.capability} opened on a forged instance {forged}")

        def _stale_refused(self, reader: Principal, offered: set[tuple[str, str]]) -> None:
            """Each instance a press was ever offered on whose subject is gone refuses that press."""

            ever = self.offered.setdefault(reader.actor, set())
            ever |= offered
            for capability, url in ever - offered:
                name = _named(url)
                if capability in _DECISIONS or not name or way(name) is not None:
                    continue
                try:
                    opened(name, capability, reader)
                except PolicyError:
                    continue
                raise AssertionError(f"{capability} opens on {name} for {reader.actor}, an instance that is gone")

        def _each_says_what_it_waits_on(self, listed, queue) -> None:
            rows = {item["instance"]: item for item in queue if item["instance"]}
            for name in listed.keys() | rows.keys():
                sequence = listed[name].sequence if name in listed else way(name)
                if sequence is None or _ended(sequence):
                    continue
                at, item = sequence.at, rows.get(name, {})
                says = (
                    item.get("under_way")
                    or item.get("until")
                    or item.get("asked")
                    or (decision(item)["actions"] if item else None)
                    or at.by != BY_PERSON
                    or at.until
                )
                assert says, f"{name} stands at {at.title} with a row that says it waits on nothing"
            # An instance a person pressed or asked in is listed until its
            # outcome has been shown; any other's row is a finding of its
            # domain's, there while that finding stands.
            for name in self.listed - rows.keys():
                workflow, _, key = name.partition(":")
                filed = Filing.objects.filter(sequence=workflow, key=key)
                waiting = {held.pk for held in pending(principal=self.test.person, limit=None)}
                assert not filed.filter(approval__in=waiting).exists(), (
                    f"{name} left Needs you while a request filed in it waits"
                )
                assert not filed.filter(operation__completed_at__isnull=True, operation__isnull=False).exists(), (
                    f"{name} left Needs you while its work is under way"
                )
                last = max(
                    filed.exclude(operation=None).values_list("operation__completed_at", flat=True), default=None
                )
                assert last is None or self.clock.at - last >= OUTCOME_SHOWN, (
                    f"{name} left Needs you {self.clock.at - last} after its work ended"
                )

        # Reading HQ.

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

        @staticmethod
        def _work(action, state) -> list[OperationRequest]:
            return list(OperationRequest.objects.filter(action=action, state=state).order_by("created_at"))

        @staticmethod
        def _written() -> tuple[int, int, int]:
            return (OperationRequest.objects.count(), ApprovalRequest.objects.count(), Filing.objects.count())

        # Acting through a door.

        def _key(self) -> str:
            self.asked += 1
            return f"example-{self.asked}"

        def _acting(self, act):
            with self.test.captureOnCommitCallbacks(execute=True):
                return act()

        def _post(self, url: str):
            """``url`` pressed as the person's browser presses it: a control
            posts alone, and a form posts what it opens holding, confirmed."""

            sent = {RETRY_KEY_FIELD: self._key(), "__confirm_effect": "on"}
            if (name := _named(url)) and url.startswith("/commands/"):
                capability = urlsplit(url).path.strip("/").split("/")[-1]
                try:
                    held = opened(name, capability, self.test.person)
                except PolicyError:
                    held = {}
                sent |= {field: list(value) if isinstance(value, tuple) else value for field, value in held.items()}
                sent |= (
                    {"parameters.restart_schedule_at": "03:00"} if capability == capability_name(SCHEDULE.id) else {}
                )
            return self._acting(lambda: self.test.client.post(url, sent))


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
        self.supply = Supply(self, applies(), SCHEDULE, READY, BACK, manifest())
        self.supply.machines = (*self.supply.machines, Machine(APP))
        self.user = get_user_model().objects.get(username=PERSON.actor)
        self.person = web_principal(self.user)
        self.agent = AGENT

    def test_every_order_of_a_workflow_keeps_its_promises(self):
        # CI's run is derandomized, so it replays the same orders every time;
        # an order a local run found is replayed below, so CI holds it too.
        run_state_machine_as_test(lambda: Workflows(self), settings=settings(max_examples=25, deadline=None))

    def test_an_agent_asking_a_press_whose_work_runs_is_answered_with_that_work(self):
        """The order the machine found: an ask of the press the person's
        merge answers was held, and listed as waiting while it asked a decision."""

        machine = Workflows(self)
        try:
            machine.promises_hold()
            machine.person_presses()
            machine.promises_hold()
            machine.agent_asks_to_approve(HEAD)
            machine.promises_hold()
            self.assertFalse(ApprovalRequest.objects.exists())
        finally:
            machine.teardown()

    def test_a_persons_press_makes_an_agents_ask_of_it_stale(self):
        """The other order: the agent asked first, and the person's own press
        ran the work it asked, so the ask is stale rather than left waiting."""

        machine = Workflows(self)
        try:
            machine.promises_hold()
            machine.agent_asks_to_approve(HEAD)
            machine.promises_hold()
            machine.person_presses_a_stale_link()
            machine.promises_hold()
            self.assertEqual(
                list(ApprovalRequest.objects.values_list("state", flat=True)), [ApprovalRequest.State.STALE]
            )
        finally:
            machine.teardown()

    def test_a_run_waiting_on_an_absent_worker_stays_listed_waiting(self):
        """The order the machine found: an approved run still queued for a
        worker gone six hours was read as ended, and its row left."""

        machine = Workflows(self)
        try:
            machine.promises_hold()
            machine.agent_asks_a_run_no_workflow_takes()
            machine.promises_hold()
            machine.person_decides("approval.approve")
            machine.promises_hold()
            machine.time_passes(360)
            machine.promises_hold()
            (row,) = [item for item in machine.queues[self.person.actor] if item["instance"].startswith("change:")]
            self.assertEqual(doing(row), Doing.WAITING)
        finally:
            machine.teardown()
