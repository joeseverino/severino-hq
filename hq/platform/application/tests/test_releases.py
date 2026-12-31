"""What HQ says of its releases, read from the example estate's, and the
snapshot the one production runs keeps, not yet taken."""

from dataclasses import replace
from datetime import datetime, timedelta
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.bridge_actions import ACTIONS
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.control_plane.observations.host import (
    CONTROLLER_UNIT,
    REHEARSAL_FAILED,
    REHEARSAL_KIND,
    REHEARSAL_PASSED,
    REHEARSAL_RUNNING,
    UNIT_KIND,
)
from hq.domains.control_plane.observations.portainer import RUNTIME_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application import (
    cadence,
    error_reads,
    hq_context,
    hq_self,
    passes,
    release_snapshots,
    release_verdicts,
    releases,
    sweep_verdict,
)
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.inventory_testing import rows_swept
from hq.platform.application.refused_reports import READINGS_ACTION
from hq.platform.application.release_measures import ANONYMOUS, PASS_CPU, PASSES, SETTLE, UNIT_RUN, Testbed
from hq.platform.application.security import internal_principal
from hq.platform.core import bindings, seeds
from hq.platform.core.example_estate import doors, rehearsals
from hq.platform.core.example_estate.docker import UP_FOR, recreated
from hq.platform.core.example_estate.names import CONTROLLER, HQ_PULL_HEAD, digest, stamp
from hq.platform.core.example_estate.sweep import amend, store
from hq.platform.core.example_estate.testing import as_production, throwaway_media
from hq.platform.core.models import ReleaseSnapshot
from hq.platform.core.testing import thrown_away

RUNNING = rehearsals.RUNNING.sha
# The release before it: another commit, on another image.
EARLIER = ("0" * 40, f"ghcr.io/example/hq@{digest('hq', 'earlier')}")
PAGE = {"page": "/search/", "status": 200, "queries": 9, "repeated_queries": 1, "rows": 4, "html_bytes": 30_000}


def rehearsal(
    revision: str = HQ_PULL_HEAD, image: str = rehearsals.RUNNING.image, result: str = REHEARSAL_PASSED, **fields
) -> dict:
    """A rehearsal as the controller reads one, of ``image`` stamped
    ``revision``: one that passed walked a page, unless ``fields`` say otherwise."""

    walked = {"pages": [{**PAGE, "row_html_bytes": 1_200}]} if result == REHEARSAL_PASSED else {}
    return {"revision": revision, "image": image, "result": result, **walked, **fields}


