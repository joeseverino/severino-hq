"""A managed record's whole life, in any order Hypothesis finds.

One internal DNS record is declared, applied, changed at AdGuard behind HQ's
back, kept as live, switched off and on, removed and adopted, between sweeps
that list AdGuard, carry it or read another kind. A fake AdGuard holds the
records and a fake controller does what HQ hands it. After each step HQ keeps
the promises below; a broken one prints the shortest list of steps that breaks
it. A machine whose steps choose among records by their ids draws those ids
with ``example_estate.automation.numbered()``, so a failure it finds replays.
"""

from datetime import timedelta
from unittest import skipUnless

from django.db import transaction
from django.test import TestCase, tag
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.tests.consent import consented, pressed
from hq.platform.core.isolation_testing import forget_this_process
from hq.platform.core.testing import managing_everything

from ..adoption import ADOPT
from ..controller import ControllerReport, claim_next_operation, report_operation
from ..derivation_testing import frozen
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
ANSWERS = ("192.0.2.10", "192.0.2.20")
CONTROLLER = "example-controller"
CARRIED = {"ok": True, "records": [], "carried": True}
FAILED = {"ok": False, "records": [], "error": "unreachable"}
# The controller tries AdGuard on every pass, so a sweep that reads it or
# fails to stands for one pass; one that carries it or reads another kind
# stands for a moment between two passes and takes no time.
READ_EVERY = timedelta(minutes=20)
# The rules a state HQ brought about itself must never raise.
OWN_DOING = ("never-observed", "reconciled-but-still-wrong", "skipped-by-a-sweep", "reporting-a-fault")


def _identity(domain: str) -> tuple[str, ...]:
    return record_identity(KIND, {"domain": domain})


