"""A managed record's whole life, in any order Hypothesis finds.

One internal DNS record is declared, applied, changed at AdGuard behind HQ's
back, kept as live, switched off and on, removed and adopted, between sweeps
that list AdGuard, carry it or read another kind. A fake AdGuard holds the
records and a fake controller does what HQ hands it. After each step HQ keeps
the promises below; a broken one prints the shortest list of steps that breaks it.
"""

import json
from datetime import timedelta
from unittest import mock, skipUnless

from django.test import TestCase, override_settings, tag
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, OperationLease, OperationRequest
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.tests import bridge_client
from hq.platform.application.tests.consent import consented, pressed
from hq.platform.core.testing import managing_everything, one_example

from .. import claims
from ..adoption import ADOPT
from ..claims import TRIES, release_lapsed
from ..controller import ControllerReport, claim_next_operation, report_operation
from ..findings.derived import derive_findings
from ..infrastructure import ManagedResourceCommand, managed, save_managed_resource
from ..inventory import record_identity
from ..record_errors import PolicyError
from ..report_testing import bridged
from ..resource_operations import OperationCommand, accept_observed, request_lifecycle, request_removal
from ..security import cli_principal
from ..topology import derive_topology
from .inventory_records import a_sweep

try:
    from hypothesis import settings
    from hypothesis.stateful import (
        Bundle,
        RuleBasedStateMachine,
        consumes,
        invariant,
        multiple,
        precondition,
        rule,
        run_state_machine_as_test,
    )
    from hypothesis.strategies import sampled_from
except ImportError:  # pragma: no cover - the image does not carry them
    HYPOTHESIS = False
else:
    HYPOTHESIS = True

KIND = "adguard.rewrite"
DOMAINS = ("app.example.com", "tool.example.com", "wiki.example.com")
# Two answers for one record of a name, and one for the other it may hold beside it.
ANSWERS = ("192.0.2.10", "192.0.2.20", "2001:db8::10")
CONTROLLER = "example-controller"
CARRIED = {"ok": True, "records": [], "carried": True}
FAILED = {"ok": False, "records": [], "error": "unreachable"}
# The controller tries AdGuard on every pass, so a sweep that reads it or
# fails to stands for one pass; one that carries it or reads another kind
# stands for a moment between two passes and takes no time.
READ_EVERY = timedelta(minutes=20)
# The record an order made last.
KEY = object()
CONTAINER = {"connection_ref": "example-portainer", "host": "edge", "name": "app"}
APP = DOMAINS[0]
FIRST, OTHER, BESIDE = ANSWERS
APPLIED = (("create", APP, FIRST), ("apply", KEY))
# Orders the machine found, each replayed after it, so CI holds what one local run met.
ORDERS = {
    "HQ's own apply moves no read of the others while their kind cannot be read": (
        ("changed_at_adguard", APP, FIRST),
        ("sweep",),
        *[("sweep_failing_read",)] * 4,
        ("create", DOMAINS[1], OTHER),
        ("apply", KEY),
        ("look_at_findings",),
    ),
    "keeping a change made at AdGuard settles it at once, with no read to wait for": (
        *APPLIED,
        ("changed_at_adguard", APP, OTHER),
        ("sweep",),
        ("keep_what_is_live", KEY),
        ("look_at_findings",),
    ),
    # The sweeps while it was off never moved when it was seen.
    **{
        f"a record enabled again is judged by the last read, which found {live}": (
            *APPLIED,
            ("switch_off", KEY),
            ("changed_at_adguard", APP, live),
            *[("sweep",)] * 4,
            ("switch_on", KEY),
            ("look_at_findings",),
        )
        for live in (FIRST, OTHER)
    },
    "a read its removal overtook, which the controller carries, takes nothing back": (
        *APPLIED,
        ("sweep",),
        ("remove", KEY),
        ("the_same_sweep_again",),
    ),
    # The read before the apply lists what the apply replaced.
    "keeping after HQ's own apply waits for the read after it": (
        ("create", APP, FIRST),
        ("changed_at_adguard", APP, OTHER),
        ("sweep",),
        ("apply", KEY),
        ("keep_what_is_live", KEY),
        ("still_answers", KEY, FIRST),
        ("sweep",),
        ("keep_what_is_live", KEY),
        ("look_at_findings",),
    ),
    "a record another declaration stands for is not declared again": (
        ("create", APP, FIRST),
        ("create", APP, OTHER),
    ),
    "a name's IPv4 and IPv6 records live and go apart": (
        *APPLIED,
        ("create", APP, BESIDE),
        ("apply", KEY),
        ("sweep",),
        ("remove", KEY),
        ("sweep",),
        ("at_adguard", APP, FIRST),
    ),
    # A failed first read is no read; one after an empty read keeps that read's moment.
    "a kind's read moment is only ever a read that answered": (
        ("sweep_failing_read",),
        ("look_at_findings",),
        ("sweep",),
        ("sweep_failing_read",),
        ("look_at_findings",),
    ),
}
# The rules a state HQ brought about itself must never raise.
OWN_DOING = ("never-observed", "reconciled-but-still-wrong", "skipped-by-a-sweep", "reporting-a-fault")


