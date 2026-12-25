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

from hq.domains.control_plane.models import OperationRequest, ProviderConnection, ReadRequest
from hq.domains.control_plane.observations.github import DEPENDENCY_RUN_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.tests.consent import consented
from hq.platform.core.models import AuditLog, UpstreamReading
from hq.platform.core.testing import channel_heard, connection, declare

from .. import asks, cadence, read_requests, reading_due, readings, sweep_verdict
from ..cadence import (
    RECORD_CONTRACTS,
    ControllerSweepCommand,
    carried_connections,
    note_activity,
    recently_used,
    request_boot_reads,
    request_controller_sweep,
)
from ..derivation_testing import frozen
from ..infrastructure import managed
from ..inventory_testing import whole_sweep
from ..report_testing import bridged
from ..resource_operations import OperationCommand, request_lifecycle
from ..security import cli_principal
from ..sweep_verdict import begin, sweep_due


def markers():
    directory = Path(tempfile.mkdtemp())
    return override_settings(SEVERINO_CONTROLLER_DOORBELL=str(directory / "doorbell")), directory


def swept(age_seconds, kind="adguard.rewrite", tried_seconds=None):
    """A kind last read ``age_seconds`` ago, and last tried then or since."""

    at = timezone.now() - timedelta(seconds=age_seconds)
    ProviderInventory.objects.update_or_create(
        kind=kind, defaults={"records": [], "reachable": True, "observed_at": at}
    )
    tried = at if tried_seconds is None else timezone.now() - timedelta(seconds=tried_seconds)
    ProviderInventory.objects.filter(kind=kind).update(updated_at=tried, read_at=tried)


class SweepPolicyTests(TestCase):
    def setUp(self):
        self.settings_override, self.directory = markers()
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        whole_sweep()

    @override_settings(
        SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS=60,
        SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=43200,
    )
    def test_a_sweep_is_due_an_interval_after_the_last_try_the_short_one_while_hq_is_used(self):
        for name, used, reading, due in (
            ("idle, ten minutes on", False, {"age_seconds": 600}, False),
            ("in use, ten minutes on", True, {"age_seconds": 600}, True),
            ("down, and tried since", True, {"age_seconds": 90_000, "tried_seconds": 30}, False),
            # A public registry's reading is days old by design and is not the sweep's.
            ("a kind HQ reads itself", True, {"age_seconds": 500_000, "kind": "registry.address"}, False),
        ):
            with self.subTest(name):
                swept(age_seconds=30)
                swept(**reading)
                if used:
                    note_activity()
                verdict = sweep_due()
                self.assertIs(verdict["due"], due)
                self.assertEqual(verdict["interval_seconds"], 60 if used else 43200)

    @override_settings(SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS=300, SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=43200)
    def test_a_reading_events_keep_current_is_a_backstop_only_while_their_channel_is_heard(self):
        """The App's webhook keeps the repositories current, so while its
        listener is heard a sweep only probes them, until the idle interval
        since a pass reported them read in full; a read an event asked for, of
        one repository, and a whole read that failed, leave that clock running.
        Once the channel falls silent they are swept as before. A reading no
        event keeps current is swept whatever the channel says."""

        def probed() -> bool:
            return sweep_due()["read"]["subjects"].get("github.repository") == []

        note_activity()
        channel_heard()
        self.assertFalse(probed(), "never read in full, it is due")

        self.read_in_full(age=timedelta(hours=1))
        swept(age_seconds=30)
        swept(age_seconds=30, kind="github.repository")
        self.assertTrue(probed())

        self.read_in_full(age=timedelta(seconds=50_000))
        swept(age_seconds=30, kind="github.repository")
        self.assertFalse(
            probed(), "past its own clock it is read again, though an event's read of one repository came since"
        )

        self.read_in_full(age=timedelta(seconds=10), ok=False)
        self.assertFalse(probed(), "a whole read that failed read nothing")

        self.read_in_full(age=timedelta(hours=1))
        channel_heard(silent=True)
        silent = sweep_due()
        self.assertTrue(silent["due"])
        self.assertEqual(silent["read"]["subjects"], {})

        channel_heard()
        swept(age_seconds=3600, kind="github.repository")
        swept(age_seconds=3600)
        self.assertTrue(sweep_due()["due"], "a reading no event keeps current makes the sweep due")

    def read_in_full(self, age, *, ok=True):
        """A pass ``age`` ago told to read every kind, that reported the
        repositories read, or ``ok`` false, their read failed, with the channel
        heard then, and every kind every sweep reads read since."""

        with frozen(timezone.now() - age):
            ProviderInventory.objects.all().delete()
            UpstreamReading.objects.exclude(key__startswith="sweep-whole.").delete()
            channel_heard()
            self.assertTrue(begin("example-controller")["read"]["every_kind"])
            read = {"ok": True, "records": []} if ok else {"ok": False, "records": [], "error": "GitHub refused it."}
            bridged("inventory", {"github.repository": read}, controller_id="example-controller")
        whole_sweep()
        channel_heard()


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
        self.assertFalse(ReadRequest.objects.exists())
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


