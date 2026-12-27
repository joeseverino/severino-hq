"""When the controller sweeps, and how it hears that there is work.

Two properties. Applying queued work must not wait for a polling interval, and
sweeping must not cost a provider call a minute for records that change monthly.
"""

import tempfile
from datetime import timedelta
from pathlib import Path
from typing import get_args
from unittest import mock

from django.conf import settings
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings, tag
from django.utils import timezone

from hq.domains.control_plane.models import OperationRequest, ProviderConnection
from hq.domains.control_plane.observations.github import DEPENDENCY_RUN_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.tests.consent import consented
from hq.platform.core.testing import claimed, connection, declare

from .. import asks, cadence, read_requests, reading_due, readings
from ..cadence import (
    RECORD_CONTRACTS,
    ControllerSweepCommand,
    note_activity,
    recently_used,
    request_boot_reads,
    request_controller_sweep,
)
from ..connections.lifecycle import last_seen
from ..derivation_testing import frozen
from ..infrastructure import managed
from ..inventory_testing import nothing_asked, whole_sweep
from ..resource_operations import OperationCommand, request_lifecycle
from ..security import cli_principal


def markers():
    directory = Path(tempfile.mkdtemp())
    return override_settings(SEVERINO_CONTROLLER_DOORBELL=str(directory / "doorbell")), directory


class DoorbellTests(TestCase):
    def setUp(self):
        from hq.platform.core.testing import managing_everything

        managing_everything()
        self.settings_override, self.directory = markers()
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.resource = declare("a-rewrite", "adguard.rewrite", {"domain": "app.example.com", "answer": "10.0.0.1"})

    def test_queueing_work_or_asking_for_a_sweep_rings_it(self):
        for ask in (
            lambda: request_lifecycle(
                OperationCommand(reason=""),
                consented=consented(cli_principal()),
                current=managed().record("a-rewrite"),
                action=OperationRequest.Action.RECONCILE,
            ),
            lambda: request_controller_sweep(ControllerSweepCommand()),
        ):
            # Rung on commit, so the host is never told about an operation a
            # rollback then took away.
            with self.captureOnCommitCallbacks(execute=True):
                ask()
                self.assertFalse((self.directory / "doorbell").exists())

            # It carries no authority and no data: forged, it starts a run that finds nothing.
            self.assertEqual((self.directory / "doorbell").read_bytes(), b"")
            (self.directory / "doorbell").unlink()

    def test_a_reading_hq_takes_itself_starts_its_host_job_and_wakes_no_controller(self):
        with (
            mock.patch("hq.platform.application.outbound_work.start_for_host") as start,
            self.captureOnCommitCallbacks(execute=True),
        ):
            cadence.ask(reads=("registry.image",))

        start.assert_called_once_with("registry.refresh")
        self.assertEqual(read_requests.asked_reads(), ())
        self.assertFalse((self.directory / "doorbell").exists())

    @override_settings(SEVERINO_CONTROLLER_DOORBELL="/proc/nonexistent/doorbell")
    def test_a_doorbell_it_cannot_write_does_not_fail_the_write(self):
        """Queueing must not depend on the host filesystem.

        A doorbell able to fail the operation it announces would be worse than
        no doorbell: the wait it removes is an inconvenience, and refusing the
        change is the thing the operator actually asked for.
        """

        with self.captureOnCommitCallbacks(execute=True):
            result = request_lifecycle(
                OperationCommand(reason=""),
                consented=consented(cli_principal()),
                current=managed().record("a-rewrite"),
                action=OperationRequest.Action.RECONCILE,
            )

        self.assertTrue(result["queued"])
        self.assertEqual(OperationRequest.objects.count(), 1)


class ProbesAreNotPresenceTests(TestCase):
    """A health probe must not count as somebody using HQ.

    The container polls readiness every thirty seconds. If that refreshes the
    activity the short interval never lapses, so the long one is unreachable
    and the controller sweeps continuously for as long as the container is
    healthy.
    """

    def _get(self, path):
        from hq.platform.core.middleware import RequestContextMiddleware

        request = RequestFactory().get(path)
        RequestContextMiddleware(lambda _r: HttpResponse("ok"))(request)

    def test_a_health_probe_does_not_mark_hq_as_used(self):
        self._get("/health/ready/")
        self.assertFalse(recently_used())
        self._get("/")
        self.assertTrue(recently_used())


