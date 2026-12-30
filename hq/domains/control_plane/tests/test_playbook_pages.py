"""The Playbooks page: which decisions it offers in each state of a scan, and
where a worker is missing, how to set one up. What a decision does is
``test_automation_adoption``'s."""

from datetime import timedelta
from urllib.parse import urlsplit

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, OperationLease, OperationRequest
from hq.domains.control_plane.playbook_models import AdoptedCatalog, SourceProposal
from hq.domains.jobs.models import LIVE, JobState
from hq.platform.application.automation_adoption import catch_up, judged, operation_registry
from hq.platform.application.automation_sources import SOURCE_KEY, entry_url, playbook_table
from hq.platform.application.cadence import AUTOMATION_WORK
from hq.platform.application.markup_testing import select, with_class
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.resource_capabilities import Offered, resource_capabilities
from hq.platform.application.role_choices import Role
from hq.platform.application.roles import assign
from hq.platform.application.run_evidence import STOPPED_REPORTING
from hq.platform.application.security import web_principal
from hq.platform.application.work_runs import run_rows, run_seen_state, standing_of
from hq.platform.core import revisions, seeds
from hq.platform.core.example_estate import automation
from hq.platform.core.example_estate.names import EDGE, MACHINE
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.models import AuditLog, UpstreamReading
from hq.platform.core.testing import operator

EVERY = "every playbook"


def decisions(html: str) -> set[tuple[str, str]]:
    """Each decision a page offers: the playbook it is about, and the verb its press posts."""

    found = set()
    for press in select(html, "formaction"):
        verb = urlsplit(press.attrs["formaction"]).path.rstrip("/").rsplit("/", 1)[-1]
        if verb in {"adopt", "reject"}:
            found.add((press.attrs["value"] if press.attrs.get("name") == "playbook" else EVERY, verb))
    return found


def newest() -> SourceProposal:
    return SourceProposal.objects.order_by("-pk").first()


class PlaybooksPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("showcase") as owner:
            cls.owner = owner
            automation.unsettled(owner)

    def setUp(self):
        # Outside a request, this process reads the catalog seeded for the test.
        catch_up()
        self.client.force_login(self.owner)

    def page(self, url: str = "") -> str:
        response = self.client.get(url or reverse("control_plane:playbooks"))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_a_playbook_names_the_machines_its_last_run_set_up(self):
        automation.heads_previewed(web_principal(self.owner), automation.HOST_IN_SYNC)
        catch_up()
        table = playbook_table((operation_registry()[automation.HOST_APPLY],), None, web_principal(self.owner))
        machines = str(table.rows[0].cells[2])
        self.assertIn(MACHINE, machines)
        self.assertIn(EDGE, machines)
        self.assertNotIn("localhost", machines)

    def decide(self, verb: str, proposal: SourceProposal, **sent: str):
        return self.client.post(
            reverse(f"control_plane:playbooks_{verb}", kwargs={"proposal": proposal.pk}), form_keyed(sent)
        )

    def offers_what_may_be_decided(self):
        """The page and the scan's own entry offer each waiting change its
        Reject, and its Adopt unless HQ can't adopt it."""

        scan = newest()
        changes = judged(scan.pk).changes
        expected = {(change.key, "reject") for change in changes}
        expected |= {(change.key, "adopt") for change in changes if not change.problems}
        expected |= {(EVERY, verb) for _, verb in expected}
        for url in ("", entry_url(scan)):
            self.assertEqual(decisions(self.page(url)), expected, url or "the page")
        return changes

    def test_a_scan_offers_each_change_it_holds_the_decisions_a_person_may_take(self):
        waiting = self.offers_what_may_be_decided()
        self.assertEqual({change.change for change in waiting}, {"added", "changed", "removed"})

        with self.subTest("the commit HQ already runs from"):
            SourceProposal.objects.exclude(revision=automation.REVISION).delete()
            self.assertEqual(self.offers_what_may_be_decided(), ())

        with self.subTest("one HQ can't adopt beside others"):
            automation.partly_adoptable()
            waiting = self.offers_what_may_be_decided()
            (refused,) = (change for change in waiting if change.problems)
            self.decide("adopt", newest())
            catch_up()
            self.assertEqual([change.key for change in self.offers_what_may_be_decided()], [refused.key])

    def test_a_decided_change_is_offered_no_more_and_the_press_goes_back_where_it_was_made(self):
        scan = newest()
        entry = entry_url(scan)
        for verb, playbook, came_from in (
            ("adopt", automation.CACHE_FLUSH, ""),
            ("reject", automation.PACKAGE_UPGRADE, entry),
        ):
            with self.subTest(verb):
                answer = self.decide(verb, scan, playbook=playbook, **({"next": came_from} if came_from else {}))

                back = came_from or reverse("control_plane:playbooks")
                self.assertRedirects(answer, back, fetch_redirect_response=False)
                catch_up()
                self.assertNotIn(playbook, [change.key for change in self.offers_what_may_be_decided()])

        self.decide("reject", scan)
        self.assertEqual(decisions(self.page()) | decisions(self.page(entry)), set())

    def test_a_commit_hq_cannot_adopt_offers_only_reject_and_adopting_it_changes_nothing(self):
        # The commit before the newest is the one HQ can't adopt.
        newest().delete()
        before = AdoptedCatalog.objects.first().digest
        self.offers_what_may_be_decided()
        self.assertEqual({verb for _, verb in decisions(self.page())}, {"reject"})

        answer = self.decide("adopt", newest())

        self.assertRedirects(answer, entry_url(newest()), fetch_redirect_response=False)
        self.assertEqual(AdoptedCatalog.objects.first().digest, before)

    def test_the_first_scan_is_said_to_run_until_it_ends(self):
        """A first scan under way read as none asked for."""

        scans = OperationRequest.objects.filter(action=OperationRequest.Action.SCAN)
        first = scans.first()
        scans.exclude(pk=first.pk).delete()
        self.assertNotIn("Scanning the playbooks", self.page())

        scans.update(state=OperationRequest.State.QUEUED, completed_at=None, claimed_by="", claimed_at=None)

        self.assertIn("Scanning the playbooks", self.page())

    def test_a_viewer_is_offered_no_decision(self):
        viewer = operator()
        assign(viewer, Role.VIEWER)
        self.client.force_login(viewer)

        self.assertEqual(decisions(self.page()), set())

    def test_the_sources_record_lives_on_this_page_and_offers_neither_edit_nor_removal(self):
        record = reverse("control_plane:detail", kwargs={"key": SOURCE_KEY})

        self.assertRedirects(self.client.get(record), reverse("control_plane:playbooks"))
        self.assertEqual(resource_capabilities(ManagedResource.objects.get(key=SOURCE_KEY)).offered, Offered())

    def worker_gone(self, seen: timedelta | None = None) -> None:
        """HQ's playbook workers hold no run, and were last seen ``seen``
        ago, or never when not given."""

        now = timezone.now()
        work = OperationRequest.objects.filter(action__in=AUTOMATION_WORK)
        OperationLease.objects.filter(operation__in=work).update(expires_at=now - timedelta(minutes=1))
        heartbeat = UpstreamReading.objects.filter(key__startswith="automation.", key__endswith="-heartbeat")
        if seen is None:
            heartbeat.delete()
            work.update(claimed_at=None)
        else:
            heartbeat.update(observed_at=now - seen)
            work.exclude(claimed_at=None).update(claimed_at=now - seen)

    def test_setup_is_raised_only_while_no_worker_was_seen_within_its_interval(self):
        for seen, raised in ((timedelta(minutes=20), False), (timedelta(hours=3), True), (None, True)):
            with self.subTest(seen=seen):
                self.worker_gone(seen)
                response = self.client.get(reverse("control_plane:playbooks"))
                self.assertEqual(bool(response.context["problems"]), raised)

    def test_a_page_read_while_the_worker_is_absent_writes_nothing(self):
        """A page notices a run its worker left; only a worker or a sweep ends it."""

        self.worker_gone()
        waiting = OperationRequest.objects.get(action="run", state=OperationRequest.State.QUEUED)
        tables = [model._meta.db_table for model in (UpstreamReading, OperationRequest, AuditLog)]
        before = {table: revisions.read().counts.get(table, 0) for table in tables}

        for url in ("", reverse("jobs:run", kwargs={"pk": waiting.pk}), reverse("jobs:list")):
            self.page(url)

        self.assertEqual({table: revisions.read().counts.get(table, 0) for table in tables}, before)

    def test_each_run_stands_in_the_state_jobs_shows_it_in(self):
        runs = list(OperationRequest.objects.select_related("resource").annotate(seen=run_seen_state(timezone.now())))
        self.assertLessEqual({*LIVE, JobState.SUCCEEDED, JobState.LOST}, {run.seen for run in runs})
        for run, row in zip(runs, run_rows(runs), strict=True):
            standing = standing_of(row)
            with self.subTest(run=str(run.pk), seen=run.seen):
                seen = JobState(run.seen)
                self.assertEqual((standing.state, standing.label), (seen.stands, seen.label))
                if row.finished:
                    self.assertEqual(standing.seconds, int((row.finished - row.created_at).total_seconds()))
                if run.seen == JobState.LOST and run.state == OperationRequest.State.CLAIMED:
                    self.assertEqual(standing.note, STOPPED_REPORTING)


class NeverSetUpTests(TestCase):
    def test_where_automation_was_never_set_up_nothing_is_raised(self):
        with throwaway_media(), seeds.built("empty") as owner:
            self.client.force_login(owner)
            page = self.client.get(reverse("control_plane:playbooks"))

        self.assertFalse(with_class(page.content.decode(), "operator-command"))
