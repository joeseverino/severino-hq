"""The turn each playbook run waits for, in any order of the events that move the queue.

Runs are asked by a person, by an agent and by HQ, as a step of a
workflow or of none, on machines and playbooks they share or don't, while workers of two profiles claim, report, go quiet and
the agent is paused. An ask is answered with its own asker's same run while
that waits, HQ's takes the place of the one HQ left waiting, and nobody's ends
anybody else's, and each only for the step it is asked as: a waiting run is
ended or answered for only within its own workflow. After every step no two runs under way share a playbook or a
machine, and what a claim is offered is exactly each queued run that no run
under way or asked earlier shares one with: so none passes an older run, and
none waits for a run it shares nothing with. A server's publish is one more in
the queue, and it and a run wait for each other only where both change a machine.
"""

from dataclasses import replace
from datetime import timedelta
from unittest import mock, skipUnless

from django.db import transaction
from django.test import TestCase, tag

from hq.domains.control_plane.models import CapabilityRule, ManagedResource, OperationRequest
from hq.domains.jobs.runner import SCHEDULER
from hq.platform.core.example_estate.automation import numbered
from hq.platform.core.isolation_testing import forget_this_process
from hq.platform.core.models import AgentAccess, AgentIdentity
from hq.platform.core.testing import AGENT, operator, run_ended

from .. import automation_adoption
from ..automation_heads import HEAD
from ..automation_runs import READ_PROFILE, capability_name, queue_read, run_profile
from ..cadence import WORKER_WORK, note_automation
from ..capabilities import enveloped, run_capability
from ..claims import QUEUE_ORDER
from ..controller import claim_next_operation, claimable
from ..derivation_testing import frozen
from ..resource_operations import end, enqueue
from ..restart_flow import RESTART
from ..roles import Role, assign
from ..run_cancel import cancel_run
from ..security import (
    CLI_ACTOR,
    DEVICE_INTERFACE,
    JOB_INTERFACE,
    Principal,
    cli_principal,
    internal_principal,
    web_principal,
)
from ..work_runs import run_of, runs_on
from .procedures import APP, DB, EDGE, NEXT_REVISION, Supply, manifest

try:
    from hypothesis import settings, stateful
    from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
    from hypothesis.strategies import booleans, sampled_from
except ImportError:  # pragma: no cover - the image does not carry them
    HYPOTHESIS = False
else:
    HYPOTHESIS = True

WORKER = "example-worker"
PRIVILEGED = "example.package_admin"
READ = {"effect": "read", "retry": "safe", "inputs": {}}
CHECK = manifest(id="example.check", **READ)
LOOK = manifest(id="example.look", **READ)
UPGRADE = manifest(id="example.upgrade", inputs={}, privilege=PRIVILEGED)
# Its tasks reach one machine more than it runs on.
PULL = manifest(id="example.pull", inputs={}, privilege=PRIVILEGED, delegates_to=(EDGE,))
PLAYBOOKS = {each.id: each for each in (CHECK, LOOK, UPGRADE, PULL)}
State = OperationRequest.State
RUN = OperationRequest.Action.RUN
PUBLISHES = ("caddy.route", OperationRequest.Action.PUBLISH)
HQ = internal_principal("controller")
# What a run is asked as: no workflow's step, one of two of a workflow's instances, or another workflow's.
STEPS = (None, RESTART.flow("example-one"), RESTART.flow("example-two"), HEAD.flow("example-one"))


class RunTurnsTestCase(TestCase):
    def setUp(self):
        self.user = operator(username="example-operator")
        self.person = web_principal(self.user)
        AgentIdentity.objects.create(client_id=AGENT.actor, granted=["read"])
        self.supply = Supply(self, *PLAYBOOKS.values())
        self.keys = 0

    def ask(self, playbook, *hosts, principal=None, flow=None, preview=False) -> OperationRequest:
        """``playbook`` asked for as a press on its page is, as a step of ``flow`` where a link would name its instance."""

        self.keys += 1
        payload = {"hosts": list(hosts), "parameters": {}, **({"check": True} if preview else {})}
        name, key = capability_name(playbook), f"example-{self.keys}"
        with mock.patch("hq.platform.application.capabilities.filed_for", return_value=flow):
            answer = enveloped(run_capability(name, payload, principal=principal or self.person, idempotency_key=key))
        self.assertTrue(answer["ok"], answer)
        return OperationRequest.objects.get(pk=answer["operation"]["id"])

    def claim(self, profile=None):
        return claim_next_operation(WORKER, capabilities=WORKER_WORK, profile=profile)["operation"]