if HYPOTHESIS:

    class RecordLife(RuleBasedStateMachine):
        """HQ and a fake AdGuard, with what HQ promises held between them."""

        declarations = Bundle("declarations")

        def __init__(self):
            super().__init__()
            assert not ManagedResource.objects.exists(), "an example began with another's declarations"
            assert not ProviderInventory.objects.exists(), "an example began with another's sweep"
            self.principal = cli_principal()
            forget_this_process()
            # One savepoint per example, rolled back in teardown, so each starts
            # from the test's own rows. Opened last: Hypothesis tears down only
            # a machine it has, and a savepoint left open would end the test's
            # own transaction in place of it.
            self._clock = frozen()
            self._moment = self._clock.__enter__()
            self._savepoint = transaction.atomic()
            self._savepoint.__enter__()
            # AdGuard's rewrites, domain to answer, in the order it lists them.
            self.live: dict[str, str] = {}
            # Domains HQ removed at AdGuard that no sweep since has listed.
            self.removed: list[str] = []
            # Domains changed at AdGuard since HQ last read or wrote them.
            self.disturbed: list[str] = []
            self.last_sweep: dict | None = None
            # Whether the controller acted on the kind since the last report.
            self.acted = False
            # When a sweep last read the kind with an answer, and what it listed.
            self.answered_at = None
            self.listed: set[str] = set()
            self.asked = 0

        def teardown(self):
            transaction.set_rollback(True)
            self._savepoint.__exit__(None, None, None)
            self._clock.__exit__(None, None, None)

        # What HQ is asked to do.

        @rule(target=declarations, domain=sampled_from(DOMAINS), answer=sampled_from(ANSWERS))
        def create(self, domain, answer):
            if self._declared(domain):
                return multiple()
            key = self._ask("declared")
            save_managed_resource(
                ManagedResourceCommand(key=key, kind=KIND, spec={"domain": domain, "answer": answer}),
                consented=consented(self.principal),
            )
            self._forget_removed(domain)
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
            domain = kept.spec["domain"]
            if kept.enabled and domain not in self.disturbed:
                assert f"resource:{key}" in self._settled(), f"keeping the live {domain} left it unsettled"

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
            self.live[domain] = answer
            self._disturb(domain)

        @rule(domain=sampled_from(DOMAINS))
        def deleted_at_adguard(self, domain):
            self.live.pop(domain, None)
            self._disturb(domain)

        # What the controller reads.

        @rule(target=declarations)
        def sweep(self):
            payload = a_sweep(**{KIND: [self._record(domain, answer) for domain, answer in self.live.items()]})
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
                resource.spec["domain"]
                for resource in ManagedResource.objects.filter(kind=KIND, spec__domain__in=self.listed)
                if ("skipped-by-a-sweep", f"resource:{resource.key}") in rules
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
            back = [domain for domain in self.removed if _identity(domain) in identities]
            assert not back, f"HQ declared again a record it removed: {back}"
            twice = sorted({identity for identity in identities if identities.count(identity) > 1})
            assert not twice, f"two declarations hold one record: {twice}"

        # The fakes.

        def _controller(self, action):
            """Claim and complete every queued ``action``, as the controller does."""

            while (claim := claim_next_operation(CONTROLLER, capabilities=((KIND, action),)))["operation"]:
                operation = OperationRequest.objects.select_related("resource").get(pk=claim["operation"]["id"])
                spec = claim["resource"]["spec"]
                domain = spec["domain"]
                self.acted = True
                if action == "reconcile":
                    assert claim["resource"]["enabled"], f"HQ handed its controller a change to switched-off {domain}"
                    self.live[domain] = spec["answer"]
                    status = self._record(domain, spec["answer"])
                    reason, said = "Reconciled", "The AdGuard record is as HQ set it."
                else:
                    reason = "Removed" if self.live.pop(domain, None) is not None else "Absent"
                    status, said = {"domain": domain, "removed": True}, ""
                    self.removed.append(domain)
                self._forget_disturbed(domain)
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

        def _sweep(self, payload):
            # A read that lists a record HQ removed is AdGuard's word that it is back.
            listed = [record["domain"] for record in payload.get(KIND, {}).get("records", ())]
            self.removed = [domain for domain in self.removed if domain not in listed]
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

        def _disturb(self, domain):
            if domain not in self.disturbed:
                self.disturbed.append(domain)

        def _forget_disturbed(self, domain):
            self.disturbed = [other for other in self.disturbed if other != domain]

        def _forget_removed(self, domain):
            self.removed = [other for other in self.removed if other != domain]

        def _specs(self):
            return list(ManagedResource.objects.filter(kind=KIND).order_by("pk").values_list("spec", flat=True))

        def _declared(self, domain):
            return _identity(domain) in [record_identity(KIND, spec) for spec in self._specs()]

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
                and self.live.get(resource.spec["domain"]) == resource.spec["answer"]
                and resource.spec["domain"] not in self.disturbed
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

    def test_applying_one_record_while_its_kind_cannot_be_read_leaves_the_others_settled(self):
        """The shortest order the machine found: HQ's own apply moved no read."""

        machine = RecordLife()
        try:
            machine.changed_at_adguard("app.example.com", "192.0.2.10")
            machine.sweep()
            for _ in range(4):
                machine.sweep_failing_read()
            machine.apply(machine.create("tool.example.com", "192.0.2.20"))
            machine.look_at_findings()
        finally:
            machine.teardown()

    def test_keeping_a_change_made_at_adguard_settles_it_at_once(self):
        """The press copies what HQ read, so nothing waits for the next read."""

        machine = RecordLife()
        try:
            key = machine.create("app.example.com", "192.0.2.10")
            machine.apply(key)
            machine.changed_at_adguard("app.example.com", "192.0.2.20")
            machine.sweep()
            machine.keep_what_is_live(key)
            machine.look_at_findings()
        finally:
            machine.teardown()

    def test_a_record_switched_on_again_is_judged_by_the_last_read(self):
        """The order CI's run found: the sweeps while it was off never moved when it was seen."""

        for answer in ANSWERS:
            with self.subTest(live=answer):
                machine = RecordLife()
                try:
                    key = machine.create("app.example.com", "192.0.2.10")
                    machine.apply(key)
                    machine.switch_off(key)
                    machine.changed_at_adguard("app.example.com", answer)
                    for _ in range(4):
                        machine.sweep()
                    machine.switch_on(key)
                    machine.look_at_findings()
                finally:
                    machine.teardown()

    def test_a_read_its_removal_overtook_takes_nothing_back(self):
        """The order the machine found: the controller carries a read an act overtook."""

        machine = RecordLife()
        try:
            key = machine.create("app.example.com", "192.0.2.10")
            machine.apply(key)
            machine.sweep()
            machine.remove(key)
            self.assertFalse(machine.the_same_sweep_again().values)
            machine.promises_hold()
        finally:
            machine.teardown()

    def test_keeping_after_hqs_own_apply_waits_for_the_read_after_it(self):
        """The read before the apply lists what the apply replaced."""

        machine = RecordLife()
        try:
            key = machine.create("app.example.com", "192.0.2.10")
            machine.changed_at_adguard("app.example.com", "192.0.2.20")
            machine.sweep()
            machine.apply(key)
            machine.keep_what_is_live(key)
            self.assertEqual(ManagedResource.objects.get(key=key).spec["answer"], "192.0.2.10")
            machine.sweep()
            machine.keep_what_is_live(key)
            machine.look_at_findings()
        finally:
            machine.teardown()

    def test_a_kind_s_read_moment_is_only_ever_a_read_that_answered(self):
        """A failed first read is no read; one after an empty read keeps that read's moment."""

        machine = RecordLife()
        try:
            machine.sweep_failing_read()
            machine.look_at_findings()
            machine.sweep()
            machine.sweep_failing_read()
            machine.look_at_findings()
        finally:
            machine.teardown()