def _identity(domain: str, answer: str) -> tuple[str, ...]:
    return record_identity(KIND, {"domain": domain, "answer": answer})


if HYPOTHESIS:

    class RecordLife(RuleBasedStateMachine):
        """HQ and a fake AdGuard, with what HQ promises held between them."""

        declarations = Bundle("declarations")

        def __init__(self):
            super().__init__()
            assert not ManagedResource.objects.exists(), "an example began with another's declarations"
            assert not ProviderInventory.objects.exists(), "an example began with another's sweep"
            self.principal = cli_principal()
            self._example = one_example()
            self._moment = self._example.__enter__()[0]
            # AdGuard's rewrites, each a domain and its answer by what makes
            # it that record, in the order it lists them.
            self.live: dict[tuple[str, ...], tuple[str, str]] = {}
            # Records HQ removed at AdGuard that no sweep since has listed.
            self.removed: list[tuple[str, ...]] = []
            # Records changed at AdGuard since HQ last read or wrote them.
            self.disturbed: list[tuple[str, ...]] = []
            self.last_sweep: dict | None = None
            # Whether the controller acted on the kind since the last report.
            self.acted = False
            # When a sweep last read the kind with an answer, and what it listed.
            self.answered_at = None
            self.listed: set[tuple[str, ...]] = set()
            self.asked = 0

        def teardown(self):
            self._example.__exit__(None, None, None)

        # What HQ is asked to do.

        @rule(target=declarations, domain=sampled_from(DOMAINS), answer=sampled_from(ANSWERS))
        def create(self, domain, answer):
            identity = _identity(domain, answer)
            holder = ManagedResource.objects.filter(kind=KIND, identity=list(identity)).first()
            key = self._ask("declared")
            try:
                save_managed_resource(
                    ManagedResourceCommand(key=key, kind=KIND, spec={"domain": domain, "answer": answer}),
                    consented=consented(self.principal),
                )
            except PolicyError as refused:
                assert holder is not None and holder.key in str(refused), f"{domain} was refused: {refused}"
                return multiple()
            self.removed = [other for other in self.removed if other != identity]
            return key

        @rule(key=declarations)
        def apply(self, key):
            if ManagedResource.objects.get(key=key).enabled:
                request_lifecycle(
                    OperationCommand(),
                    consented=consented(self.principal),
                    current=managed().record(key),
                    action=OperationRequest.Action.RECONCILE,
                )
            self._controller("reconcile")

        @rule(
            key=declarations,
            lets_go=sampled_from(("lapsed", "limited", "refused")),
            tried=sampled_from((1, TRIES)),
            off=sampled_from((False, True)),
        )
        def work_let_go(self, key, lets_go, tried, off):
            """An apply its controller takes ``tried`` times and never ends: its
            lease runs out, its allowance is spent, or HQ refuses its report."""

            if not ManagedResource.objects.get(key=key).enabled:
                return
            request_lifecycle(
                OperationCommand(),
                consented=consented(self.principal),
                current=managed().record(key),
                action=OperationRequest.Action.RECONCILE,
            )
            asked = OperationRequest.objects.get(resource__key=key, action="reconcile", completed_at=None)
            for left in reversed(range(tried)):
                if not self._controller("reconcile", until=asked):
                    return  # It waits for a read, or its live record changed.
                switched = off and not left
                if switched:
                    self._switch(key, enabled=False)
                self._let_go(asked, lets_go)
                asked.refresh_from_db()
                ended = (asked.state, asked.result.get("reason"))
                if lets_go == "refused":
                    assert ended == ("failed", "ReportRefused"), f"work whose report HQ refused is {ended}"
                    assert "generation" in asked.result["message"], f"it ended without why: {asked.result}"
                    return
                if switched:
                    assert ended == ("cancelled", "SwitchedOff"), f"work disabled as it was done is {ended}"
                elif lets_go == "lapsed" and asked.attempt_count >= TRIES:
                    assert ended == ("failed", "Lapsed"), f"work that lapsed {asked.attempt_count} times is {ended}"
                else:
                    assert asked.state == "queued", f"work {lets_go} is {ended}"
                if asked.state != "queued":
                    assert asked.instance.ended_at, "work that ended left its workflow open"
                    return
                # The read its allowance, or the live record it goes over, waits for.
                self.sweep()

        @rule(
            verb=sampled_from(("stop", "restart")),
            own=sampled_from((False, True)),
            since=sampled_from((False, True)),
            answered=sampled_from((False, True)),
        )
        def acts_once(self, verb, own, since, answered):
            """A stop or a restart whose answer never came, or came once HQ was
            back: of HQ's own container or another, and with HQ started again
            ``since`` its claim or not."""

            app, _ = ManagedResource.objects.get_or_create(key="app", kind=CONTAINER_KIND, defaults={"spec": CONTAINER})
            request_lifecycle(
                OperationCommand(), consented=consented(self.principal), current=managed().record(app.key), action=verb
            )
            asked = claim_next_operation(CONTROLLER, capabilities=((CONTAINER_KIND, verb),))["operation"]["id"]
            started = timezone.now() + timedelta(seconds=1 if since else -1)
            mine = mock.patch.object(claims, "is_own", lambda *at: own and at == ("edge", "app"))
            with mine, override_settings(BOOTED_AT=started):
                if answered:
                    generation = OperationRequest.objects.get(pk=asked).input["generation"]
                    read = ControllerReport(success=True, observed_generation=generation, message="app is exited.")
                    report_operation(asked, read, controller_id=CONTROLLER)
                else:
                    self._let_go(None, "lapsed")
            ended = OperationRequest.objects.get(pk=asked)
            assert ended.attempt_count == 1 and ended.completed_at, f"a {verb} that lapsed is {ended.state}"
            known = answered or (own and since)
            assert ended.state == ("succeeded" if known else "cancelled"), f"it ended {ended.state}"
            if known:
                # HQ runs again, whatever the worker read of the container it stopped.
                said = {"stop": "HQ stopped, then started again.", "restart": "HQ restarted."}
                assert ended.result["message"] == (said[verb] if own and since else "app is exited.")
            again = claim_next_operation(CONTROLLER, capabilities=((CONTAINER_KIND, verb),))
            assert not again["operation"], f"HQ asked for a {verb} again"

        @rule(key=declarations)
        def keep_what_is_live(self, key):
            # Refused when no sweep has listed it since: there is nothing live to keep.
            try:
                accept_observed(OperationCommand(), consented=consented(self.principal), current=managed().record(key))
            except PolicyError:
                return
            # What it kept is what HQ read, so unless AdGuard changed since,
            # the press settles it.
            kept = ManagedResource.objects.get(key=key)
            if kept.enabled and tuple(kept.identity) not in self.disturbed:
                assert f"resource:{key}" in self._settled(), f"keeping the live {kept.identity} left it unsettled"

        @rule(key=declarations)
        def switch_off(self, key):
            self._switch(key, enabled=False)

        @rule(key=declarations)
        def switch_on(self, key):
            self._switch(key, enabled=True)

        @rule(key=consumes(declarations))
        def remove(self, key):
            request_removal(OperationCommand(), consented=consented(self.principal), current=managed().record(key))
            asked = OperationRequest.objects.get(resource__key=key, action="delete", completed_at=None)
            self._controller("delete")
            assert not ManagedResource.objects.filter(key=key).exists(), "a confirmed removal kept its declaration"
            left = OperationRequest.objects.filter(pk=asked.pk).values_list("state", "resource").first()
            assert left == ("succeeded", None), f"the removal of {key} is answered as {left}"

        @rule(target=declarations, domain=sampled_from(DOMAINS))
        def adopt_by_hand(self, domain):
            saved = pressed(ADOPT, kind=KIND, hostname=domain)
            return saved["resource"]["key"] if saved["ok"] else multiple()

        # What happens at AdGuard without HQ.

        @rule(domain=sampled_from(DOMAINS), answer=sampled_from(ANSWERS))
        def changed_at_adguard(self, domain, answer):
            self.live[_identity(domain, answer)] = domain, answer
            self._disturb(_identity(domain, answer))

        @rule(domain=sampled_from(DOMAINS), answer=sampled_from(ANSWERS))
        def deleted_at_adguard(self, domain, answer):
            self.live.pop(_identity(domain, answer), None)
            self._disturb(_identity(domain, answer))

        # What the controller reads.

        @rule(target=declarations)
        def sweep(self):
            payload = a_sweep(**{KIND: [self._record(*each) for each in self.live.values()]})
            self.disturbed = []
            self._moment.shift(READ_EVERY)
            return self._sweep(payload)

        @rule(target=declarations)
        def sweep_failing_read(self):
            self._moment.shift(READ_EVERY)
            return self._sweep({KIND: FAILED})

        @rule(target=declarations)
        def sweep_carrying_it(self):
            return self._sweep({KIND: CARRIED})

        @rule(target=declarations)
        def sweep_of_another_kind(self):
            return self._sweep(a_sweep(**{"cloudflare.dns_record": []}))

        @precondition(lambda self: self.last_sweep is not None)
        @rule(target=declarations)
        def the_same_sweep_again(self):
            before = self._declared_state()
            # A kind the controller acted on since that read is left out, as
            # its queue settles a read an act overtook.
            payload = {kind: report for kind, report in self.last_sweep.items() if not (self.acted and kind == KIND)}
            adopted = self._sweep(payload)
            after = self._declared_state()
            assert {key: after.get(key) for key in before} == before, (
                f"a sweep that repeats the last one changed a declaration: {before} became {after}"
            )
            return adopted

        @rule()
        def look_at_findings(self):
            settled = self._settled()
            topology = derive_topology(principal=self.principal)
            rules = {(finding.rule, finding.subject) for finding in derive_findings(topology, principal=self.principal)}
            raised = [(rule, subject) for rule, subject in rules if rule in OWN_DOING and subject in settled]
            assert not raised, f"HQ raised a finding about a record it settled itself: {raised}"
            listed = [
                resource.identity
                for resource in ManagedResource.objects.filter(kind=KIND)
                if tuple(resource.identity) in self.listed
                and ("skipped-by-a-sweep", f"resource:{resource.key}") in rules
            ]
            assert not listed, f"HQ called missing a record its last read listed: {listed}"
            read = dict(topology.kinds_read).get(KIND)
            assert read == self.answered_at, (
                f"the kind's read moment is {read}, its last answered read {self.answered_at}"
            )

        # The promises.

        # One invariant rather than one per promise: Hypothesis prints each
        # invariant after every step of a failing case.
        @invariant()
        def promises_hold(self):
            identities = [record_identity(KIND, spec) for spec in self._specs()]
            back = [identity for identity in self.removed if identity in identities]
            assert not back, f"HQ declared again a record it removed: {back}"
            twice = sorted({identity for identity in identities if identities.count(identity) > 1})
            assert not twice, f"two declarations hold one record: {twice}"

        # The fakes.

        def _let_go(self, operation, how):
            if how == "lapsed":
                OperationLease.objects.update(expires_at=timezone.now())
                release_lapsed(timezone.now())
                return
            generation = operation.input["generation"] + (how == "refused")
            report = {"success": False, "observed_generation": generation, "limited": how == "limited"}
            named = {"controller-id": CONTROLLER, "operation": str(operation.pk)}
            answer = bridge_client.request("/report", query=named, body=json.dumps(report).encode())
            assert (answer.status == 200) == (how == "limited"), answer.body

        def _controller(self, action, *, until=None):
            """Claim and complete every queued ``action``, as the controller does,
            or each before ``until``, claimed and left; whether it was."""

            while (claim := claim_next_operation(CONTROLLER, capabilities=((KIND, action),)))["operation"]:
                operation = OperationRequest.objects.select_related("resource").get(pk=claim["operation"]["id"])
                if operation == until:
                    return True
                spec = claim["resource"]["spec"]
                domain, answer = spec["domain"], spec["answer"]
                identity = _identity(domain, answer)
                self.acted = True
                if action == "reconcile":
                    assert claim["resource"]["enabled"], f"HQ handed its controller a change to switched-off {domain}"
                    self.live[identity] = domain, answer
                    status = self._record(domain, answer)
                    reason, said = "Reconciled", "The AdGuard record is as HQ set it."
                else:
                    reason = "Removed" if self.live.pop(identity, None) is not None else "Absent"
                    status, said = {"domain": domain, "removed": True}, ""
                    self.removed.append(identity)
                self.disturbed = [other for other in self.disturbed if other != identity]
                report_operation(
                    str(operation.pk),
                    ControllerReport(
                        success=True,
                        observed_generation=operation.input["generation"],
                        status=status,
                        conditions=[{"type": "Ready", "status": True, "reason": reason, "message": said}],
                    ),
                    controller_id=CONTROLLER,
                )
            return False

        def _sweep(self, payload):
            # A read that lists a record HQ removed is AdGuard's word that it is back.
            listed = [
                _identity(record["domain"], record["answer"]) for record in payload.get(KIND, {}).get("records", ())
            ]
            self.removed = [identity for identity in self.removed if identity not in listed]
            self.last_sweep = payload
            self.acted = False
            report = payload.get(KIND, {})
            if report.get("ok") and not report.get("carried"):
                self.answered_at = timezone.now()
                self.listed = set(listed)
            adopted = bridged("inventory", payload)["adopted"]
            return multiple(*adopted)

        @staticmethod
        def _record(domain, answer):
            return {"domain": domain, "answer": answer, "enabled": True}

        def _switch(self, key, *, enabled):
            resource = ManagedResource.objects.get(key=key)
            save_managed_resource(
                ManagedResourceCommand(key=key, kind=KIND, spec=resource.spec, enabled=enabled),
                consented=consented(self.principal),
                current=managed().record(key),
                sent=frozenset({"enabled"}),
            )

        def _ask(self, verb):
            self.asked += 1
            return f"{verb}-{self.asked}"

        def _disturb(self, identity):
            if identity not in self.disturbed:
                self.disturbed.append(identity)

        def still_answers(self, key, answer):
            """An order's own step: ``key`` declares ``answer``."""

            assert ManagedResource.objects.get(key=key).spec["answer"] == answer

        def at_adguard(self, *each):
            """An order's own step: AdGuard holds ``each``, one domain and its answer, and nothing else."""

            assert [*self.live.values()] == [each]

        def _specs(self):
            return list(ManagedResource.objects.filter(kind=KIND).order_by("pk").values_list("spec", flat=True))

        def _declared_state(self):
            return {
                key: (spec, enabled, generation)
                for key, spec, enabled, generation in ManagedResource.objects.filter(kind=KIND).values_list(
                    "key", "spec", "enabled", "generation"
                )
            }

        def _settled(self):
            """The declarations whose state HQ brought about and has seen: on,
            applied as declared, matching AdGuard, and untouched there since."""

            return [
                f"resource:{resource.key}"
                for resource in ManagedResource.objects.filter(kind=KIND, enabled=True)
                if resource.last_observed_at
                and resource.observed_generation == resource.generation
                and self.live.get(tuple(resource.identity)) == (resource.spec["domain"], resource.spec["answer"])
                and tuple(resource.identity) not in self.disturbed
            ]


@skipUnless(HYPOTHESIS, "hypothesis is a development tool")
class RecordLifeTests(TestCase):
    def setUp(self):
        super().setUp()
        managing_everything()

    @tag("walk")
    def test_every_order_of_a_record_s_life_keeps_hqs_promises(self):
        # CI's run is derandomized, so it replays the same 25 orders every time
        # and finds a new one only where those reach it; an order a local run
        # found is replayed below, so CI holds it too.
        run_state_machine_as_test(RecordLife, settings=settings(max_examples=25))

    def test_each_order_the_machine_once_broke_keeps_them(self):
        for said, order in ORDERS.items():
            with self.subTest(said):
                machine, key = RecordLife(), ""
                try:
                    for step, *given in order:
                        made = getattr(machine, step)(*(key if each is KEY else each for each in given))
                        key = made if step == "create" else key
                        machine.promises_hold()
                finally:
                    machine.teardown()
