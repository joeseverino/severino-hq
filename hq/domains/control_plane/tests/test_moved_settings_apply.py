"""A record whose settings moved is applied whoever moved them, with nobody queueing the apply.

The controller runs a pass only when HQ rings or its floor comes round, so
`cadence.pass_due` is what has to notice a moved generation; a writer that
forgot to queue its own reconcile would otherwise wait for the floor.
"""

import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.db import connection
from django.db.models import F
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from hq.platform.application import cadence, outbound_work
from hq.platform.application.capabilities import execute_capability
from hq.platform.application.certificates import UploadCertificateCommand, store_certificate
from hq.platform.application.controller import claim_next_operation, schedule_automatic_operations
from hq.platform.application.infrastructure import ManagedResourceCommand, save_managed_resource
from hq.platform.application.inventory_testing import whole_sweep
from hq.platform.application.report_testing import bridged, report_connections
from hq.platform.application.resource_operations import REPLACES
from hq.platform.application.security import cli_principal
from hq.platform.application.sweep_verdict import SweepStep, begin
from hq.platform.application.tests.consent import consented
from hq.platform.application.tests.test_certificates import SEAL_PUBLIC_KEY, a_certificate
from hq.platform.application.work_runs import CONTROLLER_DUE, controllers_waiting, standing_of
from hq.platform.core.models import AgentAccess
from hq.platform.core.testing import declare, managing_everything

from ..models import ManagedResource, OperationRequest, ProviderConnection, ReadRequest
from ..observations import OBSERVATIONS
from ..providers import PROVIDERS, STORED_KINDS, enabled_controller_actions
from .certificate_cases import certificate_spec, declare_targets

PROXY = {
    "domain_names": ["app.example.com"],
    "forward_scheme": "http",
    "forward_host": "192.0.2.10",
    "forward_port": 8000,
}
RESOLVED = {"server": {}, "records": []}
RECONCILE = OperationRequest.Action.RECONCILE
CONTROLLER = "example-controller"


class _Estate(TestCase):
    def setUp(self):
        directory = Path(tempfile.mkdtemp())
        self.doorbell = directory / "doorbell"
        self.enterContext(
            override_settings(
                SEVERINO_CONTROLLER_DOORBELL=str(self.doorbell),
                SEVERINO_SEAL_PUBLIC_KEY=SEAL_PUBLIC_KEY,
            )
        )
        managing_everything()
        # Read a moment ago, so no sweep is due and only the record can make a pass due.
        whole_sweep()

    @staticmethod
    def settle():
        """Every record applied as it stands, and nothing waiting."""

        ManagedResource.objects.update(observed_generation=F("generation"))
        OperationRequest.objects.all().delete()

    @staticmethod
    def unqueue():
        """Drop whatever the writer queued itself: the pass must not depend on it."""

        OperationRequest.objects.all().delete()

    def assert_applied(self, key):
        self.assertTrue(cadence.pass_due())
        schedule_automatic_operations("example-controller")
        resource = ManagedResource.objects.get(key=key)
        operation = OperationRequest.objects.get(resource=resource, action=RECONCILE)
        self.assertEqual(operation.state, OperationRequest.State.QUEUED)
        self.assertEqual(operation.input["generation"], resource.generation)

    def proxy(self, key="example-proxy", **spec):
        return save_managed_resource(
            ManagedResourceCommand(key=key, kind="npm.proxy_host", spec={**PROXY, **spec}),
            consented=consented(cli_principal()),
        )


