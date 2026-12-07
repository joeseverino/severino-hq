"""The snapshot a release keeps, taken from production-shaped readings: the
example estate's release production runs, its snapshot not yet kept."""

from datetime import datetime, timedelta

from django.test import TestCase, override_settings
from django.utils import timezone

from hq.domains.control_plane.observations.host import CONTROLLER_UNIT, REHEARSAL_KIND, UNIT_KIND
from hq.domains.control_plane.observations.portainer import RUNTIME_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application import cadence, release_snapshots
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.release_measures import SETTLE, UNIT_RUN, Testbed
from hq.platform.application.security import internal_principal
from hq.platform.application.sweep_verdict import sweep_due
from hq.platform.core import bindings, seeds
from hq.platform.core.example_estate import doors, rehearsals
from hq.platform.core.example_estate.docker import UP_FOR
from hq.platform.core.example_estate.names import HQ_PULL_HEAD, stamp
from hq.platform.core.example_estate.sweep import amend, store
from hq.platform.core.example_estate.testing import as_production, throwaway_media
from hq.platform.core.models import ReleaseSnapshot

RUNNING = rehearsals.RUNNING.sha
# A rehearsal as the controller reads one, of the image stamped ``revision``.
PAGE = {"page": "/search/", "status": 200, "queries": 9, "repeated_queries": 1, "rows": 4, "html_bytes": 30_000}


def rehearsal(revision: str) -> dict:
    image = f"ghcr.io/example/hq@sha256:{revision[:1] * 64}"
    return {"revision": revision, "image": image, "result": "pass", "pages": [{**PAGE, "row_html_bytes": 1_200}]}


class SettleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("standard"):
            pass

    def setUp(self):
        ReleaseSnapshot.objects.filter(commit=RUNNING).delete()
        self.enterContext(as_production())

    def settle(self):
        hq = internal_principal(doors.CONTROLLER)
        with doors.controller("sweep"), bindings.audit_operation(operation=release_snapshots.TAKE, principal=hq):
            found = release_snapshots.settle()
        return release_snapshots.loaded(found) if found is not None else None

    def up(self, started: datetime, read: datetime) -> None:
        """HQ's container, started at ``started``, as a sweep read it at ``read``."""

        held = ProviderInventory.objects.get(kind=RUNTIME_KIND)
        held.records = [
            {**record, "started_at": started.isoformat(), "usage_read_at": read.isoformat()}
            if record["container"] == "hq"
            else record
            for record in held.records
        ]
        held.save(update_fields=["records"])

    def test_the_controller_read_by_its_own_pass_keeps_no_run_time(self):
        # Production's record: the pass that reads it is running.
        store(
            UNIT_KIND,
            {
                "unit": CONTROLLER_UNIT,
                "load": "loaded",
                "active": "activating",
                "sub": "start",
                "result": "success",
                "started_at": stamp(),
                "ended_at": stamp(timedelta(seconds=62)),
                "read_at": stamp(),
            },
        )

        # Its start is the running pass's, so no run time is kept of it.
        runs = [each for each in self.settle().measurements if each.measure == UNIT_RUN.name]

        self.assertNotIn(CONTROLLER_UNIT, [each.subject for each in runs])

    def test_a_release_keeps_its_rehearsal_at_once_and_production_once_its_container_has_run_an_hour(self):
        store(REHEARSAL_KIND, rehearsal(HQ_PULL_HEAD))

        self.up(timezone.now() - timedelta(minutes=59), timezone.now())
        self.assertEqual(self.settle().testbeds, (Testbed.REHEARSAL,))

        self.up(timezone.now() - timedelta(minutes=61), timezone.now())
        self.assertEqual(self.settle().testbeds, (Testbed.REHEARSAL, Testbed.PRODUCTION))

    def test_a_pass_comes_due_as_the_container_settles_and_keeps_the_release(self):
        store(REHEARSAL_KIND, rehearsal(HQ_PULL_HEAD))
        started = timezone.now() - SETTLE + timedelta(minutes=1)
        self.up(started, timezone.now())
        # Everything a sweep reads was read just now, so no sweep is due.
        ProviderInventory.objects.update(read_at=timezone.now(), observed_at=timezone.now())
        self.assertIsNotNone(self.settle())
        settles = started + SETTLE
        self.assertEqual(cadence.next_due(), settles)
        self.assertFalse(sweep_due()["due"])
        self.assertIsNone(self.settle())

        with frozen(settles + timedelta(seconds=1)):
            verdict = sweep_due()
            self.assertTrue(verdict["due"])
            read = verdict["read"]
            self.assertFalse(read["every_kind"])
            self.assertLessEqual({UNIT_KIND, RUNTIME_KIND, REHEARSAL_KIND}, set(read["kinds"]))

        # The pass it starts reads them, and keeps production's figures at that uptime.
        now = settles + timedelta(minutes=1)
        with frozen(now):
            self.up(started, now)
            ProviderInventory.objects.filter(kind__in=read["kinds"]).update(read_at=now, observed_at=now)
            self.assertIsNotNone(self.settle())
            self.assertFalse(sweep_due()["due"])

    # The estate's release went live days ago: the sweep's clocks and the
    # life of a read asked then are stretched past it.
    @override_settings(
        SEVERINO_READ_REQUEST_SECONDS=UP_FOR.total_seconds(),
        SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=UP_FOR.total_seconds(),
        SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS=UP_FOR.total_seconds(),
    )
    def test_a_container_read_older_than_the_release_is_read_again_once_it_is_live(self):
        # Read before the release, it still names the image before it.
        self.up(timezone.now() - UP_FOR, timezone.now() - UP_FOR)
        live = timezone.now() - rehearsals.ended(rehearsals.RUNNING)
        # Every other kind read just now, so no sweep is due.
        ProviderInventory.objects.update(read_at=timezone.now())
        ProviderInventory.objects.filter(kind=RUNTIME_KIND).update(read_at=live - timedelta(minutes=1))

        verdict = sweep_due()

        self.assertTrue(verdict["due"])
        self.assertIn(RUNTIME_KIND, verdict["read"]["kinds"])

    def test_a_rehearsal_read_before_the_release_went_live_is_waited_for(self):
        store(REHEARSAL_KIND, rehearsal("0" * 40), age=UP_FOR)
        self.assertIsNone(self.settle())

        store(REHEARSAL_KIND, rehearsal(HQ_PULL_HEAD))

        self.assertEqual(list(self.settle().pages(Testbed.REHEARSAL)), ["/search/"])

    def test_a_release_whose_rehearsal_a_read_since_it_went_live_lacks_is_kept_saying_so(self):
        store(REHEARSAL_KIND, rehearsal("0" * 40))
        taken = self.settle()

        self.assertEqual(taken.pages(Testbed.REHEARSAL), {})
        self.assertTrue(taken.pages_unread)

    def test_a_release_its_event_alone_told_is_kept_once_a_read_holds_it(self):
        from hq.domains.control_plane.models import InboundEvent, InboundOutcome, InboundSource
        from hq.domains.control_plane.observations.github import REPOSITORY_KIND
        from hq.domains.control_plane.provider_adapters.github import INBOUND, PROVIDER

        store(REHEARSAL_KIND, rehearsal(HQ_PULL_HEAD))
        live = timezone.now() - rehearsals.ended(rehearsals.RUNNING)
        held = {}

        def read_without_it(record):
            held.update(next(each for each in record["deployments"] if each["sha"] == RUNNING))
            deployments = [each for each in record["deployments"] if each["sha"] != RUNNING]
            return {**record, "deployments": deployments, "read_at": (live - timedelta(minutes=1)).isoformat()}

        # Read before the release's deploy began, and its success told since.
        amend(REPOSITORY_KIND, change=read_without_it, repository="example/hq")
        status = INBOUND[PROVIDER].facts["deployment_status"]
        success = status.read(status.asking)["fact"]
        InboundEvent.objects.create(
            provider=PROVIDER,
            event="deployment_status.created",
            subject="example/hq",
            delivery_id="c0ffee00-0000-4000-8000-000000000002",
            source=InboundSource.WORKER,
            received_at=live,
            outcome=InboundOutcome.APPLIED,
        ).told(about=RUNNING, said_at=live, fact={**success, "image": rehearsals.RUNNING.image}).save()
        self.assertIsNone(self.settle())

        # The read its success asked for lands.
        amend(
            REPOSITORY_KIND,
            change=lambda record: {**record, "deployments": [held, *record["deployments"]], "read_at": stamp()},
            repository="example/hq",
        )

        self.assertEqual(self.settle().subject, rehearsals.RUNNING.subject)
