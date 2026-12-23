"""A page that lists automation runs shows their evidence only to a reader who
may open Jobs, as a release's page shows its errors only to one who may read
the audit log, and is drawn again while one of them has yet to end. Every
procedure here is a synthetic ``example.*`` one."""

from unittest import mock

from django.test import TestCase
from django.urls import reverse

from hq.platform.application import roles
from hq.platform.application.markup_testing import all_elements, select, within
from hq.platform.application.role_choices import Role
from hq.platform.core import seeds
from hq.platform.core.example_estate.automation import CACHE_FLUSH
from hq.platform.core.example_estate.names import MACHINE
from hq.platform.core.example_estate.rehearsals import RUNNING
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.testing import operator

# A capability no role grants.
UNHELD = "example.unheld"


def _evidence(html, section: str = "") -> dict[str, list[str]]:
    """The words of each labeled block a row's open line shows, by its label,
    within the section ``section`` or anywhere."""

    found: dict[str, list[str]] = {}
    for element in all_elements(html):
        if "row-below" not in element.classes:
            continue
        if section and not any(ancestor.attrs.get("id") == section for ancestor in element.ancestors):
            continue
        found.setdefault(element.attrs.get("data-label", ""), []).append(element.words)
    return found


def _states(html, section: str) -> list[str]:
    """The words of each status a section's rows draw, outside what they hold back."""

    return [
        element.words
        for element in within(html, "id", section)
        if "pill" in element.classes
        and not any("row-below" in ancestor.classes for ancestor in (*element.ancestors, element))
    ]


class RunEvidencePageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("showcase") as owner:
            cls.owner = owner
        cls.viewer = operator()
        roles.assign(cls.viewer, Role.VIEWER)

    def page(self, user, url: str) -> str:
        self.client.force_login(user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_a_reader_who_may_not_open_jobs_sees_the_runs_but_not_their_evidence(self):
        from hq.domains.jobs.views import JobListView

        # The machine page is a viewer's to read, a procedure's page only an
        # operator's; Jobs is made to need what neither holds.
        for page, user, url in (
            ("machine", self.viewer, reverse("control_plane:machine", kwargs={"name": MACHINE})),
            ("procedure", self.owner, reverse("command", args=[f"automation.{CACHE_FLUSH}.run"])),
        ):
            with self.subTest(page=page):
                allowed = self.page(user, url)
                with mock.patch.object(JobListView, "required_capability", UNHELD, create=True):
                    refused = self.page(user, url)
                    self.assertEqual(self.client.get(reverse("jobs:list")).status_code, 403)

                self.assertTrue(_states(refused, "runs"))
                self.assertEqual(_states(refused, "runs"), _states(allowed, "runs"))
                self.assertTrue(_evidence(allowed, "runs"))
                self.assertEqual(_evidence(refused, "runs"), {})
                asker = self.owner.get_username()
                self.assertNotIn(asker, " ".join(element.words for element in within(refused, "id", "runs")))
                self.assertIn(asker, " ".join(element.words for element in within(allowed, "id", "runs")))

    def test_a_release_tells_of_its_server_errors_only_to_who_may_read_the_log(self):
        url = reverse("releases:detail", args=[RUNNING.sha])

        self.assertTrue(select(self.page(self.owner, url), "id", "errors"))
        self.assertFalse(select(self.page(self.viewer, url), "id", "errors"))

    def test_a_list_of_runs_is_drawn_again_while_one_it_shows_has_yet_to_end(self):
        from django.utils import timezone

        from hq.domains.control_plane.models import OperationRequest

        runs = OperationRequest.objects.filter(input__operation=CACHE_FLUSH, input__hosts=[MACHINE])
        unended = OperationRequest.objects.filter(
            state__in=(OperationRequest.State.QUEUED, OperationRequest.State.CLAIMED)
        )
        for page, url in (
            ("machine", reverse("control_plane:machine", kwargs={"name": MACHINE})),
            ("procedure", reverse("command", args=[f"automation.{CACHE_FLUSH}.run"])),
        ):
            with self.subTest(page=page):
                unended.update(state=OperationRequest.State.CANCELLED, completed_at=timezone.now())
                ended = self.page(self.owner, url)
                self.assertTrue(_states(ended, "runs"))
                self.assertFalse(
                    [found for found in select(ended, "id", "runs") if "data-fragment-live" in found.attrs]
                )

                runs.filter(pk=runs.latest("created_at").pk).update(
                    state=OperationRequest.State.QUEUED,
                    completed_at=None,
                    claimed_by="",
                    claimed_at=None,
                    lease_expires_at=None,
                )
                waiting = self.page(self.owner, url)
                (section,) = select(waiting, "id", "runs")
                self.assertEqual(section.attrs.get("data-fragment-live"), "run")

    def test_a_playbook_s_runs_say_which_were_previews(self):
        from hq.domains.control_plane.models import OperationRequest

        runs = OperationRequest.objects.filter(input__operation=CACHE_FLUSH).order_by("-created_at", "-id")
        previewed, ran = runs[:2]
        for run, check in ((previewed, True), (ran, False)):
            run.input = {**run.input, "check": check}
            run.save(update_fields=["input"])

        html = self.page(self.owner, reverse("command", args=[f"automation.{CACHE_FLUSH}.run"]))
        rows = {
            element.attrs["href"].rstrip("/").rsplit("/", 1)[-1]: next(
                row.words for row in reversed(element.ancestors) if row.tag == "tr"
            )
            for element in within(html, "id", "runs")
            if element.tag == "a" and "/runs/" in element.attrs.get("href", "")
        }
        self.assertIn("Preview", rows[str(previewed.pk)])
        self.assertNotIn("Preview", rows[str(ran.pk)])


class RunEvidenceMachineTests(TestCase):
    def blocks(self, hosts: tuple[str, ...], acted_on: tuple[str, ...]) -> dict[str, list[str]]:
        from django.template import engines

        from hq.platform.application.run_evidence import RunEvidence
        from hq.platform.application.tables import Cell, DataTable, Field, Row

        evidence = RunEvidence(
            hosts=hosts,
            events=tuple({"host": host, "task": "Example task", "outcome": "ok"} for host in acted_on),
            stated=tuple({"host": host, "kind": "example.reading", "records": [{}]} for host in acted_on),
        )
        table = DataTable("Example runs", (Field("Example"),), (Row((Cell("Example run"),), evidence=evidence),))
        html = engines["django"].from_string("{% data_table table %}").render({"table": table})
        return _evidence(html)

    def test_a_run_names_its_machine_on_each_line_only_when_it_spans_several(self):
        one = self.blocks(("example-01",), ("example-01",))
        self.assertIn("example-01", one["Machines"][0])
        for label in ("Tasks", "Readings"):
            self.assertNotIn("example-01", one[label][0])

        several = self.blocks(("example-01", "example-02"), ("example-01", "example-02"))
        for label in ("Tasks", "Readings"):
            self.assertIn("example-01", several[label][0])
            self.assertIn("example-02", several[label][0])
