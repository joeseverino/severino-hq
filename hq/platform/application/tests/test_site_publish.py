"""What a server serves is read from it and brought to what git holds: a change
names what it replaces, its name follows its line, an approval is of a
Caddyfile, and what a server has yet to apply is asked again whole."""

from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import OperationHost, OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.caddy import SERVER_KIND
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core import seeds
from hq.platform.core.example_estate import doors, site_steps
from hq.platform.core.example_estate.names import EDGE, EDGE_NAME, LAN
from hq.platform.core.example_estate.sweep import amend
from hq.platform.core.example_estate.testing import sign_in
from hq.platform.core.example_estate.work import APPS
from hq.platform.core.testing import declare

from ..plugin_testing import form_keyed
from ..record_errors import HostRefusal
from ..report_testing import refused_part
from ..security import internal_principal
from ..site_flow import SITE
from ..site_publish import PublishCommand, RemoveSiteCommand, folders_moved, planned, waits_on
from ..workflow_pages import workflow_page

_NAME = ("adguard.rewrite", "reconcile")
_NAME_GONE = ("adguard.rewrite", "delete")
_LOAD = ("caddy.route", "publish")
_HAND = "status.example.com"
_REFUSED = {"file": "Caddyfile", "line": 3, "said": "It does not adapt"}
_MOVED = {**site_steps.STOOD, "sites": "b" * 40}