class CarriedConnectionPolicyTests(TestCase):
    """Which SSH connections a sweep may report without logging in again."""

    @override_settings(SEVERINO_SSH_PROBE_INTERVAL_SECONDS=3600)
    def test_only_recent_good_ssh_answers_are_carried(self):
        connection("ssh", "fresh", controller_id="here")
        connection("ssh", "old", controller_id="here", observed_at=timezone.now() - timedelta(minutes=61))
        connection("ssh", "failing", controller_id="here", reachable=False)
        connection("ssh", "never-asked", controller_id="here", probed=False)
        connection("cloudflare_api", "an-api", controller_id="here")
        connection("ssh", "fresh", controller_id="elsewhere")

        self.assertEqual(carried_connections("here"), ["fresh"])
        self.assertEqual(sweep_due("here")["carry"], ["fresh"])
        self.assertEqual(sweep_due()["carry"], [], "a caller that is no controller carries nothing")


class CarriedConnectionRecordTests(TestCase):
    """A carried report keeps the last real answer, and a new one cannot be faked."""

    def test_a_carried_connection_keeps_its_last_answer_and_its_time(self):
        from hq.domains.control_plane.models import ProviderConnection

        from ..report_testing import report_connections

        taken = timezone.now() - timedelta(minutes=20)
        connection("ssh", "shared-hosting", controller_id="here", detail="user@host:22", observed_at=taken)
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
        ReadRequest.objects.all().delete()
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
                    list(ReadRequest.objects.values_list("connection_ref", "kind")), [("", held)] if asked else []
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
        whole_sweep()
        swept(age_seconds=60)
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
        self.operation(state=OperationRequest.State.CLAIMED, claimed_by="example-controller", lease_expires_at=lease)
        self.assertEqual(cadence.pass_due(), "")
        self.assertEqual(cadence.next_due(), lease)
        with frozen(lease):
            self.assertEqual(cadence.pass_due(), "Work a controller took did not finish in time.")

        OperationRequest.objects.all().delete()
        sweep = cadence.next_due()
        for moment, due in ((sweep - timedelta(seconds=1), False), (sweep, True)):
            with self.subTest(due=due), frozen(moment):
                self.assertIs(sweep_due()["due"], due)

    def test_a_dashboard_reading_asked_for_belongs_to_the_glance_pass_alone(self):
        from hq.domains.control_plane.models import DashboardRefreshRequest

        # A controller pass reading it too would read every refresh twice.
        DashboardRefreshRequest.objects.create(panel_id="weather")
        self.assertEqual(cadence.pass_due(), "")

    @override_settings(SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=30)
    def test_a_sweep_coming_due_rings(self):
        self.assertIn("due", cadence.pass_due())
        cadence.ring_when_due()
        self.assertTrue((self.directory / "doorbell").exists())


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


