"""When the controller sweeps, and how it hears that there is work.

Two properties. Applying queued work must not wait for a polling interval, and
sweeping must not cost a provider call a minute for records that change monthly.
"""

import os
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.conf import settings
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings, tag
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import (
    OperationRequest,
    ProviderConnection,
    ProviderInventory,
    ReadRequest,
)
from hq.platform.application.tests.consent import consented
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import channel_heard, connection, declare, operator

from .. import cadence, read_requests, readings
from ..cadence import (
    RECORD_CONTRACTS,
    ControllerSweepCommand,
    carried_connections,
    note_activity,
    recently_used,
    request_boot_reads,
    request_controller_sweep,
    sweep_interval,
)
from ..derivation_testing import frozen
from ..inventory_testing import whole_sweep
from ..report_testing import bridged
from ..resource_operations import OperationCommand, request_reconcile
from ..security import cli_principal
from ..sweep_verdict import sweep_due


def markers():
    directory = Path(tempfile.mkdtemp())
    return override_settings(
        SEVERINO_CONTROLLER_DOORBELL=str(directory / "doorbell"),
        SEVERINO_ACTIVITY_MARKER=str(directory / "activity"),
    ), directory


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

    def test_a_first_sweep_is_always_due(self):
        ProviderInventory.objects.all().delete()
        self.assertTrue(sweep_due()["due"])

    def test_a_kind_never_read_is_due_alone(self):
        """A kind HQ holds no reading of is read by the next pass, however
        recently the rest were, and that pass reads nothing else again."""

        ProviderInventory.objects.filter(kind="npm.proxy_host").delete()

        verdict = sweep_due()
        self.assertTrue(verdict["due"])
        self.assertIn("npm.proxy_host", verdict["only_kinds"])
        self.assertNotIn("adguard.rewrite", verdict["only_kinds"])

    @override_settings(
        SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS=60,
        SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=43200,
    )
    def test_idle_hq_sweeps_on_the_long_interval(self):
        """Nothing reads the answer until somebody opens a page.

        This is the whole saving: a minute-old view of the estate is the point
        while you are looking at it and worth nothing while you are not.
        """

        swept(age_seconds=600)

        verdict = sweep_due()
        self.assertFalse(verdict["due"])
        self.assertEqual(verdict["interval_seconds"], 43200)

    @override_settings(
        SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS=60,
        SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=43200,
    )
    def test_hq_in_use_sweeps_on_the_short_one(self):
        swept(age_seconds=600)
        note_activity()

        verdict = sweep_due()
        self.assertTrue(verdict["due"])
        self.assertEqual(verdict["interval_seconds"], 60)

    @override_settings(SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS=300)
    def test_a_kind_hq_reads_itself_does_not_make_the_sweep_due(self):
        """A public registry's reading is days old by design and is not the sweep's."""

        swept(age_seconds=30)
        swept(age_seconds=500_000, kind="registry.address")
        note_activity()

        verdict = sweep_due()
        self.assertFalse(verdict["due"])
        self.assertLess(verdict["age_seconds"], 300)

    @override_settings(SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS=300)
    def test_a_provider_that_is_down_is_tried_each_interval_not_each_run(self):
        swept(age_seconds=90_000, tried_seconds=30)
        note_activity()

        self.assertFalse(sweep_due()["due"])

    @override_settings(SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS=300)
    def test_the_reason_reads_as_lengths_of_time(self):
        swept(age_seconds=4000)
        note_activity()

        reason = sweep_due()["reason"]
        self.assertIn("1\xa0hour", reason)
        self.assertIn("every 5\xa0minutes", reason)
        self.assertNotRegex(reason, r"\d+s\b")

    @override_settings(SEVERINO_ACTIVE_WINDOW_SECONDS=0)
    def test_use_stops_counting_once_the_window_passes(self):
        note_activity()

        with frozen(timezone.now() + timedelta(seconds=5)):
            self.assertFalse(recently_used())

    def test_nobody_having_used_it_is_not_an_error(self):
        self.assertFalse(recently_used())

    @override_settings(SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS=300, SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=43200)
    def test_a_reading_events_keep_current_is_a_backstop_only_while_their_channel_is_heard(self):
        """The App's webhook keeps the repositories current, so while its
        listener is heard a sweep carries them until the idle interval; once
        it falls silent they are swept as before. A reading no event keeps
        current is swept whatever the channel says."""

        note_activity()
        swept(age_seconds=30)
        swept(age_seconds=3600, kind="github.repository")
        channel_heard()

        heard = sweep_due()
        self.assertFalse(heard["due"])
        self.assertIn("github.repository", heard["carry_kinds"])

        swept(age_seconds=50_000, kind="github.repository")
        self.assertNotIn("github.repository", sweep_due()["carry_kinds"], "past its own clock it is read again")

        swept(age_seconds=3600, kind="github.repository")
        channel_heard(silent=True)
        silent = sweep_due()
        self.assertTrue(silent["due"])
        self.assertEqual(silent["carry_kinds"], [])

        channel_heard()
        swept(age_seconds=3600, kind="github.repository")
        swept(age_seconds=3600)
        self.assertTrue(sweep_due()["due"], "a reading no event keeps current makes the sweep due")

    @override_settings(SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=60)
    def test_the_oldest_sweep_decides(self):
        """A provider swept an hour ago is due even if another was swept now,
        and that pass reads it alone; one nearly due too makes it the whole
        sweep.

        Taking the newest, one cheap provider refreshing often would report the
        whole estate as current while an expensive one went stale for a day.
        Reading everything again, a kind a sweep carried would cost every
        provider a second sweep.
        """

        whole_sweep(age=timedelta(seconds=45))
        swept(age_seconds=3600)
        swept(age_seconds=0, kind="npm.proxy_host")

        verdict = sweep_due()
        self.assertTrue(verdict["due"])
        self.assertIn("adguard.rewrite", verdict["only_kinds"])
        self.assertNotIn("npm.proxy_host", verdict["only_kinds"])

        swept(age_seconds=45, kind="npm.proxy_host")
        self.assertEqual(sweep_due()["only_kinds"], [], "a kind due within half an interval joins the whole sweep")

    @override_settings(SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=3600)
    def test_a_pass_reading_only_some_kinds_runs_each_step_due(self):
        """Kinds read at different times keep every pass to the kinds due;
        the connections and analytics come due on the sweep's clock all the
        same."""

        whole_sweep(age=timedelta(hours=1))
        # An operation read one kind again partway through the interval.
        swept(age_seconds=1440, kind="npm.proxy_host")

        verdict = bridged("sweep-due", None, controller_id="here")
        self.assertTrue(verdict["due"])
        self.assertIn("adguard.rewrite", verdict["only_kinds"])
        self.assertNotIn("npm.proxy_host", verdict["only_kinds"])
        self.assertEqual(verdict.get("steps"), ["connections", "analytics"])