def _applied(*names):
    at = timezone.now().isoformat()
    sites = [{"name": name, "answers": True} for name in names]
    return {"applied": {"at": at}, "answered": {"at": at, "sites": sites}, "judged": _MOVED}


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

    def swept(self, *, holds=None, **moved):
        """What is asked once a sweep read the server's folder in git, with
        what ``moved`` in it, and what the server ``holds``."""

        def change(record):
            folders = [{**each, **moved} if each["server"] == EDGE else each for each in record["caddy_folders"]]
            return {**record, "read_at": timezone.now().isoformat(), "caddy_folders": folders}

        amend(REPOSITORY_KIND, change=change, repository=f"example/{APPS}")
        if holds is not None:
            site_steps.holds(EDGE, holds)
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
        self.assertEqual(self.undone(_applied(EDGE_NAME)), [_NAME_GONE])

    def test_a_removal_its_server_refuses_leaves_the_name(self):
        self.assertEqual(self.undone({"refused": _REFUSED}, refused="no answer"), [])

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

    def test_a_change_of_nothing_is_not_sent(self):
        with seeds.built("site-done") as owner:
            sign_in(self.client, owner)
            stood = {"hostname": site_steps.SITE}
            for said, nothing in ((stood, 1), ({**stood, "note": "Moved"}, 0)):
                page = self.client.get(reverse("control_plane:site_publish"), said, secure=True)
                self.assertContains(page, 'data-fragment-asks="nothing"', count=nothing)

    def test_what_hq_cannot_do_for_a_site_is_said_once_it_ended(self):
        with seeds.built("site-unwritten") as owner:
            row = WorkflowInstance.objects.get(workflow=SITE.name, key=site_steps.ELSEWHERE)
            page = workflow_page(f"{SITE.name}:{row.key}", SITE.url(row), user=owner)
            self.assertEqual(page.state.label, "Done, needs you")

    def test_undoing_a_publish_that_moved_a_name_gives_it_its_former_address(self):
        with seeds.built("site-moves") as owner:
            row = WorkflowInstance.objects.get(workflow=SITE.name, key=site_steps.SITE)
            self.pressed(SITE.once_ended(row), owner)
            doors.settled(_LOAD, _applied(EDGE_NAME))
            self.assertEqual((self.waiting(), self.queued().resource.spec["answer"]), ([_NAME], LAN))

    def test_an_approval_is_of_the_caddyfile_and_ends_every_wait_on_it(self):
        with seeds.built("site-waits") as owner:
            ((_key, site),) = SITE.now().items()
            self.pressed(SITE.press(site), owner)
            asked = self.queued()
            self.assertEqual(
                (asked.input["now"]["name"], asked.input["approved"]), (site_steps.SITE, site_steps.CADDYFILE)
            )
            doors.settled(_LOAD, _applied(EDGE_NAME, site_steps.SITE))
            self.assertEqual(self.waiting(), [_NAME])

    def test_an_approval_of_files_no_commit_ever_held_says_so(self):
        with seeds.built("site-waits") as owner:
            sign_in(self.client, owner)
            named = {"server": EDGE, "caddyfile": site_steps.CADDYFILE}
            work = waits_on(named)
            work.result["status"]["changes"]["was"] = None
            work.save(update_fields=("result",))
            page = self.client.get(reverse("control_plane:caddyfile_approve", kwargs=named), secure=True)
            self.assertContains(page, "No commit holds the files this server serves now")

    def test_a_load_writes_the_names_its_sites_lack(self):
        with seeds.built("site-done"):
            self.assertEqual(self.swept(files=_MOVED), [_LOAD])
            doors.settled(_LOAD, _applied(EDGE_NAME, site_steps.SITE, _HAND))
            self.assertEqual((self.waiting(), self.queued().resource.spec["domain"]), ([_NAME], _HAND))

    def test_a_server_behind_is_asked_again_as_its_waits_grow(self):
        """At once where either side moved or a playbook changed the machine,
        and never where it holds what git does."""

        with seeds.built("site-done"):
            stood = {**site_steps.STOOD, "sites": site_steps.WITH_SITE}
            self.assertEqual(self.swept(), [])
            self.assertEqual(self.swept(holds={**stood, "caddyfile": "f" * 40}), [_LOAD])
            doors.settled(_LOAD, {"judged": stood, "refused": _REFUSED}, refused="It does not adapt.")
            self.assertEqual(self.swept(), [])
            began = timezone.now()

            def later(minutes):
                return mock.patch("django.utils.timezone.now", return_value=began + timedelta(minutes=minutes))

            with later(6):
                self.assertEqual(self.swept(), [_LOAD])
                doors.settled(_LOAD, {"judged": stood}, refused="No route to host")
                self.assertEqual(self.swept(), [])
            with later(7):
                self.assertEqual(self.swept(files=_MOVED), [_LOAD])
                doors.settled(_LOAD, {"judged": _MOVED}, refused="No route to host")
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

    def test_a_removal_its_server_never_heard_of_is_asked_again_whole(self):
        """Its line is out of git, so its name goes once the server is back."""

        with seeds.built("site-done") as owner:
            row = WorkflowInstance.objects.get(workflow=SITE.name, key=site_steps.SITE)
            self.pressed(SITE.once_ended(row), owner)
            doors.settled(_LOAD, {"judged": _MOVED}, refused="No route to host")
            began = timezone.now()
            with mock.patch("django.utils.timezone.now", return_value=began + timedelta(minutes=6)):
                read = ProviderInventory.objects.filter(kind=SERVER_KIND)
                silent = refused_part(
                    "", connection_ref=EDGE, refusal="network", reason="", detail="", read_at=began.isoformat()
                )
                read.update(refused_parts=[silent])
                self.assertEqual(self.swept(files=_MOVED, sites=[]), [])
                read.update(refused_parts=[])
                self.assertEqual(self.swept(), [_LOAD])
                asked = self.queued()
                self.assertEqual((asked.input["was"]["name"], asked.input["now"]), (site_steps.SITE, None))
                doors.settled(_LOAD, _applied(EDGE_NAME))
                self.assertEqual(self.waiting(), [_NAME_GONE])

    def test_a_server_that_would_apply_nothing_is_asked_for_nothing(self):
        with seeds.built("site-done"):
            for said in ({"running": False}, {"outdated": "Its receiver is older than this HQ needs"}):
                with self.subTest(said=said), self.assertRaises(HostRefusal):
                    site_steps.holds(EDGE, _MOVED, **said)
                    self.assertEqual(self.swept(), [])
                    planned(PublishCommand("new.example.com", "9000", EDGE))

    def test_a_name_another_text_serves_is_refused_naming_where_it_is_changed(self):
        with seeds.built("site-done"):
            amend("caddy.route", {"connection_ref": EDGE, "domain": _HAND})
            with self.assertRaises(HostRefusal) as refused:
                planned(PublishCommand(_HAND, "9000", EDGE))
            self.assertIn("Caddyfile", str(refused.exception.refused.details))