class WaitingRunTests(RunTurnsTestCase):
    def test_a_waiting_run_names_the_run_it_is_behind_and_one_reached_by_a_delegated_task_is_not_on_that_machine(self):
        pull = self.ask(PULL.id, APP)
        behind = self.ask(UPGRADE.id, EDGE, DB)
        last = self.ask(CHECK.id, DB)

        said = {run.pk: run_of(str(run.pk))[0].note for run in (pull, behind, last)}

        self.assertEqual(said[pull.pk], "")
        self.assertEqual(said[behind.pk], f"Runs after “{pull.title}” on {APP}.")
        self.assertEqual(said[last.pk], f"Runs after “{behind.title}” on {DB} and {EDGE}.")
        self.assertEqual([run.id for run in runs_on(EDGE)], [str(behind.pk)])

    def test_only_hq_and_the_shell_run_with_nobody_behind_them(self):
        cases = (
            ("HQ's schedule", internal_principal(SCHEDULER), True),
            ("the controller", HQ, True),
            ("the shell", cli_principal(), True),
            *(
                (f"a person's {door} under the name {name}", Principal(name, door, frozenset(), person_key=key), False)
                for name in (CLI_ACTOR, SCHEDULER, HQ.actor, self.user.username)
                for door, key in (
                    (JOB_INTERFACE, ""),
                    (JOB_INTERFACE, "example-key"),
                    (DEVICE_INTERFACE, "example-key"),
                )
            ),
            ("a person at the shell's door", replace(cli_principal(), person_key="example-key"), False),
            ("a person inside HQ", replace(HQ, person_key="example-key"), False),
            ("a device whose person is not known", Principal("example-phone", DEVICE_INTERFACE, frozenset()), False),
            ("another of HQ's own readers", internal_principal("approvals"), False),
            ("no known kind", Principal("example-nobody", "example-door", frozenset()), False),
        )
        for case, asker, runs in cases:
            with self.subTest(case), transaction.atomic():
                run = self.ask(UPGRADE.id, APP)
                OperationRequest.objects.update(
                    requested_actor=asker.actor,
                    requested_interface=asker.interface,
                    requested_person_key=asker.person_key,
                )
                self.assertEqual(self.claim() is not None, runs)
                run.refresh_from_db()
                self.assertEqual(run.state, State.CLAIMED if runs else State.FAILED)
                transaction.set_rollback(True)

    def test_a_run_whose_playbook_or_asker_s_right_changed_as_it_waited_ends_refused(self):
        def adopted_anew():
            self.supply(CHECK.model_copy(update={"revision": NEXT_REVISION}), LOOK, PULL)

        def denied():
            CapabilityRule.objects.create(subject=AGENT.actor, capability=capability_name(CHECK.id), rule="deny")

        cases = (
            ("nothing changed", self.person, UPGRADE, lambda: None, True),
            ("an agent's own read", AGENT, CHECK, lambda: None, True),
            ("its playbook adopted anew", self.person, CHECK, adopted_anew, False),
            ("its playbook dropped", self.person, UPGRADE, adopted_anew, False),
            ("its asker no operator now", self.person, UPGRADE, lambda: assign(self.user, Role.VIEWER), False),
            ("its asker's account gone", self.person, UPGRADE, type(self.user).objects.all().delete, False),
            ("its agent denied it", AGENT, CHECK, denied, False),
            ("its agent's grant gone", AGENT, CHECK, lambda: AgentIdentity.objects.update(granted=[]), False),
        )
        for case, asker, playbook, changes, runs in cases:
            with self.subTest(case), transaction.atomic():
                run = self.ask(playbook.id, APP, principal=asker)
                changes()
                self.assertEqual(self.claim() is not None, runs)
                run.refresh_from_db()
                if not runs:
                    self.assertEqual((run.state, run.result["outcome"]["ending"]), (State.FAILED, "refused"))
                transaction.set_rollback(True)
            automation_adoption.catch_up()
            self.user.refresh_from_db()


