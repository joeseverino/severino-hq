"""Which operations are queued, by whom and for what, and the order the controller claims them in."""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from hq.platform.application.capabilities import execute_capability
from hq.platform.application.claims import TRIES
from hq.platform.application.controller import claim_next_operation, schedule_automatic_operations
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.infrastructure import ManagedResourceCommand, managed, save_managed_resource
from hq.platform.application.inventory_testing import nothing_asked, store
from hq.platform.application.report_testing import certificate_until
from hq.platform.application.resource_operations import OperationCommand, end, request_lifecycle
from hq.platform.application.security import cli_principal
from hq.platform.application.tests.consent import consented
from hq.platform.core.testing import connection, declare, managing_everything

from ..models import ManagedResource, OperationHost, OperationRequest
from ..provider_inventory import ProviderInventory
from . import bridge_client
from .certificate_cases import certificate_spec, declare_targets

REWRITE = {"domain": "app.example.com", "answer": "192.0.2.10"}


class QueueTests(TestCase):
    def setUp(self):
        managing_everything()
        declare_targets()
        self.resource = declare("example-wildcard", "tls.certificate", certificate_spec())

    def served(self, *, days: int, behind: int = 0, read_at=None, **said) -> None:
        """The certificate as it stands: ``days`` from its expiry, ``behind`` its settings, last read ``read_at``, with ``said`` over what HQ keeps of it."""

        now = timezone.now()
        self.resource.conditions = [{"type": "Ready", "status": True, "reason": "Verified"}]
        for column, held in {**certificate_until(now + timedelta(days=days)), **said}.items():
            setattr(self.resource, column, held)
        self.resource.observed_generation = self.resource.generation - behind
        self.resource.last_observed_at = read_at or now
        self.resource.save()
        nothing_asked()

    def test_the_controller_queues_what_is_due_as_itself(self):
        due = timezone.now() - timedelta(hours=13)
        for standing, queued in (
            ({"days": 29}, "renew"),
            # The controller has yet to decide when it is due, so it is asked, and nothing is issued.
            ({"days": 53, "renewal": None}, "reconcile"),
            ({"days": 89, "behind": 1}, "reconcile"),
            ({"days": 89, "read_at": due}, "reconcile"),
            ({"days": 89}, ""),
        ):
            with self.subTest(**standing):
                OperationRequest.objects.all().delete()
                self.served(**standing)
                result = schedule_automatic_operations("example-controller")
                operations = OperationRequest.objects.filter(action=queued, requested_interface="controller")
                self.assertEqual(result["scheduled"], [str(operations.get().id)] if queued else [])

    def test_a_failed_automatic_renewal_is_tried_again_only_the_next_day(self):
        self.served(days=29)
        # An hour on is another day in UTC, and the same day by HQ's own clock.
        now = timezone.now().replace(hour=23, minute=30)
        for later, queued in ((timedelta(), 1), (timedelta(hours=1), 1), (timedelta(days=1), 2)):
            with self.subTest(later=later), frozen(now + later):
                schedule_automatic_operations("example-controller")
                self.assertEqual(OperationRequest.objects.count(), queued)
            OperationRequest.objects.update(state=OperationRequest.State.FAILED, completed_at=now)

    def test_a_certificate_missing_somewhere_is_offered_again_each_time_its_check_falls_due(self):
        """The reason said is the same each time, and the server may answer by then."""

        start = timezone.localtime().replace(hour=1)
        self.served(days=89, read_at=start)
        lacking = {"type": "Degraded", "status": True, "reason": "NotEverywhere", "message": "edge: timed out"}
        ManagedResource.objects.filter(pk=self.resource.pk).update(conditions=[lacking])
        for later, queued in ((timedelta(), 1), (timedelta(hours=6), 1), (timedelta(hours=13), 2)):
            with self.subTest(later=later), frozen(start + later):
                schedule_automatic_operations("example-controller")
                self.assertEqual(OperationRequest.objects.count(), queued)
            OperationRequest.objects.update(state=OperationRequest.State.SUCCEEDED, completed_at=start + later)

    def test_a_certificate_is_placed_again_once_a_run_changed_a_server_it_is_on(self):
        self.served(days=89)
        declare("example-host", "machine", {"name": "host.example.com"})
        connection("ssh", "edge", endpoint="host.example.com", manages=True)
        schedule_automatic_operations("example-controller")
        for effect, queued in (("read", 0), ("infrastructure_change", 1)):
            with self.subTest(effect=effect):
                run = OperationRequest.objects.create(
                    resource=declare(f"example-{effect}", "automation.operation", {"effect": effect}),
                    action=OperationRequest.Action.RUN,
                    idempotency_key=f"example-{effect}",
                    attempt_count=1,
                )
                OperationHost.objects.create(operation=run, host="example-host")
                end(run, OperationRequest.State.SUCCEEDED, {})
                schedule_automatic_operations("example-controller")
                self.assertEqual(OperationRequest.objects.filter(resource=self.resource).count(), queued)

    def test_an_automatic_reconcile_refused_for_a_limit_is_tried_again_the_next_round(self):
        """A refusal only for an allowance spent ends nothing: the work waits
        for the next round of reads and is claimed again then, under the key
        it was queued once for. However many rounds refuse it, one lapse
        after them puts it back too."""

        now = timezone.now()
        self.served(days=89, behind=1)
        claim = {"controller_id": "example-controller", "capability": ["tls.certificate:reconcile"]}
        limited = {
            "success": False,
            "observed_generation": self.resource.generation,
            "message": "Rate limited until the next round, the last reading is kept.",
            "limited": True,
        }
        with frozen(now) as clock:
            schedule_automatic_operations("example-controller")
            queued = str(OperationRequest.objects.get().id)
            for _round in range(TRIES):
                self.assertEqual(bridge_client.call("claim", **claim)["operation"]["id"], queued)
                bridge_client.call("report", limited, controller_id="example-controller", operation=queued)
                schedule_automatic_operations("example-controller")
                self.assertIsNone(bridge_client.call("claim", **claim)["operation"])
                clock.shift(timedelta(minutes=5))
                ProviderInventory.objects.update_or_create(kind="adguard.rewrite", defaults={"read_at": clock.at})
                clock.shift(timedelta(minutes=1))
            self.assertEqual(bridge_client.call("claim", **claim)["operation"]["id"], queued)
            clock.shift(timedelta(hours=1))
            bridge_client.call("claim", **claim)
        self.assertEqual(OperationRequest.objects.get().state, OperationRequest.State.QUEUED)

    def test_when_a_certificate_is_due_is_kept_and_handed_back_whether_or_not_its_work_succeeded(self):
        now = timezone.now()
        self.served(days=89, behind=1)
        worker = {"controller_id": "example-controller"}
        claim = {**worker, "capability": ["tls.certificate:reconcile", "tls.certificate:renew"]}
        due = {"fingerprint_sha256": "", "due": now.isoformat(), "ask_again": now.isoformat()}
        schedule_automatic_operations("example-controller")
        failed = {"success": False, "observed_generation": 1, "renewal": due}
        bridge_client.call(
            "report", failed, **worker, operation=bridge_client.call("claim", **claim)["operation"]["id"]
        )
        schedule_automatic_operations("example-controller")
        claimed = bridge_client.call("claim", **claim)
        self.assertEqual((claimed["operation"]["action"], claimed["renewal"]), ("renew", due))

    def test_a_renewal_asked_twice_is_queued_once(self):
        asked = [
            request_lifecycle(
                OperationCommand(),
                consented=consented(cli_principal()),
                current=self.resource,
                action=OperationRequest.Action.RENEW,
            )
            for _ in range(2)
        ]
        self.assertEqual([answer["queued"] for answer in asked], [True, False])
        self.assertEqual(OperationRequest.objects.count(), 1)

    def test_work_hq_cannot_describe_fails_saying_why_and_lets_the_rest_through(self):
        """The queue is ordered by age and a claim is atomic, so one that
        cannot be built would stay at the head and stop every other."""

        behind = declare("example-dns", "adguard.rewrite", {"domain": "app.example.com", "answer": "192.0.2.10"})
        for resource in (self.resource, behind):
            request_lifecycle(
                OperationCommand(),
                consented=consented(cli_principal()),
                current=resource,
                action=OperationRequest.Action.RECONCILE,
            )
        ManagedResource.objects.filter(kind="tls.delivery_target").delete()

        kinds = ("adguard.rewrite", "tls.certificate")
        claimed = claim_next_operation("a-controller", capabilities=tuple((kind, "reconcile") for kind in kinds))

        self.assertEqual(claimed["operation"]["id"], str(OperationRequest.objects.get(resource=behind).id))
        broken = OperationRequest.objects.get(resource=self.resource)
        self.assertEqual(broken.state, OperationRequest.State.FAILED)
        self.assertIn("is not a certificate target", broken.result["message"])