class DoorbellTests(TestCase):
    def setUp(self):
        from hq.platform.core.testing import managing_everything

        managing_everything()
        self.settings_override, self.directory = markers()
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.resource = declare("a-rewrite", "adguard.rewrite", {"domain": "app.example.com", "answer": "10.0.0.1"})

    def test_queueing_work_rings_it(self):
        # Rung on commit, so the host is never told about an operation a
        # rollback then took away.
        with self.captureOnCommitCallbacks(execute=True):
            request_reconcile(
                OperationCommand(reason=""),
                consented=consented(cli_principal()),
                current_key="a-rewrite",
            )

        self.assertTrue((self.directory / "doorbell").exists())

    def test_it_carries_nothing(self):
        """No authority, no credentials, no data.

        The host may watch this and start the controller, which pulls the work
        through the path it always used. Forged or replayed, the worst it can
        cause is a controller run that finds nothing to do.
        """

        cadence._ring("controller")

        self.assertEqual((self.directory / "doorbell").read_bytes(), b"")

    def test_a_reading_hq_takes_itself_starts_its_host_job_and_wakes_no_controller(self):
        with (
            mock.patch("hq.platform.application.outbound_work.start_for_host") as start,
            self.captureOnCommitCallbacks(execute=True),
        ):
            cadence.ask(reads=("registry.image",))

        start.assert_called_once_with("registry.refresh")
        self.assertFalse(ReadRequest.objects.exists())
        self.assertFalse((self.directory / "doorbell").exists())

    def test_ringing_twice_leaves_one_doorbell(self):
        cadence._ring("controller")
        cadence._ring("controller")

        self.assertEqual([path.name for path in self.directory.iterdir()], ["doorbell"])

    @override_settings(
        SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS=60,
        SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=43200,
    )
    def test_an_operator_can_request_a_due_sweep_without_provider_authority(self):
        swept(age_seconds=600)

        with self.captureOnCommitCallbacks(execute=True):
            result = request_controller_sweep(ControllerSweepCommand(), principal=cli_principal())

        self.assertTrue(result["due"])
        self.assertTrue((self.directory / "doorbell").exists())

    @override_settings(SEVERINO_CONTROLLER_DOORBELL="/proc/nonexistent/doorbell")
    def test_a_doorbell_it_cannot_write_does_not_fail_the_write(self):
        """Queueing must not depend on the host filesystem.

        A doorbell able to fail the operation it announces would be worse than
        no doorbell: the wait it removes is an inconvenience, and refusing the
        change is the thing the operator actually asked for.
        """

        with self.captureOnCommitCallbacks(execute=True):
            result = request_reconcile(
                OperationCommand(reason=""),
                consented=consented(cli_principal()),
                current_key="a-rewrite",
            )

        self.assertTrue(result["queued"])
        self.assertEqual(OperationRequest.objects.count(), 1)


