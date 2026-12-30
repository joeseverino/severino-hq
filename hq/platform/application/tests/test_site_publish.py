"""What a server serves is read from it and brought to what git holds: a change
names what it replaces, its name follows its line, an approval is of a
Caddyfile, and what a server has yet to apply is asked again whole."""

from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import (
    ApprovalRequest,
    ManagedResource,
    OperationHost,
    OperationRequest,
    ProviderConnection,
    WorkflowInstance,
)
from hq.domains.control_plane.observations.caddy import SERVER_KIND
from hq.domains.control_plane.observations.forgejo import REPOSITORY_KIND, ForgejoRepositoryRecord
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.site_views import OTHER, SiteForm
from hq.platform.core import seeds
from hq.platform.core.example_estate import doors, site_steps
from hq.platform.core.example_estate.names import EDGE, EDGE_NAME, HOME_NAME, HQ, LAN, MACHINE, SERVERS, SIGN_IN
from hq.platform.core.example_estate.sweep import amend, read_again
from hq.platform.core.example_estate.testing import sign_in
from hq.platform.core.models import Pin
from hq.platform.core.testing import connection, declare, thrown_away

from ..action_links import Press
from ..approval_review import change_said
from ..automation_heads import HEAD
from ..cadence import ControllerSweepCommand, request_controller_sweep
from ..capabilities import execute_capability
from ..change_flow import UNDO
from ..checks import require
from ..dashboard import readable_notifications
from ..facts import records_of
from ..history import asked_by
from ..instance_rows import ref
from ..instances import instances
from ..markup_testing import elements, with_class
from ..plugin_testing import form_keyed
from ..projection import projection_scope
from ..reading_due import next_due
from ..record_errors import HostRefusal, PolicyError
from ..report_testing import refused_part
from ..resource_operations import end
from ..run_outcome import OUTCOME, Ending, ended_as
from ..security import internal_principal, mcp_principal, web_principal
from ..sequence_reads import get_instance
from ..site_flow import BEHIND, SITE, putting, site_presses
from ..site_loads import folders_moved, waiting
from ..site_publish import AGAIN, PUBLISH, REMOVE, PublishCommand, RemoveSiteCommand, planned
from ..site_servers import (
    PRIVATE_CA,
    SERVED,
    Behind,
    Reason,
    SiteServer,
    folder_of,
    leads_to,
    resolves,
    site_servers,
)
from ..whereabouts import holder
from ..work_runs import call_work, standing
from ..workflow_pages import workflow_page
from .writers import keyed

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
    @classmethod
    def setUpTestData(cls):
        cls.sites = cls.enterClassContext(seeds.shared("site-done"))

    def pressed(self, press, owner):
        """``press`` made as the page it opens posts it, by that page's own words, else as its button does."""

        sign_in(self.client, owner)
        url, method = press.reach
        if method == "GET":
            page = self.client.get(url, secure=True)
            button = next(each for each in with_class(page, "primary") if each.tag == "button")
            named = button.attrs.get("form", "")
            form = next(
                each for each in elements(page, "form") if each in button.ancestors or named == each.attrs.get("id")
            )
            if press.variant == UNDO:
                self.assertEqual(button.words, press.label)
            fields = [each.attrs for each in elements(page, "input") if form in each.ancestors]
            sends = {each["name"]: each["value"] for each in (*fields, button.attrs) if "name" in each}
            url = button.attrs.get("formaction") or form.attrs["action"]
        else:
            named = {**press.given, **(press.target or {})}
            sends = press.sends or {name: value for name, value in named.items() if name != "instance"}
            sends = form_keyed(sends)
        answer = self.client.post(url, sends, secure=True)
        self.assertIn("/workflows/", answer.headers["Location"])

    def site(self, key=site_steps.SITE):
        return WorkflowInstance.objects.filter(workflow=SITE.name, key=key).latest("opened_at")

    def change(self, owner, name=site_steps.SITE, note=""):
        """A change of ``name`` pressed: its site as git then holds it."""

        now = {"name": name, "snippet": "app", "upstream": "9000", "note": note}
        self.pressed(putting(name, EDGE, now, AGAIN), owner)
        return now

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

        amend(REPOSITORY_KIND, change=change, repository=SERVERS)
        if holds is not None:
            site_steps.holds(EDGE, holds)
        folders_moved((REPOSITORY_KIND,), principal=internal_principal("controller"))
        return self.waiting()

    def undone(self, said, *, refused=""):
        """What follows once the server answered the removal an undone site is with ``said``."""

        with self.sites.holding("site-done") as owner:
            row = WorkflowInstance.objects.get(workflow=SITE.name, key=site_steps.SITE)
            self.pressed(SITE.once_ended(row), owner)
            asked = self.queued()
            self.assertEqual((asked.input["was"]["name"], asked.input["now"]), (site_steps.SITE, None))
            doors.settled(_LOAD, said, refused=refused)
            return self.waiting()

    def test_a_removal_its_server_refuses_leaves_the_name(self):
        self.assertEqual(self.undone({"refused": _REFUSED}, refused="no answer"), [])

    def test_a_name_is_settled_by_where_it_leads_once_that_is_done(self):
        """One that moved since stays, and its step says so; one that went is written."""

        elsewhere = site_steps.MOVED_TO
        for seed, leads, follows in (
            ("site-done", elsewhere, []),
            ("site-done", "", []),
            ("site-moves", elsewhere, []),
            ("site-moves", "", [_NAME]),
        ):
            with self.subTest(seed=seed, leads=leads), self.sites.holding(seed) as owner:
                self.pressed(SITE.once_ended(self.site()), owner)
                name = ManagedResource.objects.filter(kind=_NAME[0], spec__domain=site_steps.SITE)
                if leads:
                    name.update(spec={"domain": site_steps.SITE, "answer": leads})
                else:
                    name.delete()
                    amend(_NAME[0], change=lambda _record: None, domain=site_steps.SITE)
                doors.settled(_LOAD, _applied(EDGE_NAME))
                self.assertEqual(self.waiting(), follows)
                said = {each["title"]: each.get("note", "") for each in self.site().steps}
                self.assertEqual(elsewhere in said.get("DNS name", ""), leads == elsewhere)

    def test_undo_puts_back_the_line_as_it_was_whatever_snippet_it_had(self):
        name = "pictures.example.com"
        for snippet in ("private_ca", "made_for_it"):
            stood = {"name": name, "snippet": snippet, "upstream": "2283", "note": ""}
            held = {"files": _MOVED, "holds": _MOVED, "snippets": ["app", "sso", "private_ca", "made_for_it"]}
            for change in ({**stood, "upstream": "9000"}, None):
                with self.subTest(snippet=snippet, change=change), self.sites.holding("site-done") as owner:
                    self.swept(sites=[stood], **held)
                    self.pressed(putting(name, EDGE, change, AGAIN if change else ""), owner)
                    now = self.queued().input["now"]
                    doors.settled(_LOAD, _applied(EDGE_NAME, *([name] if now else [])))
                    OperationRequest.objects.filter(state=OperationRequest.State.QUEUED).delete()
                    self.swept(sites=[now] if now else [], **held)
                    self.pressed(SITE.once_ended(self.site(name)), owner)
                    self.assertEqual(self.queued().input["now"], stood)

    def test_a_renamed_site_takes_its_dns_name_and_pins_with_it_and_undo_gives_them_back(self):
        old, new = site_steps.SITE, "watch.example.com"
        with self.sites.holding("site-done") as owner:
            for name in (new, old):
                Pin.objects.filter(target_key=name).delete()
            Pin.objects.create(user=owner, target_kind="service", target_key=old)
            stood = site_servers()[EDGE].site(old)
            renamed = {**stood, "name": new}
            sends = {"hostname": new, "renames": old, "server": EDGE, "upstream": stood["upstream"]}
            for now, press in ((renamed, None), (stood, "undo")):
                if press is None:
                    self.pressed(Press(PUBLISH, given=sends, variant=AGAIN), owner)
                else:
                    self.pressed(SITE.once_ended(self.site(new)), owner)
                was = stood if press is None else renamed
                asked = self.queued()
                self.assertEqual((asked.input["was"], asked.input["now"]), (was, now))
                doors.settled(_LOAD, _applied(EDGE_NAME, now["name"]))
                self.assertCountEqual(self.waiting(), [_NAME, _NAME_GONE])
                doors.settled(_NAME, {})
                doors.settled(_NAME_GONE, {})
                self.assertEqual(
                    {name: leads_to(name) is not None for name in (old, new)},
                    {old: now["name"] == old, new: now["name"] == new},
                )
                pinned = Pin.objects.get(user=owner, target_kind="service", target_key__in=(old, new))
                self.assertEqual(pinned.target_key, now["name"])
                self.swept(sites=[now], files=_MOVED, holds=_MOVED)

    def test_a_site_is_served_by_the_snippet_that_has_a_certificate_for_its_name(self):
        """And by one made for it, which no other is given, whatever else of it changes."""

        def snippet(name, **said):
            return planned(PublishCommand(name, "9000", MACHINE, **said)).now["snippet"]

        with self.sites.holding("site-done"):
            self.assertEqual(snippet("new.example.com"), "app")
            self.assertEqual(snippet("new.example.com", snippet="private_ca"), "app")
            self.assertEqual(snippet("attic"), "private_ca")
            self.assertEqual(snippet("attic", renames=HOME_NAME), "private_ca")
            self.assertEqual(snippet("attic.example.com", renames=HOME_NAME), "app")
            self.assertEqual(snippet("attic", snippet="sso"), "sso")
            self.assertEqual(snippet(HQ), "hq")
            with self.assertRaises(HostRefusal):
                snippet("new.example.com", snippet="hq")

    def test_a_change_says_what_it_is_known_to_end_in(self):
        with self.sites.holding("site-done"):
            for name, says in ((HOME_NAME, 0), ("new.example.com", 0), ("attic", 1), ("attic.example.org", 2)):
                with self.subTest(name=name):
                    self.assertEqual(len(planned(PublishCommand(name, "9000", MACHINE)).warnings), says)
            # Its own `private_ca` asks for no certificate file.
            self.swept(snippets=["private_ca"])
            (by_hand,) = planned(PublishCommand("attic.example.org", "9000", EDGE)).warnings
            self.assertIn("point attic.example.org to ", by_hand)

    def test_hqs_own_name_and_its_sign_ins_are_never_given_up(self):
        with self.sites.holding("site-done"):
            for name in (HQ, SIGN_IN):
                for command in (RemoveSiteCommand(name), PublishCommand("new.example.com", "9000", renames=name)):
                    with (
                        self.subTest(name=name, command=type(command).__name__),
                        self.settings(SEVERINO_SITE_HOST=HQ, OIDC_ISSUER=f"https://{SIGN_IN}"),
                        self.assertRaisesMessage(HostRefusal, "HQ uses this name"),
                    ):
                        planned(command)

    def test_every_name_with_a_line_or_a_record_nothing_serves_offers_what_may_be_done(self):
        def offered(name):
            return [press.capability for press in site_presses(name)]

        with self.sites.holding("site-done") as owner:
            for server in site_servers().values():
                for site in server.sites:
                    self.assertEqual(offered(site["name"]), [PUBLISH, REMOVE])
            self.assertEqual(offered(_HAND), [])
            declare("left-dns", "adguard.rewrite", {"domain": _HAND, "answer": LAN})
            # A record of a name another text serves is not removed.
            amend("caddy.route", {"connection_ref": MACHINE, "domain": _HAND})
            self.assertEqual(offered(_HAND), [])
            with self.assertRaises(HostRefusal):
                planned(RemoveSiteCommand(_HAND))
            amend("caddy.route", change=lambda record: None, domain=_HAND)
            self.assertEqual(offered(_HAND), [REMOVE])
            self.pressed(site_presses(_HAND)[0], owner)
            doors.settled(_LOAD, _applied(HQ))
            self.assertEqual(self.waiting(), [_NAME_GONE])

    def test_a_site_on_another_machine_takes_a_port_there_and_a_note_says_what_it_refuses(self):
        with self.sites.holding("site-done") as owner:
            sign_in(self.client, owner)
            amend("caddy.route", change={"upstream": "100.101.102.106:3000"}, domain="git.example.com")
            form = reverse("control_plane:site_publish")
            there = {"hostname": "git.example.com", "renames": "git.example.com"}
            self.assertContains(self.client.get(form, there, secure=True), f"Port on {EDGE}")
            for note, count in (("Kept", 0), ("{old}", 1)):
                page = self.client.get(form, {**there, "note": note}, secure=True)
                self.assertContains(page, "without braces", count=count)

    def test_a_server_whose_sites_all_have_certificates_of_their_own_is_published_to(self):
        """What the form holds and does not ask is an answer it takes."""

        with self.sites.holding("site-done"), mock.patch.object(SiteServer, "offered", (PRIVATE_CA,)):
            held = SiteForm.holding("new.example.com", {"server": MACHINE, "app": OTHER, "upstream": "9000"})
            self.assertEqual(SiteForm(held, initial=held).errors, {})

    def test_the_form_asks_whether_people_sign_in_first(self):
        """Ticked for a new site, as a site stands, never asked of one whose snippet was made for it, and as the form stands since."""

        made = {"name": "board.example.com", "snippet": "made_for_it", "upstream": "2283", "note": ""}
        with self.sites.holding("site-done"):
            self.swept(sites=[*site_servers()[EDGE].sites, made], snippets=["app", "sso", "made_for_it"])
            to = {"app": OTHER, "server": EDGE, "upstream": "9000"}
            filled = {**to, "note": ""}
            for name, said, sends in (
                ("new.example.com", to, "sso"),
                ("new.example.com", filled, "app"),
                ("new.example.com", {**filled, "snippet": "sso"}, "sso"),
                (site_steps.SITE, {}, "sso"),
                (site_steps.SITE, filled, "app"),
                (EDGE_NAME, {}, "app"),
                (made["name"], {}, None),
                (made["name"], filled, None),
            ):
                with self.subTest(name=name, said=said):
                    held = SiteForm.holding(name, said)
                    form = SiteForm(held, initial=held)
                    self.assertEqual((form.errors, form.sends.get("snippet")), ({}, sends))

    def test_a_new_site_said_nothing_of_is_noted_as_its_app(self):
        with self.sites.holding("site-done"):
            app = next(each for each, _words in SiteForm().fields["app"].choices if each not in ("", OTHER))
            for held, note in (({}, holder(*app.split(" "))), ({"note": "Kept"}, "Kept"), ({"renames": HOME_NAME}, "")):
                form = SiteForm(SiteForm.holding("new.example.com", {"app": app, **held}))
                self.assertEqual((form.errors, form.sends["note"]), ({}, note))

    def test_a_refusal_of_a_field_the_form_hides_is_said(self):
        with self.sites.holding("site-done") as owner:
            sign_in(self.client, owner)
            sends = {"hostname": "new.example.com", "app": OTHER, "server": EDGE, "upstream": "9000", "renames": "a b"}
            page = self.client.post(reverse("control_plane:site_publish"), form_keyed(sends), secure=True)
            self.assertContains(page, "<strong>Current name</strong>", status_code=400)

    def test_a_second_change_of_a_name_is_refused_while_the_first_is_not_over(self):
        with self.sites.holding("site-going"):
            for second in (PublishCommand(site_steps.SITE, "9000", EDGE), RemoveSiteCommand(site_steps.SITE, EDGE)):
                with self.assertRaises(HostRefusal) as refused:
                    planned(second)
                self.assertIn(site_steps.SITE, refused.exception.refused.details["change"][0])

    def test_a_change_keeps_what_it_leaves_out(self):
        with self.sites.holding("site-done"):
            left = planned(PublishCommand(site_steps.SITE, "9000")).now
            self.assertEqual((left["snippet"], bool(left["note"]), left["upstream"]), ("sso", True, "9000"))
            self.assertEqual(planned(PublishCommand(site_steps.SITE, "9000", note="")).now["note"], "")

    def test_a_change_of_nothing_is_not_sent(self):
        with self.sites.holding("site-done") as owner:
            sign_in(self.client, owner)
            stood = {"hostname": site_steps.SITE, "renames": site_steps.SITE}
            for said, nothing in ((stood, 1), ({**stood, "note": "Moved"}, 0)):
                page = self.client.get(reverse("control_plane:site_publish"), said, secure=True)
                self.assertContains(page, 'data-fragment-asks="nothing"', count=nothing)

    def test_what_hq_cannot_do_for_a_site_is_said_once_it_ended(self):
        """Unless another DNS provider HQ reads leads its name there already, or its server found it ``led`` there."""

        name = site_steps.ELSEWHERE
        zone = name.partition(".")[2]
        here, away = resolves(site_steps.SITE, site_servers()[EDGE]).now, "192.0.2.99"
        for record, leads, led, says in (
            (name, away, "", "Done, action needed"),
            (name, here, "", "Done"),
            (f"*.{zone}", here, "", "Done"),
            ("", "", here, "Done"),
            ("", "", away, "Done, action needed"),
        ):
            with self.subTest(record=record, leads=leads, led=led), self.sites.holding("site-done") as owner:
                if record:
                    amend("cloudflare.dns_record", {"zone": zone, "name": record, "record_type": "A", "content": leads})
                self.change(owner, name)
                applied = _applied(name)
                applied["answered"]["sites"][0]["address"] = led
                doors.settled(_LOAD, applied)
                row = self.site(name)
                page = workflow_page(f"{SITE.name}:{row.key}", SITE.url(row), user=owner)
                self.assertEqual(page.state.label, says)

    def test_a_held_publish_says_on_its_row_the_port_it_opens_and_to_whom(self):
        with self.sites.holding("site-done"):
            sent = keyed({"hostname": "vault.example.com", "server": EDGE, "upstream": "8200"})
            answer = execute_capability(PUBLISH, sent, principal=mcp_principal())
            said = str(change_said(ApprovalRequest.objects.get(pk=answer["approval"]["id"])))
            self.assertRegex(
                said, r"^Access: Anyone on the network, DNS name: vault.example.com at .+vault\.example\.com 8200$"
            )

    def test_hq_writes_a_name_only_through_an_adguard_home_and_in_no_domain_another_provider_holds(self):
        with self.sites.holding("site-done"):
            server = site_servers()[EDGE]
            beside = "first." + site_steps.SITE.partition(".")[2]
            adguard = ProviderConnection.objects.filter(provider="adguard")
            for manages in (False, True):
                adguard.update(manages=manages)
                with projection_scope():
                    self.assertEqual(bool(resolves(beside, server).writes), manages)
            ManagedResource.objects.filter(kind="adguard.rewrite").delete()
            self.assertTrue(resolves("first.example.net", server).writes)
            # Its domain is one the connected Cloudflare account answers for.
            self.assertFalse(resolves(beside, server).writes)
            adguard.update(manages=False)
            with projection_scope():
                self.assertFalse(resolves("first.example.net", server).writes)

    def test_a_name_kept_at_another_family_of_answer_is_never_given_an_address_beside_it(self):
        """AdGuard follows a CNAME, or an IPv6 answer, whatever address stands beside it."""

        name = f"new.{site_steps.SITE.partition('.')[2]}"
        with self.sites.holding("site-done"):
            server = site_servers()[EDGE]
            here = resolves(name, server).writes
            self.assertTrue(here)
            for answer, writes in (
                ("192.0.2.99", here),
                ("AAAA", here),
                ("else.example.net", ""),
                ("2001:db8::99", ""),
            ):
                with self.subTest(answer), thrown_away():
                    declare("new-dns", "adguard.rewrite", {"domain": name, "answer": answer})
                    self.assertEqual(resolves(name, server).writes, writes)

    def test_undoing_a_publish_that_moved_a_name_gives_it_its_former_address(self):
        with self.sites.holding("site-moves") as owner:
            row = WorkflowInstance.objects.get(workflow=SITE.name, key=site_steps.SITE)
            self.pressed(SITE.once_ended(row), owner)
            doors.settled(_LOAD, _applied(EDGE_NAME))
            self.assertEqual((self.waiting(), self.queued().resource.spec["answer"]), ([_NAME], LAN))

    def test_an_approval_is_of_the_caddyfile_and_ends_every_wait_on_it(self):
        with self.sites.holding("site-waits") as owner:
            ((_key, site),) = SITE.now().items()
            self.assertTrue(call_work(site.work).standing.live)
            self.pressed(SITE.press(site), owner)
            asked = self.queued()
            self.assertEqual(
                (asked.input["now"]["name"], asked.input["approved"]), (site_steps.SITE, site_steps.CADDYFILE)
            )
            doors.settled(_LOAD, _applied(EDGE_NAME, site_steps.SITE))
            self.assertEqual(self.waiting(), [_NAME])
            # What was asked first is under way to the end of what its approval started.
            self.assertTrue(call_work(site.work).standing.live)
            doors.settled(_NAME, {})
            self.assertEqual(call_work(site.work).standing.state, "done")

    def test_a_load_that_waits_is_under_way_until_its_server_loads_its_folder(self):
        with self.sites.holding("site-load-waits"):
            publishes = OperationRequest.objects.filter(action=OperationRequest.Action.PUBLISH)
            load = publishes.filter(instance__key=folder_of(EDGE)).latest("created_at")
            self.assertTrue(call_work(load).standing.live)
            files = {**site_steps.STOOD, "sites": "c" * 40}
            self.assertEqual(self.swept(files=files, holds=files), [_LOAD])
            doors.settled(_LOAD, {**_applied(EDGE_NAME), "judged": files})
            self.assertEqual(call_work(load).standing.state, "done")

    def test_an_approval_shows_all_that_it_loads(self):
        """The change judged last has the whole difference, wherever the one that waits is named."""

        with self.sites.holding("site-waits") as owner:
            ((_key, first),) = SITE.now().items()
            self.change(owner, _HAND)
            line = f"import app {_HAND} 9000"
            changes = {"was": None, "now": {"caddyfile": "", "sites": line}}
            doors.settled(_LOAD, {**first.work.result["status"], "changes": changes}, told="It waits")
            for key, each in SITE.now().items():
                step = next(step for step in SITE.live(self.site(key)).steps if step.title == "Apply approval")
                self.assertEqual(_HAND in str(step.standing.note), key != _HAND)
                self.assertContains(self.client.get(SITE.press(each).reach[0], secure=True), line)
            self.pressed(SITE.press(each), owner)
            # Once approved, what waits there is loaded, and asks nobody again.
            self.assertEqual(waiting(SERVERS), ())

    def test_one_approval_loads_every_server_of_its_repository_or_none(self):
        with self.sites.holding("site-loads-wait") as owner:
            asked = [
                each for each in readable_notifications(web_principal(owner)) if each["rule"] in (BEHIND, SITE.name)
            ]
            self.assertEqual(len(asked), 1)
            press = next(SITE.press(each) for each in SITE.now().values())
            half, whole = press.target["caddyfiles"].split()[0], press.target["caddyfiles"]
            sign_in(self.client, owner)
            self.client.post(press.reach[0], form_keyed({"caddyfiles": half}), secure=True)
            self.assertEqual(self.waiting(), [])
            self.pressed(press, owner)
            queued = OperationRequest.objects.filter(state=OperationRequest.State.QUEUED)
            loads = {each.input["server"]: each.input["approved"] for each in queued}
            self.assertEqual((set(loads), " ".join(sorted(loads.values()))), ({EDGE, MACHINE}, whole))

    def test_a_note_a_change_added_goes_as_it_is_undone(self):
        with self.sites.holding("site-done") as owner:
            noted = self.change(owner, note="Kept for the family")
            OperationRequest.objects.filter(pk=self.queued().pk).update(
                input={**self.queued().input, "was": {**noted, "note": ""}}
            )
            doors.settled(_LOAD, _applied(site_steps.SITE))
            self.swept(sites=[noted], files=_MOVED, holds=_MOVED)
            self.pressed(SITE.once_ended(self.site()), owner)
            self.assertEqual(self.queued().input["now"], {**noted, "note": ""})

    def test_an_approval_of_files_no_commit_ever_held_says_so(self):
        with self.sites.holding("site-waits") as owner:
            sign_in(self.client, owner)
            named = {"repository": SERVERS}
            work = waiting(SERVERS)[0].work
            work.result["status"]["changes"]["was"] = None
            work.save(update_fields=("result",))
            page = self.client.get(reverse("control_plane:caddyfiles_approve", kwargs=named), secure=True)
            self.assertContains(page, "shown in full")

    def test_a_load_writes_the_names_its_sites_lack(self):
        with self.sites.holding("site-done"):
            self.assertEqual(self.swept(files=_MOVED), [_LOAD])
            doors.settled(_LOAD, _applied(EDGE_NAME, site_steps.SITE, _HAND))
            self.assertEqual((self.waiting(), self.queued().resource.spec["domain"]), ([_NAME], _HAND))

    def test_a_name_goes_with_its_line_whichever_commit_took_that(self):
        """As one HQ removes does: never one another server's line has, or HQ is reached at."""

        loads, hand = [_LOAD], "left.example.com"
        for name, elsewhere, follows in (
            (hand, False, [_NAME_GONE]),
            (hand, True, []),
            (HQ, False, []),
        ):
            with (
                self.subTest(name=name, elsewhere=elsewhere),
                self.sites.holding("site-done"),
                self.settings(SEVERINO_SITE_HOST=HQ),
            ):
                sites = [site for site in site_servers()[EDGE].sites if site["name"] != name]
                there = resolves(site_steps.SITE, site_servers()[EDGE]).now
                ManagedResource.objects.filter(kind=_NAME[0], spec__domain=name).delete()
                declare("left-dns", _NAME[0], {"domain": name, "answer": there})
                served = [site["name"] for site in sites]
                self.assertEqual(self.swept(files=_MOVED), loads)
                doors.settled(_LOAD, _applied(EDGE_NAME, *served, name))
                OperationRequest.objects.filter(state=OperationRequest.State.QUEUED).delete()
                if elsewhere:
                    amend("caddy.route", {"connection_ref": MACHINE, "domain": name})
                gone = {**_MOVED, "sites": "d" * 40}
                self.assertEqual(self.swept(files=gone, sites=sites, holds=_MOVED), loads)
                doors.settled(_LOAD, {**_applied(EDGE_NAME, *served), "judged": gone})
                self.assertEqual(self.waiting(), follows)

    def test_a_server_behind_is_asked_again_as_its_waits_grow(self):
        """At once where either side moved or a playbook changed the machine,
        and never where it holds what git does, or refused the files that are there."""

        with self.sites.holding("site-done"):
            stood = {**site_steps.STOOD, "sites": site_steps.WITH_SITE}
            self.assertEqual(self.swept(), [])
            self.assertEqual(self.swept(holds={**stood, "caddyfile": "f" * 40}), [_LOAD])
            doors.settled(_LOAD, {"judged": stood, "refused": _REFUSED}, refused="It does not adapt.")
            self.assertEqual(self.swept(), [])
            began = timezone.now()

            def later(minutes):
                return mock.patch("django.utils.timezone.now", return_value=began + timedelta(minutes=minutes))

            with later(6):
                self.assertEqual(self.swept(), [])
                from ..site_servers import LOADABLE

                with self.assertRaises(HostRefusal):
                    require((LOADABLE,), site_servers()[EDGE])
            with later(7):
                self.assertEqual(self.swept(files=_MOVED), [_LOAD])
                doors.settled(_LOAD, {"judged": _MOVED}, refused="No route to host")
                self.assertEqual(self.swept(), [])
            with later(15):
                self.assertEqual(self.swept(), [_LOAD])
                doors.settled(_LOAD, {"judged": _MOVED}, refused="No route to host")
            with later(16):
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

    def test_a_load_that_failed_is_tried_again_as_someone_refreshes_either_side(self):
        with self.sites.holding("site-done"):
            self.assertEqual(self.swept(files=_MOVED), [_LOAD])
            for connected in (site_servers()[EDGE], *records_of(ForgejoRepositoryRecord)):
                doors.settled(_LOAD, {"judged": _MOVED}, refused="No route to host")
                self.assertEqual(self.swept(), [])
                request_controller_sweep(ControllerSweepCommand((connected.connection_ref,)))
                self.assertEqual(self.swept(), [_LOAD])

    def test_a_failure_asks_for_nothing_once_a_later_run_did_its_work(self):
        """Not while that only waits; the failed run itself stays failed. One filed in no workflow, or another's, counts."""

        def later(failed, name, **result):
            site = {"name": name, "snippet": "app", "upstream": "9000", "note": ""}
            OperationRequest.objects.create(
                action=failed.action,
                input={**failed.input, "now": site},
                state=OperationRequest.State.SUCCEEDED,
                result=result,
                idempotency_key=f"example-{name}",
                completed_at=timezone.now(),
            )

        def listed(row):
            return ref(row) in instances()

        def asks(row):
            word = get_instance(str(row.pk), principal=internal_principal("example"))["state_label"]
            return {"Done, action needed": True, "Done": False}[word]

        for seed, workflow, asking in (("site-load-refused", SITE, listed), ("site-setup-refused", HEAD, asks)):
            with self.subTest(seed=seed), self.sites.holding(seed):
                publishes = OperationRequest.objects.filter(action=OperationRequest.Action.PUBLISH)
                failed = publishes.get(state=OperationRequest.State.FAILED)
                row = WorkflowInstance.objects.filter(workflow=workflow.name).latest("opened_at")
                self.assertTrue(asking(row))
                later(failed, "waits.example.com", then={"waits": "Caddy files need approval"})
                self.assertTrue(asking(row))
                later(failed, "loads.example.com")
                self.assertFalse(asking(row))
                failed.refresh_from_db()
                self.assertEqual(standing(failed).state, "failed")

    def test_a_load_hq_asks_again_is_hqs_own_on_the_approval_it_rests_on(self):
        """One that only follows a person's press is that person's still."""

        def words(seed):
            with self.sites.holding(seed) as owner:
                failed = OperationRequest.objects.filter(
                    action=OperationRequest.Action.PUBLISH, state=OperationRequest.State.FAILED
                )
                self.assertEqual({each.requested_actor for each in failed}, {owner.username})
                who = asked_by(OperationRequest, failed)
                return [
                    who[str(each.pk)].words.replace(owner.username, "person") for each in failed.order_by("created_at")
                ]

        self.assertEqual(
            words("site-load-retried"), ["person, on the web", "HQ, retrying\N{NO-BREAK SPACE}· approved by person"]
        )
        self.assertEqual(words("site-setup-refused"), ["person, on the web"])

    def test_a_failure_hq_retried_has_one_row(self):
        """The later run's, which says why it failed and that HQ tries again."""

        with self.sites.holding("site-load-retried") as owner:
            row = WorkflowInstance.objects.filter(workflow=SITE.name).latest("opened_at")
            told = [item for item in readable_notifications(web_principal(owner)) if EDGE in item["title"]]
            self.assertEqual([(item["instance"], item["standing"]) for item in told], [(ref(row), None)])

    def test_each_server_that_never_loaded_is_asked_to(self):
        with self.sites.holding("site-done"):
            OperationRequest.objects.filter(action=OperationRequest.Action.PUBLISH).delete()
            for server in (EDGE, MACHINE):
                site_steps.holds(server, _MOVED)
            self.assertEqual(self.swept(), [_LOAD, _LOAD])

    def test_a_load_someone_canceled_is_asked_again_after_its_wait(self):
        with self.sites.holding("site-done"):
            self.assertEqual(self.swept(files=_MOVED), [_LOAD])
            end(self.queued(), OperationRequest.State.CANCELLED, {OUTCOME: ended_as(Ending.CANCELLED)})
            read_again(kind=SERVER_KIND)
            self.assertEqual(self.swept(), [])
            behind = Behind.of(site_servers()[EDGE])
            self.assertEqual(behind.reason, Reason.FAILED)
            # The controller is woken at that moment, not by the next pass on its clock.
            self.assertEqual(next_due((SERVER_KIND,)), behind.again)
            with mock.patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(minutes=6)):
                self.assertEqual(self.swept(), [_LOAD])

    def test_a_removal_its_server_never_heard_of_is_asked_again_whole(self):
        """Its line is out of git, so its name goes once the server is back."""

        with self.sites.holding("site-done") as owner:
            row = WorkflowInstance.objects.get(workflow=SITE.name, key=site_steps.SITE)
            self.pressed(SITE.once_ended(row), owner)
            doors.settled(_LOAD, {"judged": _MOVED}, refused="No route to host")
            (first,) = [each for each in OperationRequest.objects.filter(state="failed") if "now" in each.input]
            self.assertTrue(call_work(first).standing.live)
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
        with self.sites.holding("site-done"):
            for said in ({"running": False}, {"outdated": "Its receiver is older than this HQ needs"}):
                with self.subTest(said=said), self.assertRaises(HostRefusal):
                    site_steps.holds(EDGE, _MOVED, **said)
                    self.assertEqual(self.swept(), [])
                    planned(PublishCommand("new.example.com", "9000", EDGE))

    def test_two_connections_to_one_machine_are_one_server(self):
        with self.sites.holding("site-done"):
            connection("ssh", "another-login", endpoint=ProviderConnection.objects.get(connection_ref=EDGE).endpoint)
            amend("caddy.route", {"connection_ref": "another-login", "domain": site_steps.SITE})
            self.assertEqual(site_servers()[EDGE].connection_ref, EDGE)
            self.assertEqual(planned(PublishCommand(site_steps.SITE, "9000", EDGE)).was["name"], site_steps.SITE)

    def test_a_folder_named_for_no_server_is_refused_naming_the_folder_looked_for(self):
        with self.sites.holding("site-done") as owner:
            ProviderConnection.objects.filter(provider="ssh").delete()
            connection("ssh", "example-box", endpoint="192.0.2.77:22")
            with self.assertRaises(PolicyError) as refused:
                require((SERVED,), None)
            details = refused.exception.refused.details
            self.assertEqual(details["looked_for"], ["reverse-proxy/example-box"])
            self.assertIn(f"reverse-proxy/{EDGE}", details["found"])
            sign_in(self.client, owner)
            self.assertContains(
                self.client.get(reverse("control_plane:services"), secure=True), "No folder in reverse-proxy"
            )

    def test_a_name_another_text_serves_is_refused_naming_where_it_is_changed(self):
        with self.sites.holding("site-done"):
            amend("caddy.route", {"connection_ref": EDGE, "domain": _HAND})
            with self.assertRaises(HostRefusal) as refused:
                planned(PublishCommand(_HAND, "9000", EDGE))
            self.assertIn("Caddyfile", str(refused.exception.refused.details))
