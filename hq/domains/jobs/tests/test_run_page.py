"""Runs of playbooks, where a person reads and starts them: the Runs list, a
run's own page and its machine's. Every procedure here is a synthetic ``example.*`` one."""

import uuid
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.platform.application import roles
from hq.platform.application.automation_adoption import operation_registry
from hq.platform.application.automation_runs import capability_name
from hq.platform.application.cadence import AUTOMATION_WORK
from hq.platform.application.integration_validation import required_capability_names
from hq.platform.application.markup_testing import all_elements, within
from hq.platform.application.resources import every_item
from hq.platform.application.role_choices import Role
from hq.platform.application.security import web_principal
from hq.platform.application.work_runs import CANCEL, runs_on
from hq.platform.core import seeds
from hq.platform.core.example_estate.automation import CACHE_FLUSH
from hq.platform.core.example_estate.names import MACHINE
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.testing import operator

from ..models import Job
from ..views import JobListView

RUN = f"automation.{CACHE_FLUSH}.run"
MACHINE_PAGE = reverse("control_plane:machine", kwargs={"name": MACHINE})
# A capability no role grants.
UNHELD = "example.unheld"


def run_page(pk) -> str:
    return reverse("jobs:run", kwargs={"pk": pk})


class RunPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("showcase") as owner:
            cls.owner = owner

    def setUp(self):
        self.client.force_login(self.owner)

    def posts(self, url: str) -> set[str]:
        """Every address a press on the page posts to."""

        return {element.attrs.get("formaction", "") for element in all_elements(self.client.get(url).content.decode())}

    def test_every_run_and_scan_is_listed_beside_hqs_own_jobs(self):
        Job.objects.create(kind="example.job", label="Example job")
        rows = every_item("work", principal=web_principal(self.owner))
        asked = OperationRequest.objects.filter(action__in=(*AUTOMATION_WORK, OperationRequest.Action.PUBLISH))

        self.assertTrue(asked)
        self.assertEqual(
            {row["id"]: row["title"] for row in rows if row["source"] == "run"},
            {str(run.pk): str(run) for run in asked},
        )
        self.assertTrue(any(row["source"] == "job" for row in rows))

    def test_a_runs_page_offers_its_cancel_while_it_waits_and_a_scans_decides_nothing(self):
        scan = OperationRequest.objects.filter(action=OperationRequest.Action.SCAN).exclude(proposal=None).first()
        self.assertFalse({path for path in self.posts(run_page(scan.pk)) if path.endswith(("/adopt/", "/reject/"))})
        waiting = OperationRequest.objects.create(
            resource=ManagedResource.objects.exclude(operations__state__in=("queued", "claimed")).first(),
            action=OperationRequest.Action.RECONCILE,
            idempotency_key="example-waiting-reconcile",
        )
        self.assertIn(reverse("command", kwargs={"name": CANCEL}), self.posts(run_page(waiting.pk)))

    def test_a_reader_who_may_not_open_jobs_is_refused_a_runs_page_and_offered_no_link_to_one(self):
        run = runs_on(MACHINE)[0]

        def asked(read):
            return (UNHELD,) if read.name == "runs" else required_capability_names(read)

        with (
            mock.patch.object(JobListView, "required_capability", UNHELD, create=True),
            mock.patch("hq.platform.application.record_pages.required_capability_names", asked),
        ):
            self.assertEqual(self.client.get(run_page(run.id)).status_code, 403)
            html = self.client.get(MACHINE_PAGE).content.decode()

        hrefs = {element.attrs.get("href") for element in within(html, "id", "runs")}
        self.assertNotIn(run_page(run.id), hrefs)

    def test_an_id_no_run_has_is_not_found(self):
        for pk in (uuid.uuid4(), Job.objects.create(kind="example.job").pk):
            with self.subTest(pk=pk):
                self.assertEqual(self.client.get(run_page(pk)).status_code, 404)

    def test_a_machine_offers_a_reader_the_playbooks_they_may_run_there(self):
        viewer = operator()
        roles.assign(viewer, Role.VIEWER)
        for person, changes in ((self.owner, True), (viewer, False)):
            self.client.force_login(person)
            offered = self.client.get(MACHINE_PAGE).context["view"].playbooks_here
            with self.subTest(person=person.username):
                here = [each for each in operation_registry().values() if each.admits("machine", MACHINE)]
                self.assertEqual(
                    {each.capability for each in offered},
                    {capability_name(each.id) for each in here if changes or each.effect == "read"},
                )
                for each in offered:
                    self.assertEqual(list(self.client.get(each.url).context["form"]["hosts"].value()), [MACHINE])

    def test_a_link_chooses_only_a_machine_the_form_offers(self):
        form = self.client.get(reverse("command", args=[RUN]), {"hosts": ["unknown.example.com", MACHINE]}).context[
            "form"
        ]
        self.assertEqual(list(form["hosts"].value()), [MACHINE])
