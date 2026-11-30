"""The snapshot a release keeps, taken from production-shaped readings: the
example estate's release production runs, its snapshot not yet kept."""

from datetime import timedelta

from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ProviderInventory
from hq.domains.control_plane.observations.host import CONTROLLER_UNIT, REHEARSAL_KIND, UNIT_KIND
from hq.domains.control_plane.observations.portainer import RUNTIME_KIND
from hq.platform.application import release_snapshots
from hq.platform.application.release_measures import UNIT_RUN, Testbed
from hq.platform.application.security import internal_principal
from hq.platform.core import bindings, seeds
from hq.platform.core.example_estate import doors, rehearsals
from hq.platform.core.example_estate.names import HQ_REVISION, iso, stamp
from hq.platform.core.example_estate.sweep import store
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

    def settle(self, *, repository_read: bool = True):
        hq = internal_principal(doors.CONTROLLER)
        with doors.controller("sweep"), bindings.audit_operation(operation=release_snapshots.TAKE, principal=hq):
            found = release_snapshots.settle(repository_read=repository_read)
        return release_snapshots.loaded(found) if found is not None else None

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

    def test_a_release_is_kept_only_once_its_container_has_run_an_hour(self):
        store(REHEARSAL_KIND, rehearsal(HQ_REVISION))
        held = ProviderInventory.objects.get(kind=RUNTIME_KIND)

        def up_for(length):
            held.records = [
                {**record, "started_at": iso(length), "usage_read_at": iso()} if record["container"] == "hq" else record
                for record in held.records
            ]
            held.save(update_fields=["records"])

        up_for(timedelta(minutes=59))
        self.assertIsNone(self.settle())

        up_for(timedelta(minutes=61))
        self.assertIsNotNone(self.settle())

    def test_a_rehearsal_read_a_sweep_after_the_units_is_kept(self):
        store(REHEARSAL_KIND, rehearsal("0" * 40))
        self.assertIsNone(self.settle())

        store(REHEARSAL_KIND, rehearsal(HQ_REVISION))

        self.assertEqual(list(self.settle().pages(Testbed.REHEARSAL)), ["/search/"])

    def test_a_release_whose_rehearsal_the_asked_read_lacks_is_kept_saying_so(self):
        store(REHEARSAL_KIND, rehearsal("0" * 40))
        self.assertIsNone(self.settle())

        store(REHEARSAL_KIND, rehearsal("0" * 40))
        taken = self.settle(repository_read=False)

        self.assertEqual(taken.pages(Testbed.REHEARSAL), {})
        self.assertTrue(taken.pages_unread)

    @override_settings(SEVERINO_HQ_REVISION="1" * 40)
    def test_a_release_promoted_from_its_pull_request_keeps_the_rehearsal_of_its_image(self):
        # A promoted image is stamped with its pull request's head, not the commit deployed.
        store(REHEARSAL_KIND, rehearsal("1" * 40))

        self.assertEqual(len(self.settle().pages(Testbed.REHEARSAL)), 1)