class EveryWriterIsAppliedTests(_Estate):
    """Each way a generation moves reaches the controller through `pass_due` alone."""

    def test_an_update(self):
        self.proxy()
        self.settle()

        result = execute_capability(
            "infrastructure.resource.update",
            {"key": "example-proxy", "kind": "npm.proxy_host", "spec": {**PROXY, "forward_port": 8080}},
            principal=cli_principal(),
            target="example-proxy",
        )
        self.assertTrue(result["ok"], result)
        self.unqueue()

        self.assert_applied("example-proxy")

    def test_a_create(self):
        result = execute_capability(
            "infrastructure.resource.create",
            {"key": "example-proxy", "kind": "npm.proxy_host", "spec": dict(PROXY)},
            principal=cli_principal(),
        )
        self.assertTrue(result["ok"], result)
        self.unqueue()

        self.assert_applied("example-proxy")

    def test_a_certificate_upload(self):
        declare(
            "example-uploaded",
            "tls.uploaded_certificate",
            {"certificate_name": "example-uploaded", "install_on": ["example-npm"]},
        )
        self.settle()
        fullchain, private_key = a_certificate("app.example.com")

        store_certificate(
            UploadCertificateCommand(fullchain=fullchain, private_key=private_key),
            principal=cli_principal(),
            current_key="example-uploaded",
        )
        self.unqueue()

        self.assert_applied("example-uploaded")

    def test_a_target_edit_that_moves_the_certificates_installed_there(self):
        declare_targets()
        save_managed_resource(
            ManagedResourceCommand(key="example-wildcard", kind="tls.certificate", spec=certificate_spec()),
            consented=consented(cli_principal()),
        )
        self.settle()
        target = ManagedResource.objects.get(key="edge-certificate-target")
        before = ManagedResource.objects.get(key="example-wildcard").generation

        save_managed_resource(
            ManagedResourceCommand(
                key=target.key, kind=target.kind, spec={**target.spec, "certificate_directory": "/srv/certs"}
            ),
            consented=consented(cli_principal()),
            current_key=target.key,
        )
        self.unqueue()

        self.assertGreater(ManagedResource.objects.get(key="example-wildcard").generation, before)
        self.assert_applied("example-wildcard")


class OnlyWhatNeedsApplyingIsDueTests(_Estate):
    def test_a_renewal_queued_for_the_generation_is_not_asked_for_again_once_it_failed(self):
        """A certificate in its renewal window is renewed rather than reconciled,
        and the renewal applies its settings as a reconcile would."""

        declare_targets()
        save_managed_resource(
            ManagedResourceCommand(key="example-wildcard", kind="tls.certificate", spec=certificate_spec()),
            consented=consented(cli_principal()),
        )
        self.settle()
        certificate = ManagedResource.objects.get(key="example-wildcard")
        certificate.status = {"not_after": (timezone.now() + timedelta(days=10)).isoformat()}
        certificate.generation += 1
        certificate.save(update_fields=("status", "generation"))

        schedule_automatic_operations("example-controller")
        renewal = OperationRequest.objects.get(resource=certificate)
        self.assertEqual(renewal.action, OperationRequest.Action.RENEW)
        renewal.state = OperationRequest.State.FAILED
        renewal.completed_at = timezone.now()
        renewal.save(update_fields=("state", "completed_at"))

        self.assertEqual(cadence.pass_due(), "")

    def test_asking_does_not_grow_with_the_estate(self):
        """Asked after every write it reads, so its cost may not follow the record count."""

        def asked():
            with CaptureQueriesContext(connection) as queries:
                cadence.pass_due()
            return len(queries)

        for index in range(3):
            self.proxy(f"example-proxy-{index}", forward_port=8000 + index)
        self.unqueue()
        few = asked()
        for index in range(3, 30):
            self.proxy(f"example-proxy-{index}", forward_port=8000 + index)
        self.unqueue()

        self.assertEqual(asked(), few)


class APressAppliesTheRecordAsItStandsTests(_Estate):
    def test_over_an_agent_s_apply_held_while_the_record_moved_on(self):
        """Work waiting at an older generation would apply what the record no
        longer says, so it answers no ask for the record as it stands."""

        AgentAccess.objects.update_or_create(pk=1, defaults={"paused": True})
        self.proxy()
        self.settle()
        resource = ManagedResource.objects.get(key="example-proxy")
        held = OperationRequest.objects.create(
            resource=resource,
            action=RECONCILE,
            requested_actor="example-agent",
            requested_interface="mcp",
            input={"generation": resource.generation},
        )
        ManagedResource.objects.filter(pk=resource.pk).update(generation=F("generation") + 1)

        result = execute_capability(
            "infrastructure.resource.reconcile",
            {"idempotency_key": "example-press", "reason": "Stated reason for the change."},
            principal=cli_principal(),
            target="example-proxy",
        )

        self.assertTrue(result["ok"], result)
        waiting = OperationRequest.objects.get(resource=resource, action=RECONCILE, state__in=("queued", "claimed"))
        self.assertNotEqual(waiting.pk, held.pk)
        self.assertEqual(waiting.input["generation"], resource.generation + 1)
        self.assertEqual(waiting.requested_actor, cli_principal().actor)