class ReleaseTests(TestCase):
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
        return release_snapshots.readings_of(found.commit)[found.commit] if found is not None else None

    def measured_on(self, taken) -> set[Testbed]:
        return {testbed for testbed, _measure, _subject in taken.totals}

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
        runs = [subject for _testbed, measure, subject in self.settle().totals if measure == UNIT_RUN.name]

        self.assertNotIn(CONTROLLER_UNIT, runs)

    def test_a_release_keeps_its_rehearsal_at_once_and_production_in_the_pass_due_as_its_container_settles(self):
        store(REHEARSAL_KIND, rehearsal())
        started = timezone.now() - SETTLE + timedelta(minutes=1)
        self.up(started, timezone.now())
        # Everything a sweep reads was read just now, so no sweep is due.
        rows_swept()
        self.assertEqual(self.measured_on(self.settle()), {Testbed.REHEARSAL})
        sweep_verdict.ask_for_release()
        settles = started + SETTLE
        self.assertEqual(cadence.next_due(), settles)
        self.assertEqual(sweep_verdict.why_due(), "")
        self.assertIsNone(self.settle())

        with frozen(settles + timedelta(seconds=1)):
            read = sweep_verdict.begin(CONTROLLER)["read"]
            self.assertLessEqual({UNIT_KIND, RUNTIME_KIND, REHEARSAL_KIND}, set(read["kinds"]))

        # The pass it starts reads them, and keeps production's figures at that uptime.
        now = settles + timedelta(minutes=1)
        with frozen(now):
            self.up(started, now)
            ProviderInventory.objects.filter(kind__in=read["kinds"]).update(read_at=now, observed_at=now)
            self.enterContext(mock.patch.object(passes, "PASSES", passes.Passes()))
            passes.PASSES.keep(passes.Tally(200, 10.0))
            settled = self.settle()
            self.assertEqual(self.measured_on(settled), {Testbed.REHEARSAL, Testbed.PRODUCTION})
            # What keeping its answers current cost over that hour, so two releases compare on it.
            cost = [settled.totals[Testbed.PRODUCTION, each.name, ""] for each in (PASSES, PASS_CPU)]
            self.assertEqual(cost, [200, 0.05])
            sweep_verdict.rows_reported({kind: {"ok": True, "records": []} for kind in read["kinds"]}, now)
            sweep_verdict.ask_for_release()
            self.assertEqual(sweep_verdict.why_due(), "")

    def test_a_container_read_older_than_the_release_is_read_again_once_it_is_live(self):
        # Read before the release, it still names the image before it.
        self.up(timezone.now() - UP_FOR, timezone.now() - UP_FOR)
        live = timezone.now() - rehearsals.ended(rehearsals.RUNNING)
        # Every other kind read just now, so no sweep is due.
        rows_swept(portainer_runtime=timezone.now() - live + timedelta(minutes=1))

        sweep_verdict.ask_for_release()

        self.assertIn(RUNTIME_KIND, sweep_verdict.begin(CONTROLLER)["read"]["kinds"])

    def test_a_rehearsal_unread_or_under_way_is_waited_for_and_one_that_walked_no_page_is_kept_saying_so(self):
        self.up(timezone.now() - timedelta(minutes=61), timezone.now())
        failed = [{"name": "migrate", "outcome": "failed,4", "held": False}]
        now = timedelta(0)
        for case, held, age, pages in (
            ("read before the release went live", rehearsal(*EARLIER), UP_FOR, None),
            ("under way", rehearsal(result=REHEARSAL_RUNNING), now, None),
            ("a read since it went live lacks it", rehearsal(*EARLIER), now, []),
            ("it failed before its walk", rehearsal(result=REHEARSAL_FAILED, checks=failed), now, []),
            ("it passed", rehearsal(), now, ["/search/"]),
        ):
            with self.subTest(case):
                ReleaseSnapshot.objects.filter(commit=RUNNING).delete()
                store(REHEARSAL_KIND, held, age=age)
                taken = self.settle()
                self.assertEqual(taken and list(taken.pages), pages)
                self.assertEqual(bool(taken and taken.pages_unread), pages == [])

    def test_a_release_whose_container_is_not_read_keeps_its_rehearsal_and_waits_for_no_pass(self):
        store(REHEARSAL_KIND, rehearsal())
        # The last read of the containers holds the one this process replaced, on the image before.
        self.up(timezone.now() - UP_FOR * 2, timezone.now() - UP_FOR * 2)
        recreated("hq", f"ghcr.io/example/hq:2.3.0@{digest('hq', 'tiles')}")
        self.enterContext(mock.patch("hq.platform.application.request.path.own_container_id", return_value="f" * 12))

        self.assertEqual(self.measured_on(self.settle()), {Testbed.REHEARSAL})

        self.assertIsNone(release_snapshots.settles_at())
        self.assertIsNone(self.settle())
        found = hq_context.release(hq_self.own_container())
        self.assertEqual((found.commit, found.runs_deployed), (RUNNING, True))

    def test_a_release_its_event_alone_told_is_kept_once_a_read_holds_it(self):
        from ..inbound_testing import told

        store(REHEARSAL_KIND, rehearsal())
        live = timezone.now() - rehearsals.ended(rehearsals.RUNNING)
        held = {}

        def read_without_it(record):
            held.update(next(each for each in record["deployments"] if each["sha"] == RUNNING))
            deployments = [each for each in record["deployments"] if each["sha"] != RUNNING]
            return {**record, "deployments": deployments, "read_at": (live - timedelta(minutes=1)).isoformat()}

        # Read before the release's deploy began, and its success told since.
        amend(REPOSITORY_KIND, change=read_without_it, repository="example/hq")
        said = {"image": rehearsals.RUNNING.image}
        told("example/hq", "deployment_status.created", RUNNING, said, at=live, asking=True)
        self.assertIsNone(self.settle())

        # The read its success asked for lands.
        amend(
            REPOSITORY_KIND,
            change=lambda record: {**record, "deployments": [held, *record["deployments"]], "read_at": stamp()},
            repository="example/hq",
        )

        self.assertIsNotNone(self.settle())

    def test_a_commit_deployed_again_keeps_the_rehearsal_of_the_image_it_runs(self):
        store(REHEARSAL_KIND, rehearsal())
        self.up(timezone.now() - timedelta(minutes=61), timezone.now())
        self.assertEqual(self.measured_on(self.settle()), {Testbed.REHEARSAL, Testbed.PRODUCTION})

        # The same commit composed again, rehearsed, and deployed in its place.
        again = digest("hq", "deployed again")
        store(
            REHEARSAL_KIND,
            rehearsal(
                image=f"ghcr.io/example/hq@{again}", pages=[{**PAGE, "page": "/commands/", "row_html_bytes": 1_200}]
            ),
        )
        amend(
            REPOSITORY_KIND,
            change=lambda record: {
                **record,
                "deployments": [
                    {
                        **next(each for each in record["deployments"] if each["sha"] == RUNNING),
                        "image": f"ghcr.io/example/hq@{again}",
                        "created_at": stamp(timedelta(minutes=80)),
                        "ended_at": stamp(timedelta(minutes=70)),
                    },
                    *record["deployments"],
                ],
                "read_at": stamp(),
            },
            repository="example/hq",
        )
        recreated("hq", f"ghcr.io/example/hq:2.4.0@{again}")
        self.up(timezone.now() - timedelta(minutes=65), timezone.now())

        self.assertEqual(list(self.settle().pages), ["/commands/"])

    def test_a_release_githubs_page_no_longer_holds_says_what_it_said(self):
        sweep = next(action for action in ACTIONS if action.name == READINGS_ACTION)
        held = ProviderInventory.objects.get(kind=REPOSITORY_KIND).records
        page = next(each for each in held if each["repository"] == "example/hq")
        newer, live = [each for each in page["deployments"] if each.get("ended_at")][:2]
        now = timezone.now()
        ended = {"created_at": stamp(timedelta(days=2)), "ended_at": stamp(timedelta(days=2))}
        refused = {**live, **ended, "sha": "f" * 40, "state": "failure", "outcome": "refused"}

        def said(*deployments):
            """What HQ says of both once a sweep read ``deployments`` alone."""

            records = [{**page, "deployments": deployments}, *(each for each in held if each is not page)]
            with doors.controller("sweep"):
                sweep.run({"controller-id": CONTROLLER}, {REPOSITORY_KIND: {"ok": True, "records": records}})
            return [releases.get_release(each["sha"]) for each in (refused, live)], releases.delivery(now)

        records, delivery = said(newer, refused, live)
        self.assertEqual([each["outcome_said"] for each in records], ["Not deployed", "Replaced"])

        self.assertEqual(said(newer), (records, delivery))

    def test_only_the_release_production_runs_says_it_is_live(self):
        said = {item["commit"]: item["outcome_said"] for item in releases.list_releases()["items"]}

        self.assertTrue(said.pop(RUNNING).startswith("Live"))
        self.assertNotIn("Live", {words.split(",")[0] for words in said.values()})

    def test_a_release_deployed_again_and_turned_down_stands_as_it_did(self):
        for case, left in (("live", {}), ("unknown", {"state": "error", "outcome": "interrupted"})):
            with self.subTest(case), thrown_away():
                self._turned_down_again(left)

    def _turned_down_again(self, left):
        def ended(record):
            return {
                **record,
                "deployments": [{**each, **(left if each["sha"] == RUNNING else {})} for each in record["deployments"]],
            }

        amend(REPOSITORY_KIND, change=ended, repository="example/hq")
        before = releases.get_release(RUNNING)

        def again(record):
            live = next(each for each in record["deployments"] if each["sha"] == RUNNING)
            refused = {
                **live,
                "state": "inactive",
                "outcome": "not-approved",
                "created_at": stamp(),
                "ended_at": stamp(),
            }
            return {**record, "deployments": [refused, *record["deployments"]]}

        amend(REPOSITORY_KIND, change=again, repository="example/hq")

        self.assertEqual(releases.get_release(RUNNING), before)

    def test_an_error_names_the_release_since_which_none_raised_it(self):
        named = {release.name: release.sha for release in rehearsals.RELEASES}

        raised = error_reads.while_live(releases.get_release(named["redeploy"]))

        self.assertEqual([item["fixed_by"]["commit"] for item in raised], [named["previous"]])

    def test_a_release_measured_on_another_testbed_is_compared_with_nothing(self):
        found = {item["commit"]: item for item in releases.list_releases()["items"]}
        commits = list(found)
        after = commits[commits.index(rehearsals.IMPORTED_SHA) - 1]

        self.assertEqual(
            [found[commit]["verdict"]["compared_with"] for commit in (rehearsals.IMPORTED_SHA, after)], ["", ""]
        )

    def test_a_verdict_says_nothing_moved_only_of_what_was_compared(self):
        kept = release_snapshots.readings_of(*ReleaseSnapshot.objects.values_list("commit", flat=True)).values()
        read = next(each for each in kept if each.rehearsed and each.read_live)
        unread = replace(read, read_live=False)
        for case, taken, earlier, runs, said in (
            ("all of it", read, read, True, "No new failures"),
            ("this release's production still to be read", unread, read, True, ""),
            ("this release's production never read", unread, read, False, "Production not compared"),
            ("the one before's", read, unread, True, "Production not compared"),
        ):
            with self.subTest(case):
                self.assertEqual(release_verdicts.verdict(True, taken, "b" * 40, earlier, runs=runs).said, said)

    def test_a_change_is_the_difference_of_the_figures_as_written(self):
        mb = 1_048_576

        self.assertEqual(ANONYMOUS.change(87.4 * mb, 87.6 * mb), "\u2212\u20601 MB")
        self.assertEqual(ANONYMOUS.change(87.4 * mb, 87.2 * mb), "")