class CarriedConnectionRecordTests(TestCase):
    """A carried report keeps the last real answer, and a new one cannot be faked."""

    def test_a_carried_connection_keeps_its_last_answer_and_its_time(self):

        from ..report_testing import report_connections

        taken = timezone.now() - timedelta(minutes=20)
        held = {"detail": "user@host:22", "observed_at": taken, "reported_at": taken}
        connection("ssh", "shared-hosting", controller_id="here", **held)
        carried = {
            "provider": "ssh",
            "endpoint": "192.0.2.30:22",
            "carried": True,
            "probed": False,
            "detail": "Not asked again this sweep.",
        }

        report_connections(
            [{"connection_ref": ref, **carried} for ref in ("shared-hosting", "new-host")], controller_id="here"
        )

        row = ProviderConnection.objects.get(connection_ref="shared-hosting")
        self.assertTrue(row.probed)
        self.assertEqual(row.detail, "user@host:22")
        self.assertEqual(row.observed_at, taken)
        # It is still reported each pass.
        self.assertGreater(row.reported_at, taken)
        self.assertEqual(last_seen(row), row.reported_at)
        self.assertEqual(row.endpoint, "192.0.2.30:22")
        # One HQ never saw has no answer to keep.
        self.assertFalse(ProviderConnection.objects.get(connection_ref="new-host").probed)


class BootTests(TestCase):
    """A new image asks for delivery, for the repositories whose deployments
    it moved, and for each kind whose stored records were let through under
    another contract; nothing polls for any of them."""

    def setUp(self):
        self.settings_override, self.directory = markers()
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)

    def hold(self, *kinds):
        for kind in kinds:
            ProviderInventory.objects.create(kind=kind, records=[], reachable=True, observed_at=timezone.now())

    def booted(self, *, moved=()):
        """A boot after one that stored every current fingerprint but those of ``moved``."""

        request_boot_reads()
        contracts = readings.stored(RECORD_CONTRACTS)
        assert contracts is not None
        readings.record(RECORD_CONTRACTS, {**contracts.value, **dict.fromkeys(moved, "an older contract")})
        nothing_asked()
        (self.directory / "doorbell").unlink(missing_ok=True)

    def test_a_boot_asks_for_what_the_image_moved_and_rings_only_then(self):
        for name, held, moved, asked in (
            ("delivery", "github.delivery", (), True),
            ("the repositories, whose deployments it moved", "github.repository", (), True),
            ("a kind whose contract moved", "host.unit", ("host.unit",), True),
            ("a kind whose contract stands", "host.unit", (), False),
            # HQ reads it itself: a request of the controller would go unanswered.
            ("a kind no sweep reads", "registry.domain", ("registry.domain",), False),
        ):
            with self.subTest(name):
                ProviderInventory.objects.all().delete()
                self.hold(held, "host.firewall")
                self.booted(moved=moved)

                with self.captureOnCommitCallbacks(execute=True):
                    self.assertEqual(request_boot_reads(), (held,) if asked else ())
                self.assertEqual(
                    [(each.connection_ref, each.kind) for each in read_requests.asked_reads()],
                    [("", held)] if asked else [],
                )
                self.assertIs((self.directory / "doorbell").exists(), asked)
                # A boot is not a person using HQ: the idle cadence stands.
                self.assertFalse(recently_used())

    def test_a_first_boot_reads_every_kind_it_holds_once(self):
        # Nothing says what the records it holds were let through as.
        self.hold("host.unit", "host.firewall")

        self.assertEqual(set(request_boot_reads()), {"host.unit", "host.firewall"})
        self.assertEqual(request_boot_reads(), ())


