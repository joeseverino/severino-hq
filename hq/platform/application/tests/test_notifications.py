"""Which notifications a person has dismissed, how Notifications groups the rest, and its page."""

from dataclasses import replace
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.content.models import ContentItem
from hq.platform.application.markup_testing import elements, select, text
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.models import AuditLog, DismissedNotification
from hq.platform.core.testing import operator
from hq_sdk.testing import plain

from ..asks import DONE, FAILED, IDLE, LIVE, QUEUED, RUNNING, Standing
from ..dashboard import finding_rows, readable_notifications
from ..decisions import decision
from ..findings.derived import finding_key
from ..findings.model import Finding, Level
from ..findings.rules import rule_for
from ..findings.steps import ByHand, Do, Why
from ..instances import Stands
from ..notifications import (
    FORGET_AFTER,
    by_doing,
    count_waiting,
    item_key,
    item_revision,
    named_rows,
    row_value,
    set_dismissed,
    whole,
    with_dismissals,
)
from ..projection import projection_scope
from ..role_choices import Role
from ..roles import assign
from ..security import cli_principal, web_principal
from ..tone import Tone

ITEM = {
    "key": "example:widgets",
    "revision": "r1",
    "source_id": "example",
    "source": "Example",
    "title": "Two widgets need a look",
    "in_family": "Two widgets need a look",
    "gist": "",
    "count": 2,
    "severity": "attention",
    "tone": "attention",
    "url": "",
    "action": "",
    "presses": [],
    "steps": [],
    "no_help_reason": "",
    "read_now": None,
    "finding": Finding(rule="example", crossed=Level(Tone.ATTENTION), claim="Example"),
    "lead": "",
    "family": "",
    "held": False,
    "instance": None,
    "consequences": [],
}
OTHER = {**ITEM, "key": "example:gadget", "title": "A gadget is stale", "count": 1}


def press(capability: str, url: str = "", **fields) -> list[dict]:
    """The presses of an item, the one that runs ``capability``."""

    link = {"name": "remedy", "label": "Do it", "effect": "remote_write", "url": url or f"/{capability}/"}
    return [{**link, "method": "POST", "capability": capability, "refusal": "", **fields}]


