"""What a server serves is what git holds: a change names what it replaces, its
name follows its line, an approval is of a Caddyfile, and a server left behind
is asked again."""

from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import OperationHost, OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.platform.core import seeds
from hq.platform.core.example_estate import doors, site_steps
from hq.platform.core.example_estate.names import EDGE, EDGE_NAME, LAN
from hq.platform.core.example_estate.sweep import amend
from hq.platform.core.example_estate.testing import sign_in
from hq.platform.core.example_estate.work import APPS
from hq.platform.core.testing import declare

from ..plugin_testing import form_keyed
from ..record_errors import HostRefusal
from ..security import internal_principal
from ..site_flow import SITE
from ..site_publish import PublishCommand, RemoveSiteCommand, folders_moved, planned

_NAME = ("adguard.rewrite", "reconcile")
_NAME_GONE = ("adguard.rewrite", "delete")
_LOAD = ("caddy.route", "publish")
_HAND = "status.example.com"


def _applied(tree, *names):
    at = timezone.now().isoformat()
    return {"served": {"at": at, "commit": "c" * 40, "tree": tree, "names": [*names]}, "folder": tree}


class SitePublishTests(TestCase):
    def pressed(self, press, owner):
        """``press`` made on the page it opens, else as its button posts it."""

        sign_in(self.client, owner)
        url, method = press.reach
        if method == "GET":
            self.assertContains(self.client.get(url, secure=True), "Cancel")
        sends = press.sends or {name: value for name, value in press.given.items() if name != "instance"}
        answer = self.client.post(url, form_keyed(sends), secure=True)
        self.assertIn("/workflows/", answer.headers["Location"])

    def queued(self):
        return OperationRequest.objects.get(state=OperationRequest.State.QUEUED)

    def waiting(self):
        return [
            (each.resource.kind if each.resource else "", each.action)
            for each in OperationRequest.objects.filter(state=OperationRequest.State.QUEUED)
        ]

    def swept(self, tree="", **folder):
        """What is asked once a sweep stored the server's folder, at ``tree``."""

        def change(record):
            moved = {**({"tree": tree} if tree else {}), **folder}
            folders = [{**each, **moved} if each["server"] == EDGE else each for each in record["caddy_folders"]]
            return {**record, "read_at": timezone.now().isoformat(), "caddy_folders": folders}

        amend(REPOSITORY_KIND, change=change, repository=f"example/{APPS}")
        folders_moved((REPOSITORY_KIND,), principal=internal_principal("controller"))
        return self.waiting()

    def undone(self, said, *, refused=""):
        """What follows once the server answered the removal an undone site is with ``said``."""

        with seeds.built("site-done") as owner:
            row = WorkflowInstance.objects.get(workflow=SITE.name, key=site_steps.SITE)
            self.pressed(SITE.once_ended(row), owner)
            asked = self.queued()
            self.assertEqual((asked.input["was"]["name"], asked.input["now"]), (site_steps.SITE, None))
            doors.settled(_LOAD, said, refused=refused)
            return self.waiting()

    def test_an_undone_site_loses_its_line_before_its_name(self):
        self.assertEqual(self.undone(_applied("b" * 40, EDGE_NAME)), [_NAME_GONE])

    def test_a_removal_its_server_refuses_leaves_the_name(self):
        self.assertEqual(self.undone({"refused": "no answer"}, refused="no answer"), [])

    def test_a_second_change_of_a_name_is_refused_while_the_first_is_not_over(self):
        with seeds.built("site-going"):
            for second in (PublishCommand(site_steps.SITE, "9000", EDGE), RemoveSiteCommand(site_steps.SITE, EDGE)):
                with self.assertRaises(HostRefusal) as refused:
                    planned(second)
                self.assertIn(site_steps.SITE, refused.exception.refused.details["change"][0])

    def test_a_change_keeps_what_it_leaves_out(self):
        with seeds.built("site-done"):
            left = planned(PublishCommand(site_steps.SITE, "9000")).now
            self.assertEqual((left["snippet"], bool(left["note"]), left["upstream"]), ("signed_in", True, "9000"))
            self.assertEqual(planned(PublishCommand(site_steps.SITE, "9000", note="")).now["note"], "")

    def test_undoing_a_publish_that_moved_a_name_gives_it_its_former_address(self):
        with seeds.built("site-moves") as owner:
            row = WorkflowInstance.objects.get(workflow=SITE.name, key=site_steps.SITE)
            self.pressed(SITE.once_ended(row), owner)
            doors.settled(_LOAD, _applied("b" * 40, EDGE_NAME))
            self.assertEqual((self.waiting(), self.queued().resource.spec["answer"]), ([_NAME], LAN))

    def test_an_approval_is_of_the_caddyfile_and_ends_every_wait_on_it(self):
        with seeds.built("site-waits") as owner:
            self.swept("d" * 40)  # Another commit, the same Caddyfile: it waits again, on the same approval.
            doors.settled(_LOAD, {"waits_for": site_steps.CADDYFILE, "folder": "d" * 40})
            ((_key, site),) = SITE.now().items()
            self.pressed(SITE.press(site), owner)
            asked = self.queued()
            self.assertEqual((asked.input["now"], asked.input["approved"]), (None, site_steps.CADDYFILE))
            doors.settled(_LOAD, _applied("d" * 40, EDGE_NAME, site_steps.SITE))
            self.assertEqual(self.waiting(), [_NAME])

    def test_a_load_writes_the_names_its_sites_lack(self):
        with seeds.built("site-done"):
            self.assertEqual(self.swept("b" * 40), [_LOAD])
            doors.settled(_LOAD, _applied("b" * 40, EDGE_NAME, site_steps.SITE, _HAND))
            self.assertEqual((self.waiting(), self.queued().resource.spec["domain"]), ([_NAME], _HAND))

    def test_a_server_behind_is_asked_again_as_its_waits_grow(self):
        """At once where its folder moved or a playbook changed the machine,
        and never where it stands at what git holds."""

        with seeds.built("site-done"):
            self.assertEqual(self.swept(site_steps.FOLDER), [])
            self.assertEqual(self.swept("b" * 40), [_LOAD])
            doors.settled(_LOAD, {"folder": "b" * 40, "refused": "It does not adapt"}, refused="It does not adapt.")
            self.assertEqual(self.swept(), [])
            began = timezone.now()

            def later(minutes):
                return mock.patch("django.utils.timezone.now", return_value=began + timedelta(minutes=minutes))

            with later(6):
                self.assertEqual(self.swept(), [_LOAD])
                doors.settled(_LOAD, {"folder": "b" * 40}, refused="No route to host")
                self.assertEqual(self.swept(), [])
            with later(7):
                self.assertEqual(self.swept("e" * 40), [_LOAD])
                doors.settled(_LOAD, {"folder": "e" * 40}, refused="No route to host")
            with later(8):
                changing = declare("example-release", "automation.operation", {"effect": "infrastructure_change"})
                run = OperationRequest.objects.create(
                    resource=changing,
                    action=OperationRequest.Action.RUN,
                    idempotency_key="example-release",
                    state=OperationRequest.State.SUCCEEDED,
                    completed_at=timezone.now() + timedelta(seconds=1),
                )
                OperationHost.objects.create(operation=run, host=EDGE)
                self.assertEqual(self.swept(), [_LOAD])