class SaveAppliesTests(TestCase):
    """``infrastructure.resource.update`` says HQ then applies the change, so the write queues the apply."""

    def setUp(self):
        managing_everything()
        declare("example-rewrite", "adguard.rewrite", dict(REWRITE))

    def run_on_rewrite(self, capability: str, payload: dict) -> dict:
        with (
            patch("hq.platform.application.cadence._ring") as self.doorbell,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = execute_capability(capability, payload, principal=cli_principal(), target="example-rewrite")
        self.assertTrue(result["ok"], result)
        return result

    def test_an_update_queues_the_reconcile_of_its_new_generation(self):
        update = {"key": "example-rewrite", "kind": "adguard.rewrite", "spec": {**REWRITE, "answer": "192.0.2.11"}}
        result = self.run_on_rewrite("infrastructure.resource.update", update)

        resource = managed().record("example-rewrite")
        operation = OperationRequest.objects.get()
        self.assertEqual((operation.resource, operation.action), (resource, OperationRequest.Action.RECONCILE))
        self.assertEqual(operation.input["generation"], resource.generation)
        self.assertEqual(result["applying"]["id"], str(operation.id))
        self.doorbell.assert_called_once_with("controller")

    def test_a_write_that_leaves_nothing_to_apply_queues_nothing(self):
        store("adguard.rewrite", {**REWRITE, "answer": "192.0.2.11"})
        self.run_on_rewrite("infrastructure.resource.accept_observed", {"reason": "Kept the live answer."})
        self.assertEqual(managed().record("example-rewrite").spec["answer"], "192.0.2.11")

        off = ManagedResourceCommand(key="example-rewrite", kind="adguard.rewrite", spec=dict(REWRITE), enabled=False)
        save_managed_resource(off, consented=consented(cli_principal()), current=managed().record("example-rewrite"))
        # A kind applied only when someone asks.
        zone = ManagedResourceCommand(key="a-domain", kind="cloudflare.zone", spec={"zone": "example.com"})
        save_managed_resource(zone, consented=consented(cli_principal()))

        self.assertFalse(OperationRequest.objects.exists())