class AWriteStartsAPassAtOnceTests(_Estate):
    """A write through a capability rings as it commits, rather than at the next minute's ask."""

    def test_a_call_rings_exactly_when_it_leaves_something_to_apply(self):
        self.proxy()
        keeps = {"key": "example-proxy", "kind": "npm.proxy_host", "spec": dict(PROXY)}
        update = "infrastructure.resource.update"

        # Each row: what is asked, whether a pass is already due when it is, and whether it rings. The row
        # that moves a certificate target comes last, since a certificate is due on its own schedule.
        for name, capability, payload, on, due, rings in (
            ("leaves nothing to apply", update, keeps, "example-proxy", False, False),
            ("a read, with a pass due", "lookup.name.read", {"name": "example.test"}, None, True, False),
            ("moves another record's generation", update, None, "edge-certificate-target", False, True),
        ):
            with self.subTest(name), mock.patch("hq.platform.application.lookup.resolve", return_value=RESOLVED):
                if payload is None:
                    declare_targets()
                    save_managed_resource(
                        ManagedResourceCommand(key="example-wildcard", kind="tls.certificate", spec=certificate_spec()),
                        consented=consented(cli_principal()),
                    )
                    self.settle()
                    target = ManagedResource.objects.get(key=on)
                    spec = {**target.spec, "certificate_directory": "/srv/c"}
                    payload = {"key": on, "kind": target.kind, "spec": spec}
                self.settle()
                if due:
                    self.proxy("example-late")
                    self.unqueue()
                    self.assertTrue(cadence.pass_due())
                self.doorbell.unlink(missing_ok=True)

                with self.captureOnCommitCallbacks(execute=True):
                    result = execute_capability(capability, payload, principal=cli_principal(), target=on)

                self.assertTrue(result["ok"], result)
                self.assertEqual(self.doorbell.exists(), rings)


