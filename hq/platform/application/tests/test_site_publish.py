"""A site's change in the one order that keeps its name from leading nowhere,
and a Caddyfile's approval bound to the commit that was read."""

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.platform.core import seeds
from hq.platform.core.example_estate import doors, site_steps
from hq.platform.core.example_estate.sweep import amend
from hq.platform.core.example_estate.testing import sign_in
from hq.platform.core.example_estate.work import APPS

from ..plugin_testing import form_keyed
from ..security import internal_principal
from ..site_flow import SITE
from ..site_publish import ask_again, folders_moved

_NAME = ("adguard.rewrite", "delete")
_LOAD = ("caddy.route", "publish")


class SitePublishTests(TestCase):
    def pressed(self, press, owner):
        """``press`` as its button posts it."""

        sign_in(self.client, owner)
        answer = self.client.post(press.reach[0], form_keyed(press.sends), secure=True)
        self.assertIn("/workflows/", answer.headers["Location"])

    def waiting(self):
        return [
            (each.resource.kind if each.resource else "", each.action)
            for each in OperationRequest.objects.filter(state=OperationRequest.State.QUEUED)
        ]

    def test_an_undone_site_loses_its_name_before_its_line(self):
        with seeds.built("site-done") as owner:
            row = WorkflowInstance.objects.get(workflow=SITE.name, key=site_steps.SITE)
            self.pressed(SITE.once_ended(row), owner)
            self.assertEqual(self.waiting(), [_NAME])
            doors.settled(_NAME, {})
            asked = OperationRequest.objects.get(state=OperationRequest.State.QUEUED)
            self.assertEqual((asked.action, asked.input["change"]), ("publish", "remove"))

    def test_an_approved_caddyfile_is_loaded_from_the_commit_that_was_read(self):
        with seeds.built("site-waits") as owner:
            ((_key, site),) = SITE.now().items()
            self.pressed(SITE.press(site), owner)
            asked = OperationRequest.objects.get(state=OperationRequest.State.QUEUED)
            self.assertEqual((asked.input["change"], asked.input["approved"]), (None, site.waits_for))
            doors.settled(_LOAD, {})
            self.assertEqual(self.waiting(), [("adguard.rewrite", "reconcile")])

    def test_a_folder_someone_moved_is_loaded_once(self):
        """HQ's own merge is served already, and a folder its server refused is not asked again."""

        def moved(tree):
            amend(
                REPOSITORY_KIND,
                change=lambda record: {
                    **record,
                    "read_at": timezone.now().isoformat(),
                    "front_doors": [{**door, "tree": tree} for door in record["front_doors"]],
                },
                repository=f"example/{APPS}",
            )
            folders_moved((REPOSITORY_KIND,), principal=internal_principal("controller"))
            return self.waiting()

        load = [_LOAD]
        with seeds.built("site-done"):
            self.assertEqual(moved(site_steps.FOLDER), [])
            self.assertEqual(moved("b" * 40), load)
            doors.settled(_LOAD, {"folder": "b" * 40, "refused": "server"}, refused="It does not adapt.")
            self.assertEqual((moved("b" * 40), moved("c" * 40)), ([], load))

    def test_a_release_that_brought_the_caddyfile_ends_its_wait(self):
        with seeds.built("site-waits"):
            ((_key, site),) = SITE.now().items()
            self.assertTrue(ask_again((site.names["connection_ref"],)))
            asked = OperationRequest.objects.get(state=OperationRequest.State.QUEUED)
            self.assertEqual((asked.input["change"], asked.input["approved"]), (None, ""))
            doors.settled(_LOAD, {})
            self.assertEqual(self.waiting(), [("adguard.rewrite", "reconcile")])