if HYPOTHESIS:

    class Turns(RuleBasedStateMachine):
        """The queue of runs, with two profiles' workers, a clock and the agents' pause."""

        def __init__(self, test: RunTurnsTestCase):
            super().__init__()
            self.test = test
            self._clock = frozen()
            self.clock = self._clock.__enter__()
            self._ids = numbered()
            self._ids.__enter__()
            forget_this_process()
            automation_adoption.catch_up()
            self._savepoint = transaction.atomic()
            self._savepoint.__enter__()
            self.paused = False
            # The step each run was first asked as.
            self.steps = {}
            self.sites = 0

        def teardown(self):
            transaction.set_rollback(True)
            self._savepoint.__exit__(None, None, None)
            self._ids.__exit__(None, None, None)
            self._clock.__exit__(None, None, None)

        @rule(
            playbook=sampled_from(sorted(PLAYBOOKS)),
            hosts=sampled_from(((APP,), (DB,), (EDGE,), (APP, DB), (DB, EDGE))),
            flow=sampled_from(STEPS),
            at_once=booleans(),
            preview=booleans(),
        )
        def person_asks(self, playbook, hosts, flow, at_once, preview):
            preview = preview and PLAYBOOKS[playbook].effect.changes
            self._asks(playbook, hosts, self.test.person, flow, at_once=at_once, preview=preview)

        @rule(server=sampled_from((APP, EDGE)))
        def a_site_is_published(self, server):
            self.sites += 1
            spec = {"connection_ref": server, "domain": f"site-{self.sites}.example.com", "upstream": "8080"}
            route = ManagedResource.objects.create(key=f"site-{self.sites}", kind=PUBLISHES[0], spec=spec)
            self._acting(
                lambda: enqueue(
                    PUBLISHES[1],
                    lambda: (
                        route,
                        {"input": {"server": server, "generation": route.generation, "was": None, "now": None}},
                    ),
                )
            )

        @rule()
        def controller_claims_a_publish(self):
            claimed = self._acting(
                lambda: claim_next_operation("example-controller", capabilities=(PUBLISHES,))["operation"]
            )
            waiting = self._runs(State.QUEUED, PUBLISHES[1])
            assert claimed or not self._due(waiting), f"the controller left {self._due(waiting)}, whose turn came"

        @precondition(lambda self: self._runs(State.CLAIMED, PUBLISHES[1]))
        @rule()
        def controller_reports_a_publish(self):
            publish = self._runs(State.CLAIMED, PUBLISHES[1])[0]
            self._acting(lambda: end(publish, State.FAILED, {"ok": False, "message": "Example."}))

        @precondition(lambda self: not self.paused)
        @rule(playbook=sampled_from((CHECK.id, LOOK.id)), host=sampled_from((APP, DB)), flow=sampled_from(STEPS))
        def agent_asks(self, playbook, host, flow):
            self._asks(playbook, (host,), AGENT, flow)

        def _asks(self, playbook, hosts, asker, flow, *, at_once=False, preview=False):
            waiting = self._runs(State.QUEUED, RUN)
            alike = self._alike(waiting, playbook, hosts, asker, preview)
            same = [run for run in alike if self.steps[run.pk] == flow]
            run = self._acting(
                lambda: self.test.ask(playbook, *hosts, principal=asker, flow=flow, preview=preview), at_once=at_once
            )
            self.steps.setdefault(run.pk, flow)
            assert [run] == same or (not same and run not in waiting), f"{run} answers an ask {same} waits for"
            assert {*waiting, run} == {*self._runs(State.QUEUED, RUN)}, "an ask ended a run that waits"

        @rule(playbook=sampled_from((CHECK.id, LOOK.id)), host=sampled_from((APP, DB)), flow=sampled_from(STEPS))
        def hq_asks(self, playbook, host, flow):
            def workflow(step):
                return step.sequence if step else ""

            waiting = self._runs(State.QUEUED, RUN)
            left = self._alike(waiting, playbook, (host,), HQ)
            older = [run for run in left if workflow(self.steps[run.pk]) == workflow(flow)]
            self.test.keys += 1
            asked = {"principal": HQ, "once": f"example-{self.test.keys}", "hosts": (host,), "flow": flow}
            assert self._acting(lambda: queue_read(PLAYBOOKS[playbook], **asked)) == ""
            ended = [run for run in waiting if run not in self._runs(State.QUEUED, RUN)]
            assert ended == older, f"HQ's ask ended {ended}, where HQ had left {older} waiting"
            self.steps |= {run.pk: flow for run in self._runs(State.QUEUED, RUN) if run.pk not in self.steps}

        @staticmethod
        def _alike(runs, playbook, hosts, asker, preview=False) -> list[OperationRequest]:
            asked = playbook, {*hosts}, asker.actor, preview
            return [
                run
                for run in runs
                if (run.input["operation"], {*run.input["hosts"]}, run.requested_actor, "check" in run.input) == asked
            ]

        @rule(paused=booleans())
        def agents_are_paused(self, paused):
            self.paused = paused
            AgentAccess.objects.update_or_create(pk=1, defaults={"paused": paused})

        @rule(profile=sampled_from((READ_PROFILE, PRIVILEGED)))
        def worker_claims(self, profile):
            """The profile's worker is handed the oldest run of its own whose turn came, once work nobody holds is let go."""

            claimed = self._acting(lambda: self.test.claim(profile))
            waiting = [run for run in self._runs(State.QUEUED, RUN) if run_profile(run) == profile]
            assert claimed or not self._due(waiting), f"a worker left {self._due(waiting)}, whose turn came"

        @precondition(lambda self: self._runs(State.CLAIMED, RUN))
        @rule(ending=sampled_from(("succeeded", "task_failed")))
        def worker_reports(self, ending):
            run = self._runs(State.CLAIMED, RUN)[0]
            if run.lease.expires_at > self.clock.at:
                said = {} if ending == "succeeded" else {"task": "Do what it does", "host": APP}
                self._acting(lambda: run_ended(str(run.pk), WORKER, ending=ending, **said))

        @precondition(lambda self: self._runs(State.QUEUED, RUN))
        @rule()
        def person_cancels_the_oldest(self):
            run = self._runs(State.QUEUED, RUN)[0]
            self._acting(lambda: cancel_run(None, principal=self.test.person, current=run))

        @rule()
        def time_passes(self):
            """Long enough that a worker which claimed a run and said nothing since holds it no more. The host asks for each profile meanwhile."""

            self.clock.shift(timedelta(minutes=16))
            for profile in (READ_PROFILE, PRIVILEGED):
                note_automation(profile)

        @invariant()
        def turns_hold(self):
            claimed, queued = self._runs(State.CLAIMED), self._runs(State.QUEUED)
            shared = [(str(one.pk), str(other.pk)) for one in claimed for other in claimed if self._share(one, other)]
            assert not shared, f"runs under way at once share a playbook or a machine: {shared}"
            offered, due = set(claimable((*WORKER_WORK, PUBLISHES)).values_list("pk", flat=True)), self._due(queued)
            assert offered == due, f"a claim is offered {offered}, where the turn of {due} came"

        def _due(self, queued) -> set:
            """Of ``queued``, each run whose turn came: its asker is not paused, and
            it shares nothing with one under way or an older one that can run."""

            under_way = self._runs(State.CLAIMED)
            runs = [run for run in self._runs(State.QUEUED) if not self._held(run)]
            return {
                run.pk
                for run in queued
                if run in runs and not any(self._share(run, each) for each in (*under_way, *runs[: runs.index(run)]))
            }

        def _held(self, run) -> bool:
            return self.paused and run.requested_actor == AGENT.actor

        @staticmethod
        def _share(one, other) -> bool:
            def acts_on(run):
                """Its machines, and whether it changes them."""

                if run.action == PUBLISHES[1]:
                    return {run.input["server"]}, True
                playbook = PLAYBOOKS[run.input["operation"]]
                changes = playbook.effect.changes and "check" not in run.input
                return {*run.input["hosts"], *playbook.delegates_to}, changes

            (on, changes), (beside, moves) = acts_on(one), acts_on(other)
            clash = one.action == other.action or (changes and moves)
            return one != other and clash and (one.resource_id == other.resource_id or bool(on & beside))

        @staticmethod
        def _runs(state, *actions) -> list[OperationRequest]:
            """The runs and publishes in ``state``, or those of ``actions``, as a claim takes them."""

            found = OperationRequest.objects.filter(state=state, action__in=actions or (RUN, PUBLISHES[1]))
            return list(found.select_related("resource").order_by(*QUEUE_ORDER))

        def _acting(self, act, *, at_once=False):
            """``act``, a moment after the last unless ``at_once``, with the
            worker rung for it wherever a run left what it held while another waits."""

            if not at_once:
                self.clock.shift(timedelta(seconds=1))
            stood = dict(OperationRequest.objects.values_list("pk", "state"))
            with (
                mock.patch("hq.platform.application.cadence._ring", return_value=True) as ring,
                self.test.captureOnCommitCallbacks(execute=True),
            ):
                answer = act()
            stands = OperationRequest.objects.in_bulk(stood)
            # A publish given back to the queue is still ahead of what waits for it.
            stays = {RUN: (State.CLAIMED,), PUBLISHES[1]: (State.CLAIMED, State.QUEUED)}
            left = [pk for pk, state in stood.items() if stands[pk].state not in (state, *stays[stands[pk].action])]
            if left and self._runs(State.QUEUED, RUN):
                assert mock.call("automation") in ring.mock_calls, f"{left} left and no worker was rung for the next"
            return answer


@tag("walk")
@skipUnless(HYPOTHESIS, "hypothesis is a development tool")
class RunTurnsTests(RunTurnsTestCase):
    def test_every_order_of_the_queue_keeps_each_run_its_turn(self):
        stateful.run_state_machine_as_test(
            lambda: Turns(self), settings=settings(max_examples=20, stateful_step_count=25, deadline=None)
        )