class APassThatFindsNothingLeavesNothingDueTests(_Estate):
    """A pass leaves nothing behind that `pass_due` rings for again, so a ring
    with nothing to do cannot loop."""

    def test_every_kind_and_action(self):
        # A kind that rechecks itself is due on its own schedule, applied or not.
        rechecked = {kind for kind, provider in PROVIDERS.items() if provider.rechecked_every}
        asked_only = set(PROVIDERS) - {kind for kind, _ in enabled_controller_actions(automatic_only=True)}
        performed = enabled_controller_actions()
        for kind in PROVIDERS:
            # A record no pass has work for, and what it leaves due before any pass.
            for state, fields, due in (
                ("applied", {"observed_generation": 2}, None if kind in rechecked else False),
                ("switched off", {"enabled": False}, False),
                ("applied only when asked", {}, False if kind in asked_only else None),
            ):
                with self.subTest(kind=kind, state=state):
                    self.record(kind, **fields)

                    if due is not None:
                        self.assertEqual(bool(cadence.pass_due()), due)
            # A claim tells work apart only by whether a controller performs it
            # (``controller._performs``): each the kind performs, and one it does not.
            actions = [action for action in OperationRequest.Action.values if (kind, action) in performed]
            actions += [next(action for action in OperationRequest.Action.values if action not in actions)]
            for action in actions:
                with self.subTest(kind=kind, action=action):
                    self.waiting(kind, action)

                    self.assert_settles()

    def test_a_reconcile_that_waits_on_a_read_of_its_record(self):
        """An apply held to the live record as it was read waits for a read,
        which no pass is due for until it was asked."""

        for kind in self.one_of_each(PROVIDERS, self.applies):
            with self.subTest(kind=kind):
                resource = self.waiting(kind, RECONCILE, replaces=True)

                self.assert_settles()
                self.assertEqual(resource.operations.get().state, OperationRequest.State.QUEUED)

    def test_an_ask_for_a_read_is_answered_by_the_next_pass_whatever_it_finds(self):
        """A subject gone, a connection no longer reported, or a kind no pass
        reads: none of them is a read the pass can miss, so none rings again."""

        def read_as(kind):
            # What an ask's answer turns on: whether the sweep reads the kind,
            # HQ reads it itself, or it is read on a clock of its own.
            return cadence.swept(kind), bool(outbound_work.reader_of(kind)), cadence.own_clock(kind) is not None

        kinds = self.one_of_each({*PROVIDERS, *OBSERVATIONS}, read_as)
        asks = [{"reads": (kind,), "subject": "example-gone"} for kind in kinds]
        for asked in (*asks, {"connection": "example-gone"}, {"every": True}):
            with self.subTest(**asked):
                ReadRequest.objects.all().delete()
                cadence.ask(**asked)

                self.assert_settles()

    def test_an_agent_s_apply_held_by_the_pause_while_its_record_moved_on(self):
        """Held at the generation the agent asked for, and the record changed
        since: the schedule's apply of the record as it stands takes its place."""

        AgentAccess.objects.update_or_create(pk=1, defaults={"paused": True})
        for kind in self.one_of_each(PROVIDERS, self.applies):
            with self.subTest(kind=kind):
                self.waiting(kind, RECONCILE, generation=1, requested_interface="mcp")

                self.assert_settles()

    @staticmethod
    def one_of_each(kinds, told_by):
        """One of ``kinds`` for each answer ``told_by`` gives: the code under
        test tells kinds apart by that answer alone."""

        return list({told_by(kind): kind for kind in sorted(kinds, reverse=True)}.values())

    @staticmethod
    def applies(kind):
        """Whether a controller reconciles ``kind``, and of its own accord."""

        return tuple((kind, RECONCILE) in enabled_controller_actions(automatic_only=only) for only in (False, True))

    @staticmethod
    def record(kind, **fields):
        """A record whose settings moved (generation 2, read at 1) unless ``fields`` say otherwise."""

        OperationRequest.objects.all().delete()
        ManagedResource.objects.all().delete()
        return declare("example-record", kind, **{"generation": 2, "observed_generation": 1, **fields})

    def waiting(self, kind, action, *, replaces=False, generation=2, **asked):
        """A moved record, and work of ``action`` on it asked at ``generation``."""

        resource = self.record(kind)
        OperationRequest.objects.create(
            resource=resource,
            action=action,
            requested_actor="example",
            input={"generation": generation, **({REPLACES: dict(resource.spec)} if replaces else {})},
            **{"requested_interface": "cli", **asked},
        )
        return resource

    def assert_settles(self):
        for _ in range(5):
            if not self.controller_pass():
                break
        else:
            self.fail("Every pass found work.")
        self.assertEqual(cadence.pass_due(), "")
        # What the controller page lists as waiting on it, it would take.
        for row in controllers_waiting():
            self.assertNotEqual(standing_of(row).note, CONTROLLER_DUE, row.title)

    def controller_pass(self):
        """A pass as the controller asks HQ for it (``runtime.Worker.Run``):
        take queued work, read what the verdict names, schedule, and take
        again. It reads each kind the sweep reads (``cadence.swept``) and finds
        nothing, reaches every connection HQ holds, and fails what it takes.
        Whether it took any."""

        taken = self.drain()
        verdict = begin(CONTROLLER)
        if verdict["due"]:
            if SweepStep.CONNECTIONS in verdict["steps"]:
                held = ProviderConnection.objects.values("connection_ref", "provider", "manages")
                report_connections(list(held), controller_id=CONTROLLER)
            told = verdict["read"]
            read = [kind for kind in sorted(STORED_KINDS) if told["every_kind"] or kind in told["kinds"]]
            nothing = {"ok": True, "records": []}
            carried = {**nothing, "carried": True}
            report = {kind: carried if kind in told["carry_kinds"] else nothing for kind in read if cadence.swept(kind)}
            bridged("inventory", report, controller_id=CONTROLLER)
        schedule_automatic_operations(CONTROLLER)
        return self.drain() or taken

    @staticmethod
    def drain():
        """Take and fail queued work until a claim finds none; whether it took any."""

        taken = False
        while operation := claim_next_operation(CONTROLLER, capabilities=enabled_controller_actions())["operation"]:
            OperationRequest.objects.filter(pk=operation["id"]).update(
                state=OperationRequest.State.FAILED, completed_at=timezone.now()
            )
            taken = True
        return taken