class ActivityTests(TestCase):
    def setUp(self):
        self.settings_override, self.directory = markers()
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.user = operator(self.client)

    def test_opening_a_page_counts_as_using_hq(self):
        self.client.get(reverse("control_plane:services"))

        self.assertTrue(recently_used())

    @override_settings(SEVERINO_ACTIVITY_THROTTLE_SECONDS=3600)
    def test_it_is_not_rewritten_on_every_request(self):
        """Every request checks the marker; only the first in each interval
        writes one, because this runs on the path that serves every page."""

        self.client.get(reverse("control_plane:services"))
        first = (self.directory / "activity").stat().st_mtime_ns
        self.client.get(reverse("control_plane:services"))

        self.assertEqual((self.directory / "activity").stat().st_mtime_ns, first)


class ProbesAreNotPresenceTests(TestCase):
    """A health probe must not count as somebody using HQ.

    The container polls readiness every thirty seconds. If that refreshes the
    activity marker the short interval never lapses, so the long one is
    unreachable and the controller sweeps continuously for as long as the
    container is healthy.
    """

    def setUp(self):
        self.marker = Path(tempfile.mkdtemp()) / "hq-activity"

    def _get(self, path):
        from hq.platform.core.middleware import RequestContextMiddleware

        request = RequestFactory().get(path)
        RequestContextMiddleware(lambda _r: HttpResponse("ok"))(request)

    def test_a_health_probe_does_not_mark_hq_as_used(self):
        with self.settings(SEVERINO_ACTIVITY_MARKER=str(self.marker)):
            self._get("/health/ready/")
            self.assertFalse(self.marker.exists())
            self.assertFalse(recently_used())

    def test_an_ordinary_request_still_does(self):
        with self.settings(SEVERINO_ACTIVITY_MARKER=str(self.marker)):
            self._get("/")
            self.assertTrue(self.marker.exists())
            self.assertTrue(recently_used())

    def test_repeated_probes_never_reach_the_short_interval(self):
        with self.settings(SEVERINO_ACTIVITY_MARKER=str(self.marker)):
            for _ in range(5):
                self._get("/health/live/")
            self.assertEqual(
                sweep_interval(),
                timedelta(seconds=settings.SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS),
            )