class AsideStateTests(TestCase):
    def setUp(self):
        self.user = operator(username="op")

    def aside(self, *items, user=None) -> list[str]:
        """The keys of ``items`` a person has dismissed."""

        return [each["key"] for each in with_dismissals(items, web_principal(user or self.user)) if each["dismissed"]]

    def waiting(self, items) -> int:
        """How many of ``items`` wait on the person, as each count of Notifications asks it."""

        return count_waiting(with_dismissals(items, web_principal(self.user)))

    def test_a_finding_is_what_it_is_about_and_news_only_once_it_is_worse_or_of_more(self):
        def finding(**fields):
            return Finding(**{"rule": "rule", "subject": "a", "crossed": Level(Tone.ATTENTION), "claim": "t", **fields})

        first = finding(claim="Expires in 5 days", gist="x", count=2)
        reworded = finding(claim="Expires in 4 days", gist="y", count=2)

        self.assertEqual(item_key("infra", finding_key(first)), item_key("infra", finding_key(reworded)))
        self.assertEqual(item_revision(first), item_revision(reworded))
        self.assertNotEqual(item_revision(first), item_revision(finding(count=3)))
        self.assertNotEqual(item_revision(first), item_revision(finding(count=2, crossed=Level(Tone.SERIOUS))))

    def test_an_item_stays_aside_for_the_person_who_set_it_until_its_revision_moves(self):
        set_dismissed(self.user, [ITEM["key"], "example:nothing"], dismissed=True, current=[ITEM, OTHER])

        # Two items, whatever each carries: ITEM stands for two things, and says so on itself.
        self.assertEqual((self.aside(ITEM, OTHER), self.waiting([ITEM, OTHER])), ([ITEM["key"]], 1))
        self.assertEqual(self.aside(ITEM, OTHER, user=operator(username="other")), [])
        self.assertEqual(self.aside({**ITEM, "revision": "r2"}), [])
        # Only an item Notifications holds is marked, and marking one leaves the others.
        set_dismissed(self.user, [OTHER["key"]], dismissed=True, current=[OTHER])
        self.assertEqual(set(DismissedNotification.objects.values_list("key", flat=True)), {ITEM["key"], OTHER["key"]})

    def test_a_dismissed_notice_stays_gone_until_what_it_tells_of_moves_then_returns_once(self):
        def told():
            """Notifications' notices as the operator sees them, and the notifications they were drawn from."""

            with projection_scope():
                notified = readable_notifications(cli_principal())
            return [item for item in with_dismissals(notified, web_principal(self.user)) if item["notice"]], notified

        ContentItem.objects.create(title="A draft", slug="a-draft")
        [item], notified = told()
        set_dismissed(self.user, [item["key"]], dismissed=True, current=notified)

        # Another word in the draft it tells of is not news.
        ContentItem.objects.filter(slug="a-draft").update(title="A draft, retitled")
        self.assertEqual([each["dismissed"] for each in told()[0]], [True])

        ContentItem.objects.create(title="A newer draft", slug="a-newer-draft")
        [item], notified = told()
        self.assertFalse(item["dismissed"])

        set_dismissed(self.user, [item["key"]], dismissed=True, current=notified)
        self.assertEqual([each["dismissed"] for each in told()[0]], [True])

    def test_a_mark_for_a_gone_item_is_forgotten_after_a_while(self):
        set_dismissed(self.user, [ITEM["key"]], dismissed=True, current=[ITEM])
        DismissedNotification.objects.update(read_at=timezone.now() - FORGET_AFTER - timedelta(days=1))

        set_dismissed(self.user, [OTHER["key"]], dismissed=True, current=[OTHER])

        self.assertEqual(list(DismissedNotification.objects.values_list("key", flat=True)), [OTHER["key"]])

    def test_an_item_raised_again_after_it_cleared_is_back_and_one_still_open_stays_dismissed(self):
        now = timezone.now()
        still_open = {**ITEM, "since": (now - timedelta(days=3)).isoformat()}
        set_dismissed(self.user, [ITEM["key"], OTHER["key"]], dismissed=True, current=[still_open, OTHER])
        DismissedNotification.objects.update(read_at=now - timedelta(days=2))

        # OTHER cleared after it was dismissed and is raised again, as it was.
        returned = {**OTHER, "since": (now - timedelta(days=1)).isoformat()}

        self.assertEqual(self.aside(still_open, returned), [ITEM["key"]])

    def test_a_held_request_waits_until_decided_and_work_that_runs_or_ended_well_waits_on_no_one(self):
        held = {**OTHER, "held": True}
        set_dismissed(self.user, [ITEM["key"], held["key"]], dismissed=True, current=[ITEM, held])
        self.assertEqual((self.aside(ITEM, held), self.waiting([ITEM, held])), ([ITEM["key"]], 1))

        def work(state, **fields):
            return Finding("example", state, f"Work {state}", Level(Tone.ATTENTION), "", **fields)

        stands = {
            finding_key(work(state)): Stands(
                standing=Standing(state), under_way=Standing(state) if state in LIVE else None
            )
            for state in (QUEUED, RUNNING, DONE, FAILED, IDLE)
        }
        following = list(finding_rows("example", "Example", (work(QUEUED), work(RUNNING), work(DONE)), stands))
        asks = (work(FAILED), work(IDLE, held=True), Finding("example", "x", "Example", Level(Tone.ATTENTION), ""))

        self.assertEqual(self.waiting(following), 0)
        self.assertEqual(self.waiting(finding_rows("example", "Example", asks, stands)), 3)