@override_settings(SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=3600, SEVERINO_SSH_PROBE_INTERVAL_SECONDS=3600)
class AskedReadCarryTests(TestCase):
    """A sweep due only because somebody asked leaves SSH as it was; a sweep due anyway probes the failing."""

    def setUp(self):
        self.enterContext(markers()[0])
        for ref, reachable in (("down", False), ("up", True)):
            connection(
                "ssh", ref, controller_id="here", reachable=reachable, observed_at=timezone.now() - timedelta(minutes=5)
            )
        ReadRequest.objects.create(kind="adguard.rewrite", requested_at=timezone.now())
        whole_sweep()

    def test_a_connection_asked_for_is_probed_on_the_sweeps_own_clock_too(self):
        ReadRequest.objects.create(connection_ref="up", requested_at=timezone.now())
        whole_sweep(age=timedelta(hours=2))

        self.assertEqual(sweep_due("here")["carry"], [])


class AnsweredReadTests(TestCase):
    """A read is answered only by readings read after it was asked."""

    def setUp(self):
        self.start = timezone.now()
        self.enterContext(markers()[0])

    def ask(self, **subject):
        ReadRequest.objects.create(requested_at=self.start, **subject)

    def read(self, kind, seconds):
        ProviderInventory.objects.update_or_create(
            kind=kind, defaults={"records": [], "reachable": True, "read_at": self.start + timedelta(seconds=seconds)}
        )

    def test_an_ask_ends_with_the_first_pass_begun_after_it_that_reads_its_kind_or_finds_nothing_newer(self):
        """A pass that had nowhere to hand a run off to, or whose read an
        operation overtook, leaves it standing, and "nothing new" is never
        said as a fresh reading."""

        from hq.domains.control_plane.tests import bridge_client

        kind, controller = DEPENDENCY_RUN_KIND, {"controller_id": "example-controller"}
        read = {"ok": True, "records": []}
        unchanged = {**read, "carried": True}

        def standing():
            rows = reading_due.standing(sweep_verdict.reach(), timezone.now())
            return [each.kind for each in read_requests.forced_reads()], [
                row.subject for row in rows if row.kind == kind and row.subject
            ]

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
                    self.assertEqual(standing(), ([kind], ["example/app"]))
                    self.assertTrue(asks.read_standing((kind,), asked).live)
                    bridge_client.call("sweep-due", **controller)
                    clock.shift(timedelta(seconds=1))
                    bridge_client.call("inventory", left, **controller)
                self.assertEqual(standing(), ([kind], ["example/app"]))
                bridge_client.call("sweep-due", **controller)
                clock.shift(timedelta(seconds=1))
                bridge_client.call("inventory", {kind: report}, **controller)
                self.assertEqual(standing(), ([], []))
                ended = asks.read_standing((kind,), asked)
                self.assertEqual((ended.state, ended.note), (asks.DONE, said))
            self.start += timedelta(hours=1)

    def test_a_connection_probed_at_the_moment_it_was_asked_for_is_still_owed(self):
        connection("tailscale", "example-tailnet", observed_at=self.start)
        self.ask(connection_ref="example-tailnet")
        for kind in read_requests.forced_kinds("example-tailnet", ""):
            self.read(kind, 5)

        self.assertEqual(len(read_requests.forced_reads()), 1)

        ProviderConnection.objects.update(observed_at=self.start + timedelta(seconds=5))
        self.assertEqual(read_requests.forced_reads(), ())

    def test_everything_is_answered_by_a_sweep_read_after_the_ask(self):
        self.ask()
        self.read("adguard.rewrite", 0)

        self.assertEqual(len(read_requests.forced_reads()), 1)

        self.read("adguard.rewrite", 1)
        self.assertEqual(read_requests.forced_reads(), ())

    def test_settling_an_answered_read_says_what_was_read(self):
        self.ask(kind="adguard.rewrite")
        self.read("adguard.rewrite", 1)

        self.assertEqual(read_requests.settle_read_requests(), 1)

        gone = AuditLog.objects.filter(object_type="Read request", action=AuditLog.Action.DELETED).get()
        self.assertIn("adguard.rewrite", gone.message)

    def test_an_unanswered_read_forces_sweeps_for_its_lifetime_only(self):
        self.ask(kind="adguard.rewrite")
        lifetime = read_requests.read_request_lifetime()
        now = self.start + lifetime

        with frozen(now - timedelta(seconds=1)):
            self.assertEqual(len(read_requests.forced_reads()), 1)
        with frozen(now):
            self.assertEqual(read_requests.forced_reads(), ())