class CarriedConnectionPolicyTests(TestCase):
    """Which SSH connections a sweep may report without logging in again."""

    @override_settings(SEVERINO_SSH_PROBE_INTERVAL_SECONDS=3600)
    def test_only_recent_good_ssh_answers_are_carried(self):
        connection("ssh", "fresh", controller_id="here")
        connection("ssh", "old", controller_id="here", observed_at=timezone.now() - timedelta(minutes=61))
        connection("ssh", "failing", controller_id="here", reachable=False)
        connection("ssh", "never-asked", controller_id="here", probed=False)
        connection("cloudflare_dns", "an-api", controller_id="here")
        connection("ssh", "fresh", controller_id="elsewhere")

        self.assertEqual(carried_connections("here"), ["fresh"])
        self.assertEqual(sweep_due("here")["carry"], ["fresh"])

    def test_without_a_controller_nothing_is_carried(self):
        connection("ssh", "fresh", controller_id="here")

        self.assertEqual(sweep_due()["carry"], [])


class CarriedConnectionRecordTests(TestCase):
    """A carried report keeps the last real answer, and a new one cannot be faked."""

    def test_a_carried_connection_keeps_its_last_answer_and_its_time(self):
        from hq.domains.control_plane.models import ProviderConnection

        from ..report_testing import report_connections

        taken = timezone.now() - timedelta(minutes=20)
        connection("ssh", "shared-hosting", controller_id="here", detail="user@host:22", observed_at=taken)

        report_connections(
            [
                {
                    "connection_ref": "shared-hosting",
                    "provider": "ssh",
                    "endpoint": "192.0.2.30:22",
                    "carried": True,
                    "probed": False,
                    "detail": "Not asked again this sweep.",
                }
            ],
            controller_id="here",
        )

        row = ProviderConnection.objects.get(connection_ref="shared-hosting")
        self.assertTrue(row.probed)
        self.assertEqual(row.detail, "user@host:22")
        self.assertEqual(row.observed_at, taken)
        self.assertEqual(row.endpoint, "192.0.2.30:22")

    def test_a_carried_connection_hq_has_never_seen_is_recorded_as_unprobed(self):
        from hq.domains.control_plane.models import ProviderConnection

        from ..report_testing import report_connections

        report_connections(
            [
                {
                    "connection_ref": "new-host",
                    "provider": "ssh",
                    "carried": True,
                    "probed": False,
                    "detail": "Not asked again this sweep.",
                }
            ],
            controller_id="here",
        )

        row = ProviderConnection.objects.get(connection_ref="new-host")
        self.assertFalse(row.probed)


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

    def test_a_boot_where_delivery_is_read_asks_for_it_and_rings(self):
        self.hold("github.delivery")
        self.booted()

        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(request_boot_reads(), ("github.delivery",))
        self.assertTrue(ReadRequest.objects.filter(kind="github.delivery").exists())
        self.assertTrue((self.directory / "doorbell").exists())
        # A boot is not a person using HQ: the idle cadence stands.
        self.assertFalse(recently_used())

    def test_a_boot_where_nothing_is_held_asks_for_nothing(self):
        self.assertEqual(request_boot_reads(), ())
        self.assertFalse(ReadRequest.objects.exists())
        self.assertFalse((self.directory / "doorbell").exists())

    def test_a_kind_whose_contract_moved_is_read_and_no_other(self):
        self.hold("host.unit", "host.firewall")
        self.booted(moved=["host.unit"])

        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(request_boot_reads(), ("host.unit",))
        self.assertEqual(list(ReadRequest.objects.values_list("connection_ref", "kind")), [("", "host.unit")])
        self.assertTrue((self.directory / "doorbell").exists())
        self.assertFalse(recently_used())

    def test_a_boot_where_repositories_are_read_asks_for_their_deployments(self):
        """The deploy that booted the image moved what production runs, and
        the repositories' reading says which commit that is."""

        self.hold("github.repository", "host.firewall")
        self.booted()

        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(request_boot_reads(), ("github.repository",))
        self.assertTrue((self.directory / "doorbell").exists())
        self.assertFalse(recently_used())

    def test_a_boot_stores_the_contracts_it_asked_on(self):
        self.hold("host.firewall")
        self.booted(moved=["host.firewall"])
        request_boot_reads()
        ReadRequest.objects.all().delete()

        self.assertEqual(request_boot_reads(), ())
        self.assertFalse(ReadRequest.objects.exists())

    def test_a_first_boot_reads_every_kind_it_holds_once(self):
        # Nothing says what the records it holds were let through as.
        self.hold("host.unit", "host.firewall")

        self.assertEqual(set(request_boot_reads()), {"host.unit", "host.firewall"})
        self.assertEqual(request_boot_reads(), ())

    def test_a_kind_no_sweep_reads_is_never_asked(self):
        # HQ reads it itself: a request of the controller would go unanswered.
        self.hold("registry.domain")

        self.assertEqual(request_boot_reads(), ())
        self.assertFalse(ReadRequest.objects.exists())

    def test_a_kind_not_held_is_not_asked(self):
        self.booted(moved=["github.repository"])

        self.assertEqual(request_boot_reads(), ())