class WorkerStandingTests(TestCase):
    """Whether the controller is still arriving, which no record of a sweep can say."""

    def test_an_installation_the_controller_never_reached_is_unknown_not_silent(self):
        standing = cadence.controller_standing()

        self.assertFalse(standing.known)
        self.assertFalse(standing.silent)
        self.assertEqual(standing.state, cadence.WorkerState.NOT_CONFIGURED)

    def test_one_unseen_for_half_an_hour_is_silent(self):
        cadence.note_controller()
        standing = cadence.controller_standing()

        self.assertEqual((standing.known, standing.state), (True, cadence.WorkerState.ONLINE))
        for unseen, silent in ((timedelta(minutes=29, seconds=59), False), (timedelta(minutes=30), True)):
            with frozen(standing.seen_at + unseen):
                self.assertIs(cadence.controller_standing().silent, silent)

    def test_the_arrival_is_noted_on_the_claim_every_applying_run_makes(self):
        """An idle pass claims too, so a healthy controller with nothing to do
        arrives. A glance pass runs when someone asks for one, and counted, it
        would hide a controller that had stopped."""

        from hq.domains.control_plane.tests import bridge_client

        bridge_client.call("glance-plan", controller_id="test")
        self.assertFalse(cadence.controller_standing().known)

        self.assertIsNone(bridge_client.call("claim", controller_id="test")["operation"])
        self.assertTrue(cadence.controller_standing().known)


class PassDueTests(TestCase):
    """HQ rings for a pass when one has something to do, and only then."""

    def setUp(self):
        self.settings_override, self.directory = markers()
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        # Read a minute ago and idle: no sweep is due.
        whole_sweep(age=timedelta(minutes=1))
        self.resource = declare("a-rewrite", "adguard.rewrite", {"domain": "app.example.com", "answer": "192.0.2.1"})

    def operation(self, **fields):
        return OperationRequest.objects.create(
            resource=self.resource,
            action=OperationRequest.Action.RECONCILE,
            idempotency_key=f"test-{OperationRequest.objects.count()}",
            **fields,
        )

    def test_nothing_due_is_no_pass_and_no_ring(self):
        self.assertEqual(cadence.pass_due(), "")
        cadence.ring_when_due()
        self.assertFalse((self.directory / "doorbell").exists())

    def test_queued_work_is_a_pass_and_a_lease_or_the_sweep_makes_one_at_the_moment_named_for_it(self):
        self.operation()
        self.assertEqual(cadence.pass_due(), "Work is queued.")

        OperationRequest.objects.all().delete()
        lease = timezone.now() + timedelta(minutes=5)
        self.operation(**claimed(until=lease))
        self.assertEqual(cadence.pass_due(), "")
        self.assertEqual(cadence.next_due(), lease)
        with frozen(lease):
            self.assertEqual(cadence.pass_due(), "Work a controller took did not finish in time.")

        OperationRequest.objects.all().delete()
        sweep = cadence.next_due()
        for moment, due in ((sweep - timedelta(seconds=1), False), (sweep, True)):
            with self.subTest(due=due), frozen(moment):
                self.assertIs(bool(cadence.pass_due()), due)

    def test_a_dashboard_reading_asked_for_belongs_to_the_glance_pass_alone(self):
        # A controller pass reading it too would read every refresh twice.
        reading_due.ask_once("nws.forecast", "39.0,-77.0", timezone.now())
        self.assertEqual(cadence.pass_due(), "")