class GroupTests(SimpleTestCase):
    def test_the_queue_is_grouped_by_what_each_asks_the_urgent_first(self):
        def item(name, **fields):
            return {**ITEM, "key": f"example:{name}", **fields}

        approve, run = "tailnet.routes.approve", "example.thing.restart"
        groups = by_doing(
            [
                item("yours"),
                # A rule may declare its remedy yours while each of its items carries
                # a press to approve: what an item asks is read from the item.
                item("approve", presses=press(approve)),
                item("waiting", presses=press(run), under_way={"state": "running"}),
                item("refused", presses=press(approve, refusal="Its checks are not passing.")),
                # Refused only until what HQ watches ends (its checks running), it waits.
                item("checking", presses=press(approve, refusal="Its checks are running.", settles=True)),
                item("run", presses=press(run)),
                item("urgent", severity="serious"),
                # One that settles on its own at a time, with a press to call it off, waits too.
                item("scheduled", presses=press(run), until="2026-12-18T08:00:00+00:00"),
                item("held", held=True),
                item("ended", standing={"state": "done", "tone": "good"}),
            ]
        )

        self.assertEqual(
            [(group["label"], [each["key"].partition(":")[2] for each in group["items"]]) for group in groups],
            [
                ("Urgent", ["urgent"]),
                ("HQ can do", ["run"]),
                ("To approve", ["approve", "held"]),
                ("For you to do", ["yours", "refused"]),
                ("Waiting", ["waiting", "checking", "scheduled"]),
                ("Done", ["ended"]),
            ],
        )

    def test_a_family_whose_items_each_press_one_command_offers_one_press_counting_those_it_runs(self):
        def item(name, refusal="", capability="example.thing.restart"):
            asked = press(capability, f"/updates/{name}/approve/", refusal=refusal, recommended=True)
            return {**ITEM, "key": f"example:{name}", "family": "Updates", "presses": asked}

        # A refused press is its own row's, and not one the family's runs; an approval is decided on a row of its own.
        decided = item("d", capability="tailnet.routes.approve")
        (group,) = whole([item("a"), item("b"), item("c", refusal="Its checks are not passing."), decided])
        (entry, alone) = group["entries"]
        (lead,) = entry["lead"]
        self.assertEqual((alone["folded"], alone["items"]), (False, [decided]))

        self.assertEqual((lead.label, lead.method), ("Do it 2", "POST"))
        self.assertEqual(parse_qs(urlsplit(lead.url).query), {"press": ["/updates/a/approve/", "/updates/b/approve/"]})

    def test_a_family_named_as_its_items_claim_lists_what_each_is_about(self):
        rule = rule_for("tailnet-device-unapproved")
        items = (
            Finding(
                rule=rule.name,
                part=name,
                part_label=name,
                crossed=rule.levels[0],
                claim=rule.title,
                steps=(Do("Enable analytics.", label="Enable analytics"),),
            )
            for name in ("example.org", "2 services")
        )

        (group,) = whole(list(finding_rows("example", "Example", items, {})))
        (entry,) = group["entries"]

        # Under a heading that says the claim, a row says it no more.
        self.assertEqual([item["title"] for item in entry["items"]], ["example.org", "2 services"])

    def test_a_row_says_each_fact_once(self):
        def said(label, detail, *facts):
            told = [{"label": name, "value": value, "code": False, "url": ""} for name, value in facts]
            shown = decision({**ITEM, "title": label, "gist": detail, "evidence": told})["facts"]
            return [(each["label"], [value["text"] for value in each["values"]]) for each in shown]

        self.assertEqual(
            said(
                "Update app",
                "v1.2.0 to v1.2.1. Checks failed at Gates.",
                ("Pin", "v1.2.0 to v1.2.1"),
                ("Checks", "Failed at Gates."),
                ("Checks", "compose.yaml: no such image"),
                # A figure alone is never taken as one its title counts.
                ("Failing", "1"),
            ),
            [("Checks", ["compose.yaml: no such image"]), ("Failing", ["1"])],
        )
        self.assertEqual(
            said(
                "The filesystem at / is nearly full",
                "56 MB free of 29.0 GB.",
                # The share in parentheses says the same two measures again.
                ("Free on /", "56 MB of 29.0 GB (0.2%)"),
                ("Free on /data", "3 GB of 29.0 GB (10%)"),
            ),
            [("Free on /data", ["3 GB of 29.0 GB (10%)"])],
        )