class WorkerStandingTests(TestCase):
    """Whether the controller is still arriving, which no record of a sweep can say."""

    def setUp(self):
        self.marker = Path(tempfile.mkdtemp()) / "controller-heartbeat"
        self.enterContext(override_settings(SEVERINO_CONTROLLER_HEARTBEAT=str(self.marker)))

    def test_an_installation_the_controller_never_reached_is_unknown_not_silent(self):
        standing = cadence.controller_standing()

        self.assertFalse(standing.known)
        self.assertFalse(standing.silent)
        self.assertEqual(standing.state, cadence.WorkerState.NOT_CONFIGURED)

    def test_a_reported_read_that_failed_is_an_arrival(self):
        """A failed first read stores no moment it was read, and only a
        controller reports one, so it says a controller has run."""

        bridged(
            "inventory",
            {"tailscale.policy": {"ok": False, "records": [], "error": "Tailscale refused the token."}},
            controller_id="example-controller",
        )

        self.assertTrue(cadence.controller_standing().known)

    def test_a_controller_that_just_arrived_is_not_silent(self):
        cadence.note_controller()
        standing = cadence.controller_standing()

        self.assertTrue(standing.known)
        self.assertFalse(standing.silent)
        self.assertEqual(standing.state, cadence.WorkerState.ONLINE)

    def test_one_that_stopped_arriving_is_silent(self):
        cadence.note_controller()
        later = timezone.now() + cadence.CONTROLLER_SILENT_AFTER + timedelta(minutes=1)

        with frozen(later):
            self.assertTrue(cadence.controller_standing().silent)
            self.assertEqual(cadence.controller_standing().state, cadence.WorkerState.SILENT)

    def test_the_arrival_is_noted_on_the_claim_every_applying_run_makes(self):
        """An idle pass claims too, so a healthy controller with nothing to do
        arrives. A glance pass runs when someone asks for one, and counted, it
        would hide a controller that had stopped."""

        from hq.domains.control_plane.tests import bridge_client

        bridge_client.call("glance-plan", controller_id="test")
        self.assertFalse(cadence.controller_standing().known)

        self.assertIsNone(bridge_client.call("claim", controller_id="test")["operation"])
        self.assertTrue(cadence.controller_standing().known)

    def test_a_marker_that_cannot_be_written_does_not_fail_the_controller(self):
        with override_settings(SEVERINO_CONTROLLER_HEARTBEAT="/nonexistent/dir/heartbeat"):
            cadence.note_controller()
            self.assertFalse(cadence.controller_standing().known)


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
        from hq.platform.core import doorbell

        self.assertEqual(cadence.pass_due(), "")
        self.assertFalse(doorbell.ask())
        self.assertFalse((self.directory / "doorbell").exists())

    def test_queued_work_is_a_pass(self):
        self.operation()

        self.assertEqual(cadence.pass_due(), "Work is queued.")

    def test_a_claim_whose_lease_ran_out_is_a_pass_and_a_live_one_is_not(self):
        claimed = self.operation(
            state=OperationRequest.State.CLAIMED,
            claimed_by="example-controller",
            lease_expires_at=timezone.now() + timedelta(minutes=5),
        )
        self.assertEqual(cadence.pass_due(), "")

        OperationRequest.objects.filter(pk=claimed.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(cadence.pass_due(), "Work a controller took did not finish in time.")

    def test_a_pass_comes_due_with_time_alone_at_the_moment_named_for_it(self):
        lease = timezone.now() + timedelta(minutes=5)
        self.operation(state=OperationRequest.State.CLAIMED, claimed_by="example-controller", lease_expires_at=lease)
        self.assertEqual(cadence.next_due(), lease)
        with mock.patch("django.utils.timezone.now", return_value=lease):
            self.assertEqual(cadence.pass_due(), "Work a controller took did not finish in time.")

        OperationRequest.objects.all().delete()
        sweep = cadence.next_due()
        for moment, due in ((sweep - timedelta(seconds=1), False), (sweep, True)):
            with self.subTest(due=due), mock.patch("django.utils.timezone.now", return_value=moment):
                self.assertIs(sweep_due()["due"], due)

    def test_a_dashboard_reading_asked_for_belongs_to_the_glance_pass_alone(self):
        from hq.domains.control_plane.models import DashboardRefreshRequest

        # A controller pass reading it too would read every refresh twice.
        DashboardRefreshRequest.objects.create(panel_id="weather")
        self.assertEqual(cadence.pass_due(), "")

    @override_settings(SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=30)
    def test_a_sweep_coming_due_rings(self):
        from hq.platform.core import doorbell

        self.assertIn("due", cadence.pass_due())
        self.assertTrue(doorbell.ask())
        self.assertTrue((self.directory / "doorbell").exists())


@tag("source")
class ControllerTimerTests(SimpleTestCase):
    def test_each_doorbell_is_the_one_its_path_unit_waits_on(self):
        """HQ is told only where the controller's doorbell is, and rings the
        others beside it: each must be the file its path unit on the host
        waits to exist, and the service that unit starts removes it before it
        works, so a ring while it runs starts it again when it ends."""

        units = Path(settings.BASE_DIR) / "deploy/systemd"

        def setting(unit: str, key: str) -> str | None:
            values = [
                line.removeprefix(f"{key}=")
                for line in (units / unit).read_text().splitlines()
                if line.startswith(f"{key}=")
            ]
            self.assertLessEqual(len(values), 1, (unit, key))
            return values[0] if values else None

        directories = set()
        for ring in cadence.DOORBELLS:
            path = f"severino-hq-{ring}.path"
            with self.subTest(unit=path), tempfile.TemporaryDirectory() as directory:
                with override_settings(SEVERINO_CONTROLLER_DOORBELL=str(Path(directory) / "controller-doorbell")):
                    self.assertTrue(cadence._ring(ring))
                (rung,) = Path(directory).iterdir()
                watched = Path(setting(path, "PathExists") or "")
                self.assertEqual(watched.name, rung.name)
                self.assertIsNone(setting(path, "PathChanged"))
                self.assertEqual(setting(str(setting(path, "Unit")), "ExecStartPre"), f"/bin/rm -f {watched}")
                directories.add(watched.parent)
        self.assertEqual(len(directories), 1, directories)


class DefaultCadenceTests(TestCase):
    """With the shipped cadence settings: a quarter hour of use, a marker rewritten once a minute."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.enterContext(override_settings(SEVERINO_ACTIVITY_MARKER=str(self.directory / "activity")))

    def test_use_counts_for_a_quarter_hour(self):
        note_activity()
        touched = (self.directory / "activity").stat().st_mtime

        with frozen(datetime.fromtimestamp(touched + 15 * 60, tz=UTC)):
            self.assertTrue(recently_used())
        with frozen(datetime.fromtimestamp(touched + 15 * 60 + 1, tz=UTC)):
            self.assertFalse(recently_used())

    def test_the_marker_is_rewritten_once_a_minute_at_most_and_a_quiet_spell_ended_wakes_the_doorbell(self):
        marker = self.directory / "activity"
        marker.touch()
        long_ago = 1_000_000_000
        for age, rewritten, woken in ((59, False, False), (60, True, False), (15 * 60 + 1, True, True)):
            with self.subTest(age=age):
                os.utime(marker, (long_ago, long_ago))
                with (
                    mock.patch.object(cadence, "time", SimpleNamespace(time=lambda age=age: long_ago + age)),
                    mock.patch.object(cadence, "wake") as wake,
                ):
                    note_activity()
                self.assertEqual((marker.stat().st_mtime != long_ago, wake.called), (rewritten, woken))


@override_settings(SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=3600)
class SweepBoundaryTests(TestCase):
    def setUp(self):
        self.enterContext(markers()[0])
        self.now = timezone.now()
        self.enterContext(mock.patch("django.utils.timezone.now", return_value=self.now))
        whole_sweep()

    def test_a_sweep_is_due_the_moment_its_interval_has_passed(self):
        for age, due in ((3599, False), (3600, True)):
            with self.subTest(age=age):
                swept(age_seconds=age)

                verdict = sweep_due()

                self.assertIs(verdict["due"], due)
                self.assertIs(verdict["ok"], True)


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

    def test_an_ask_alone_carries_every_ssh_connection_and_says_why(self):
        swept(age_seconds=60, kind="adguard.rewrite", tried_seconds=120)

        verdict = sweep_due("here")

        self.assertTrue(verdict["due"])
        self.assertEqual(verdict["carry"], ["down", "up"])
        self.assertEqual(verdict["only_kinds"], ["adguard.rewrite"])
        self.assertIn("not due", verdict["reason"])
        self.assertIn("adguard.rewrite", verdict["reason"])

    def test_a_sweep_due_on_its_own_clock_asks_the_failing_one_again(self):
        whole_sweep(age=timedelta(hours=2))

        verdict = sweep_due("here")

        self.assertTrue(verdict["due"])
        self.assertEqual(verdict["carry"], ["up"])
        self.assertEqual(verdict["only_kinds"], [])
        self.assertNotIn("adguard.rewrite", verdict["reason"])

    def test_a_connection_somebody_asked_for_is_probed_rather_than_carried(self):
        ReadRequest.objects.create(connection_ref="down", requested_at=timezone.now())
        swept(age_seconds=60, kind="adguard.rewrite", tried_seconds=120)

        self.assertEqual(sweep_due("here")["carry"], ["up"])

    def test_a_connection_asked_for_is_probed_on_the_sweeps_own_clock_too(self):
        ReadRequest.objects.create(connection_ref="up", requested_at=timezone.now())
        whole_sweep(age=timedelta(hours=2))

        self.assertEqual(sweep_due("here")["carry"], [])

    def test_an_ask_for_everything_reads_every_kind(self):
        ReadRequest.objects.create(requested_at=timezone.now())
        swept(age_seconds=60, kind="adguard.rewrite", tried_seconds=120)

        verdict = sweep_due("here")

        self.assertTrue(verdict["due"])
        self.assertEqual(verdict["only_kinds"], [])
        self.assertIn("every connection", verdict["reason"])

    def test_an_ask_without_a_controller_carries_nothing(self):
        swept(age_seconds=60, kind="adguard.rewrite", tried_seconds=120)

        verdict = sweep_due()

        self.assertTrue(verdict["due"])
        self.assertEqual(verdict["carry"], [])
        self.assertEqual(verdict["only_kinds"], ["adguard.rewrite"])


class AnsweredReadTests(TestCase):
    """A read is answered only by readings read after it was asked."""

    def setUp(self):
        self.start = timezone.now()
        settings_override, directory = markers()
        self.enterContext(settings_override)
        self.enterContext(override_settings(SEVERINO_CONTROLLER_HEARTBEAT=str(directory / "controller-heartbeat")))

    @contextmanager
    def at(self, seconds):
        with mock.patch("django.utils.timezone.now", return_value=self.start + timedelta(seconds=seconds)):
            yield

    def ask(self, **subject):
        ReadRequest.objects.create(requested_at=self.start, **subject)

    def read(self, kind, seconds):
        ProviderInventory.objects.update_or_create(
            kind=kind, defaults={"records": [], "reachable": True, "read_at": self.start + timedelta(seconds=seconds)}
        )

    def test_a_refresh_asked_while_a_pass_reads_waits_for_the_next_pass(self):
        from hq.domains.control_plane.tests import bridge_client

        from ..asks import DONE, read_standing

        kind, controller = "adguard.rewrite", {"controller_id": "example-controller"}
        cadence.note_controller()
        with self.at(0):
            bridge_client.call("sweep-due", **controller)
        with self.at(1):
            asked = cadence.ask(reads=(kind,), activity=True)
        # The pass that began before the ask stores after it.
        with self.at(2):
            bridge_client.call("inventory", {kind: {"ok": True, "records": []}}, **controller)
            self.assertEqual([read.kind for read in read_requests.forced_reads()], [kind])
            self.assertTrue(read_standing((kind,), asked).live)
        with self.at(3):
            bridge_client.call("sweep-due", **controller)
        with self.at(4):
            bridge_client.call("inventory", {kind: {"ok": True, "records": []}}, **controller)
            self.assertEqual(read_requests.forced_reads(), ())
            self.assertEqual(read_standing((kind,), asked).state, DONE)

    def test_every_part_of_one_page_reads_the_pending_reads_once(self):
        from django.db import connection as database
        from django.test.utils import CaptureQueriesContext

        from ..projection import projection_scope

        self.ask(kind="adguard.rewrite")
        with projection_scope(), CaptureQueriesContext(database) as captured:
            first = read_requests.forced_reads()
            self.assertEqual(read_requests.forced_reads(), first)
        self.assertEqual(sum("control_plane_readrequest" in query["sql"] for query in captured.captured_queries), 1)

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

        with mock.patch("django.utils.timezone.now", return_value=now):
            self.assertEqual(len(read_requests.forced_reads()), 1)
        with mock.patch("django.utils.timezone.now", return_value=now + timedelta(seconds=1)):
            self.assertEqual(read_requests.forced_reads(), ())


class ControllerSilenceTests(TestCase):
    def setUp(self):
        self.marker = Path(tempfile.mkdtemp()) / "not" / "yet" / "controller-heartbeat"
        self.enterContext(override_settings(SEVERINO_CONTROLLER_HEARTBEAT=str(self.marker)))

    def test_a_controller_unseen_for_half_an_hour_is_silent(self):
        cadence.note_controller()
        seen = cadence.controller_standing().seen_at

        with frozen(seen + timedelta(minutes=30)):
            self.assertFalse(cadence.controller_standing().silent)
        with frozen(seen + timedelta(minutes=30, seconds=1)):
            self.assertTrue(cadence.controller_standing().silent)