@tag("source")
class ControllerTimerTests(SimpleTestCase):
    def test_each_doorbell_is_the_one_its_path_unit_waits_on(self):
        """HQ is told only where the controller's doorbell is, and rings the
        others beside it: each must be the file its instance of the ring path
        waits to exist, an instance paths.target wants, and the service that
        instance starts removes it before it works, so a ring while it runs
        starts it again when it ends."""

        units = Path(settings.BASE_DIR) / "deploy/systemd"

        def setting(unit: str, key: str, instance: str = "") -> str | None:
            values = [
                line.removeprefix(f"{key}=").replace("%i", instance)
                for line in (units / unit).read_text().splitlines()
                if line.startswith(f"{key}=")
            ]
            self.assertLessEqual(len(values), 1, (unit, key))
            return values[0] if values else None

        wanted = (setting("paths.target.d/severino-hq-ring.conf", "Wants") or "").split()
        rings = get_args(cadence.Doorbell.__value__)
        self.assertEqual(sorted(wanted), sorted(f"severino-hq-ring@{ring}.path" for ring in rings))
        for ring in rings:
            with self.subTest(ring=ring), tempfile.TemporaryDirectory() as directory:
                doorbell = Path(directory) / "controller-doorbell"
                with override_settings(SEVERINO_CONTROLLER_DOORBELL=str(doorbell)):
                    self.assertTrue(cadence._ring(ring))
                (rung,) = Path(directory).iterdir()
                watched = Path(setting("severino-hq-ring@.path", "PathExists", ring) or "")
                self.assertEqual(watched.name, rung.name)
                self.assertIsNone(setting("severino-hq-ring@.path", "PathChanged"))
                service = str(setting("severino-hq-ring@.path", "Unit", ring))
                self.assertEqual(setting(service, "ExecStartPre"), f"/bin/rm -f {watched}")


class DefaultCadenceTests(TestCase):
    """With the shipped cadence settings, on HQ's clock: a quarter hour of use."""

    def test_use_counts_for_a_quarter_hour_from_when_it_was_last_noted(self):
        with frozen() as clock, mock.patch.object(cadence, "wake") as wake:
            note_activity()
            self.assertTrue(wake.called, "the first use after none wakes the doorbell")
            wake.reset_mock()
            clock.shift(timedelta(seconds=59))
            note_activity()
            clock.shift(timedelta(seconds=1))
            note_activity()
            self.assertFalse(wake.called)

            clock.shift(timedelta(minutes=15) - timedelta(seconds=1))
            self.assertTrue(recently_used())
            clock.shift(timedelta(seconds=1))
            self.assertFalse(recently_used())

            note_activity()
            self.assertTrue(wake.called, "use after a quiet spell wakes the doorbell")


class AnsweredReadTests(TestCase):
    """A read is answered only by readings read after it was asked."""

    def setUp(self):
        self.start = timezone.now()
        self.enterContext(markers()[0])
        nothing_asked()

    def test_an_ask_ends_with_the_first_pass_begun_after_it_that_reads_its_kind_or_finds_nothing_newer(self):
        """A pass that had nowhere to hand a run off to, or whose read an
        operation overtook, leaves it standing, and "nothing new" is never
        said as a fresh reading."""

        from hq.domains.control_plane.tests import bridge_client

        kind, controller = DEPENDENCY_RUN_KIND, {"controller_id": "example-controller"}
        read = {"ok": True, "records": []}
        unchanged = {**read, "carried": True}

        def standing():
            return [(each.kind, each.subject) for each in read_requests.asked_reads()]

        for report, said in ((read, asks.REFRESHED), (unchanged, "Nothing new.")):
            with self.subTest(said), frozen(self.start) as clock:
                cadence.note_controller()
                bridge_client.call("sweep-due", **controller)
                clock.shift(timedelta(seconds=1))
                asked = cadence.ask(reads=(kind,), subject="example/app", activity=True)
                clock.shift(timedelta(seconds=1))
                # The pass that began before the ask stores after it.
                bridge_client.call("inventory", {kind: report}, **controller)
                for left in ({}, {kind: {**unchanged, "left_unread": ["example/app"]}}):
                    self.assertEqual(standing(), [(kind, "example/app")])
                    self.assertTrue(asks.read_standing((kind,), asked).live)
                    bridge_client.call("sweep-due", **controller)
                    clock.shift(timedelta(seconds=1))
                    bridge_client.call("inventory", left, **controller)
                self.assertEqual(standing(), [(kind, "example/app")])
                bridge_client.call("sweep-due", **controller)
                clock.shift(timedelta(seconds=1))
                bridge_client.call("inventory", {kind: report}, **controller)
                self.assertEqual(standing(), [])
                ended = asks.read_standing((kind,), asked)
                self.assertEqual((ended.state, ended.note), (asks.DONE, said))
            self.start += timedelta(hours=1)