class PageTests(TestCase):
    def setUp(self):
        self.user = operator(self.client, "op")
        # The page and the header's count both read Notifications through it.
        self.notify([ITEM, OTHER])

    def notify(self, items) -> None:
        self.enterContext(mock.patch("hq.platform.application.dashboard.composed_notifications", return_value=items))

    def page(self, **query):
        return self.client.get(reverse("notifications"), query)

    def shown(self, page, part="doing"):
        view = page.context["view"]
        doing, told = view.waiting
        parts = {"doing": doing, "told": told, "dismissed": [item for item in view.notified[1] if item["dismissed"]]}
        return [item["title"] for item in parts[part]]

    def aside(self, *keys, **headers):
        return self.client.post(reverse("notifications_dismiss"), form_keyed({"key": list(keys)}), headers=headers)

    def bring_back(self, *keys):
        return self.client.post(reverse("notifications_restore"), form_keyed({"key": list(keys)}))

    def test_a_row_is_dismissed_and_restored_by_its_own_button_and_every_count_follows(self):
        self.assertTrue(select(self.page(), "formaction", reverse("notifications_dismiss")))
        self.aside(row_value(ITEM))

        page = self.page()
        self.assertEqual((self.shown(page), self.shown(page, "dismissed")), ([OTHER["title"]], [ITEM["title"]]))
        self.assertTrue(select(page, "formaction", reverse("notifications_restore")))
        # A dismissed item is not one the filters hid, so nothing is counted as hidden.
        self.assertNotContains(page, "data-filter-bar-shown")
        dashboard = self.client.get(reverse("dashboard"))
        for counted in (page, dashboard, self.client.get(reverse("notification_count"))):
            self.assertEqual(counted.context["notification_count"], 1)
        # One item waits, whatever number it carries.
        self.assertIn("1 notification", plain(dashboard.content))

        # Bringing back names what it brings back, and restores no row it does not name.
        self.bring_back()
        self.assertEqual(self.shown(self.page()), [OTHER["title"]])
        self.bring_back(row_value(ITEM))
        self.assertEqual(len(self.shown(self.page())), 2)

    def test_the_log_names_what_was_dismissed_and_what_was_restored(self):
        def logged():
            row = AuditLog.objects.filter(object_type="Notifications").latest("pk")
            return row.message, row.metadata.get("titles")

        self.page()
        self.aside(row_value(ITEM))
        self.assertEqual(logged(), (f"Dismissed: {ITEM['title']}", None))
        self.bring_back(row_value(ITEM))
        self.assertEqual(logged(), (f"Restored: {ITEM['title']}", None))
        self.aside(row_value(ITEM), row_value(OTHER))
        self.assertEqual(logged(), ("Dismissed 2 notifications", [ITEM["title"], OTHER["title"]]))

        # Never drawn for this reader, it is named by the rule its key names.
        self.bring_back("r1 example:finding:timer-stalled:machine:example-host")
        self.assertEqual(logged(), (f"Restored: {rule_for('timer-stalled').title}", None))

    def test_a_rows_address_says_what_raised_it_and_nothing_of_an_item_its_reader_may_not_be_told_of(self):
        gated = replace(OTHER["finding"], read_capabilities=("example.not_held",))
        self.notify([ITEM, {**OTHER, "finding": gated}])

        (address,) = [row.attrs["data-origin"] for row in elements(self.page(), "tr") if row.attrs.get("data-origin")]

        self.assertIn(ITEM["key"], text(self.client.get(address)))
        refused = self.client.get(reverse("notification_origin"), {"key": OTHER["key"]})
        self.assertEqual(refused.status_code, 404)

    def test_a_command_run_by_hand_is_copied_by_its_rows_one_control_never_pressed_in_its_words(self):
        run = ByHand.on("example-host", "Restart", "systemctl restart example.service", Why.NOT_GRANTED)
        finding = Finding(rule="", crossed=Level(Tone.SERIOUS), claim="example.service failed", steps=run)
        self.notify(finding_rows("x", "X", (finding,), {}))
        page = self.page()

        (copy,) = [button for button in elements(page, "button") if button.attrs.get("data-copy")]
        self.assertIn("systemctl restart example.service", copy.attrs["data-copy"])
        # No control says the step's words: it would press what it only copies.
        self.assertNotIn("Restart", [each.text.strip() for each in (*elements(page, "button"), *elements(page, "a"))])

        # One who does not operate the machine is told of it, with no press.
        assign(self.user, Role.VIEWER)
        page = self.page()
        self.assertIn("example.service failed", text(page))
        self.assertFalse([button for button in elements(page, "button") if button.attrs.get("data-copy")])

    def test_what_a_person_decides_offers_no_dismiss(self):
        held, begun = {**OTHER, "held": True}, {**OTHER, "key": "example:begun", "decided": True}
        self.notify([ITEM, held, begun])

        offered = [button.attrs["value"] for button in select(self.page(), "formaction") if "value" in button.attrs]

        self.assertEqual([row_value(each) in offered for each in (ITEM, held, begun)], [True, False, False])
        self.assertNotIn("Dismiss all", [each.text.strip() for each in elements(self.page(q="gadget"), "button")])

    def test_one_row_is_dismissed_without_composing_the_queue(self):
        with mock.patch(
            "hq.platform.application.dashboard.composed_notifications", side_effect=AssertionError("composed")
        ):
            reply = self.aside(row_value(ITEM), **{"x-requested-with": "XMLHttpRequest"})

        self.assertEqual(reply.status_code, 204)
        self.assertEqual(self.shown(self.page()), [OTHER["title"]])

    def test_a_row_dismissed_at_an_old_revision_or_malformed_hides_nothing(self):
        self.aside(f"old0 {ITEM['key']}")

        self.assertEqual(len(self.shown(self.page())), 2)
        self.assertEqual(named_rows(["", "nospace", " key", "bad!rev key", "x" * 17 + " key", "r1 " + "k" * 201]), {})
        self.assertEqual(named_rows(["r1 example:a b"]), {"example:a b": "r1"})

    def test_dismissing_a_family_or_all_the_filters_show_leaves_the_rest(self):
        family = [
            {**ITEM, "key": f"example:advisory:{n}", "title": f"Advisory {n}", "family": "Advisories"} for n in range(3)
        ]
        self.notify([*family, ITEM, OTHER])
        page = self.page()
        (group,) = page.context["view"].groups
        # Only a named family folds.
        self.assertEqual(
            [(entry["family"], entry["folded"], len(entry["items"])) for entry in group["entries"]],
            [("Advisories", True, 3), ("", False, 1), ("", False, 1)],
        )

        self.client.post(
            f"{page.context['view'].dismiss_all('doing').url}&family={group['entries'][0]['id']}", form_keyed()
        )
        self.assertEqual(self.shown(self.page()), [ITEM["title"], OTHER["title"]])

        self.client.post(self.page(q="gadget").context["view"].dismiss_all("doing").url, form_keyed())
        self.assertEqual(self.shown(self.page()), [ITEM["title"]])
        self.assertContains(self.page(q="gadget"), "data-empty-state")

    def test_a_notice_is_kept_apart_from_what_needs_doing_and_out_of_that_count(self):
        told = {**ITEM, "key": "example:run", "title": "A run drifted", "notice": True}
        self.notify([ITEM, told])
        page = self.page()

        self.assertEqual((self.shown(page), self.shown(page, "told")), ([ITEM["title"]], [told["title"]]))
        self.assertEqual(page.context["notification_count"], 1)
        dashboard = plain(self.client.get(reverse("dashboard")).content)
        self.assertIn("1 notification", dashboard)
        self.assertNotIn(told["title"], dashboard)

        # Dismissing the notices leaves what needs doing where it was.
        self.client.post(page.context["view"].dismiss_all("told").url, form_keyed())
        page = self.page()
        self.assertEqual((self.shown(page), self.shown(page, "dismissed")), ([ITEM["title"]], [told["title"]]))
