"""Which action items a person has set aside, and the queue under its domains."""

from dataclasses import replace
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.content.models import ContentItem
from hq.platform.application.markup_testing import elements, select
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.models import ActionItemRead, AuditLog
from hq.platform.core.testing import operator
from hq_sdk.testing import plain

from ..action_items import (
    FORGET_AFTER,
    RESTORE,
    SET_ASIDE,
    item_key,
    item_revision,
    named_rows,
    row_value,
    set_aside,
    waiting_count,
    with_aside_state,
)
from ..action_links import read_link
from ..dashboard import finding_rows, readable_queue
from ..decisions import decision
from ..findings.derived import finding_key
from ..findings.model import Finding
from ..findings.steps import Do
from ..projection import projection_scope
from ..security import Capability, Principal, cli_principal

ITEM = {
    "key": "example:widgets",
    "revision": "r1",
    "source_id": "example",
    "source": "Example",
    "label": "Two widgets need a look",
    "in_family": "Two widgets need a look",
    "detail": "",
    "count": 2,
    "status": "attention",
    "url": "",
    "action": "",
    "steps": [],
    "no_help_reason": "",
    "read_now": None,
}
OTHER = {**ITEM, "key": "example:gadget", "label": "A gadget is stale", "count": 1}


class IdentityTests(TestCase):
    def finding(self, **fields):
        return Finding(
            **{
                "rule": "rule",
                "subject": "a",
                "severity": "attention",
                "claim": "t",
                "gist": "Example.",
                **fields,
            }
        )

    def test_an_item_is_what_it_is_about_not_what_it_says(self):
        first = self.finding(claim="Expires in 5 days", gist="x")
        later = self.finding(claim="Expires in 4 days", gist="y")

        self.assertEqual(item_key("infra", finding_key(first)), item_key("infra", finding_key(later)))
        self.assertEqual(item_revision(first), item_revision(later))

    def test_getting_worse_or_growing_is_a_new_revision(self):
        base = self.finding(count=2)

        self.assertNotEqual(item_revision(base), item_revision(self.finding(count=3)))
        self.assertNotEqual(item_revision(base), item_revision(self.finding(count=2, severity="serious")))


class NoticeTests(TestCase):
    """A notice is told once per occurrence: dismissed, it stays gone until what it tells of moves."""

    def setUp(self):
        self.user = operator(username="op")

    def told(self):
        """The queue's notices as the operator sees them, and the queue they were drawn from."""

        with projection_scope():
            queue = readable_queue(cli_principal())
        return [item for item in with_aside_state(queue, self.user) if item["notice"]], queue

    def test_a_dismissed_notice_stays_gone_until_what_it_tells_of_moves_then_returns_once(self):
        ContentItem.objects.create(title="A draft", slug="a-draft")
        [item], queue = self.told()
        set_aside(self.user, [item["key"]], aside=True, current=queue)

        # Another word in the draft it tells of is not news.
        ContentItem.objects.filter(slug="a-draft").update(title="A draft, retitled")
        self.assertEqual([each["aside"] for each in self.told()[0]], [True])

        ContentItem.objects.create(title="A newer draft", slug="a-newer-draft")
        [item], queue = self.told()
        self.assertFalse(item["aside"])

        set_aside(self.user, [item["key"]], aside=True, current=queue)
        self.assertEqual([each["aside"] for each in self.told()[0]], [True])


class AsideStateTests(TestCase):
    def setUp(self):
        self.user = operator(username="op")
        self.someone = operator(username="other")

    def test_read_items_leave_the_count_for_that_person_only(self):
        set_aside(self.user, [ITEM["key"]], aside=True, current=[ITEM, OTHER])

        self.assertEqual(waiting_count([ITEM, OTHER], self.user), 1)
        # Two items, whatever each carries: ITEM stands for two things, and
        # says so on itself.
        self.assertEqual(waiting_count([ITEM, OTHER], self.someone), 2)

    def test_a_reworded_item_stays_read_and_a_new_revision_does_not(self):
        set_aside(self.user, [ITEM["key"]], aside=True, current=[ITEM])

        reworded = {**ITEM, "label": "Two widgets still need a look", "detail": "changed"}
        revised = {**ITEM, "revision": "r2"}

        self.assertTrue(with_aside_state([reworded], self.user)[0]["aside"])
        self.assertFalse(with_aside_state([revised], self.user)[0]["aside"])

    def test_only_current_items_are_marked_and_marking_one_leaves_the_others(self):
        set_aside(self.user, [ITEM["key"], "example:nothing"], aside=True, current=[ITEM, OTHER])
        set_aside(self.user, [OTHER["key"]], aside=True, current=[OTHER])

        self.assertEqual(
            sorted(ActionItemRead.objects.values_list("key", flat=True)),
            sorted([ITEM["key"], OTHER["key"]]),
        )

    def test_a_mark_for_a_gone_item_is_forgotten_after_a_while(self):
        set_aside(self.user, [ITEM["key"]], aside=True, current=[ITEM])
        ActionItemRead.objects.update(read_at=timezone.now() - FORGET_AFTER - timedelta(days=1))

        set_aside(self.user, [OTHER["key"]], aside=True, current=[OTHER])

        self.assertEqual(list(ActionItemRead.objects.values_list("key", flat=True)), [OTHER["key"]])

    def test_a_held_request_is_never_set_aside_and_anything_else_is(self):
        held = {**OTHER, "held": True}

        set_aside(self.user, [ITEM["key"], held["key"]], aside=True, current=[ITEM, held])

        # Decided by its Approve or Reject, it waits until then: a mark,
        # however it was made, does not hide it.
        self.assertEqual(
            [item["key"] for item in with_aside_state([ITEM, held], self.user) if not item["aside"]], [held["key"]]
        )
        self.assertEqual(waiting_count([ITEM, held], self.user), 1)

    def test_work_that_waits_its_turn_runs_or_ended_well_is_counted_nowhere(self):
        from ..asks import DONE, FAILED, IDLE, LIVE, QUEUED, RUNNING, Standing

        def work(state, **fields):
            under_way = Standing(state) if state in LIVE else None
            return Finding(
                "example",
                state,
                f"Work {state}",
                "attention",
                "",
                standing=Standing(state),
                under_way=under_way,
                **fields,
            )

        following = list(finding_rows("example", "Example", (work(QUEUED), work(RUNNING), work(DONE))))
        asks = (work(FAILED), work(IDLE, held=True), Finding("example", "x", "Example", "attention", ""))
        waiting = list(finding_rows("example", "Example", asks))

        self.assertEqual(waiting_count(following, self.user), 0)
        self.assertEqual(waiting_count([*following, *waiting], self.user), 3)

    def test_an_item_raised_again_after_it_cleared_is_back_and_one_still_open_stays_dismissed(self):
        now = timezone.now()
        still_open = {**ITEM, "since": (now - timedelta(days=3)).isoformat()}
        set_aside(self.user, [ITEM["key"], OTHER["key"]], aside=True, current=[still_open, OTHER])
        ActionItemRead.objects.update(read_at=now - timedelta(days=2))

        # OTHER cleared after it was dismissed and is raised again, as it was.
        returned = {**OTHER, "since": (now - timedelta(days=1)).isoformat()}

        self.assertEqual(
            [(item["key"], item["aside"]) for item in with_aside_state([still_open, returned], self.user)],
            [(ITEM["key"], True), (OTHER["key"], False)],
        )

    def test_bringing_back_undoes_setting_aside(self):
        set_aside(self.user, [ITEM["key"]], aside=True, current=[ITEM])
        set_aside(self.user, [ITEM["key"]], aside=False, current=[ITEM])

        self.assertEqual(waiting_count([ITEM], self.user), 1)

    def test_the_queue_is_grouped_by_what_each_asks_the_urgent_first(self):
        from ..action_items import by_doing

        def press(capability, refusal="", *, settles=False):
            link = {"name": "remedy", "label": "Do it", "effect": "remote_write", "url": f"/{capability}/"}
            asked = {"method": "POST", "capability": capability, "refusal": refusal, "settles": settles}
            return [{"kind": "press", "link": {**link, **asked}}]

        def item(name, **fields):
            return {**ITEM, "key": f"example:{name}", **fields}

        # A rule may declare its remedy yours while each of its items carries
        # a press to approve: what an item asks is read from the item.
        approve = item("approve", steps=press("example.update.approve"))
        held = item("held", held=True)
        run = item("run", steps=press("example.thing.restart"))
        refused = item("refused", steps=press("example.update.approve", refusal="Its checks are not passing."))
        # Refused only until what HQ watches ends (its checks running), it waits.
        checking = item("checking", steps=press("example.update.approve", "Its checks are running.", settles=True))
        yours = item("yours")
        waiting = item("waiting", steps=press("example.thing.restart"), under_way={"state": "running"})
        # One that settles on its own at a time, with a press to call it off, waits too.
        scheduled = item("scheduled", steps=press("example.thing.cancel"), until="2026-12-18T08:00:00+00:00")
        urgent = item("urgent", status="serious")

        groups = by_doing([yours, approve, waiting, refused, checking, run, urgent, scheduled, held])

        self.assertEqual(
            [(group["label"], [each["key"].partition(":")[2] for each in group["items"]]) for group in groups],
            [
                ("Urgent", ["urgent"]),
                ("Run", ["run"]),
                ("Approve", ["approve", "held"]),
                ("Yours", ["yours", "refused"]),
                ("Waiting", ["waiting", "checking", "scheduled"]),
            ],
        )

    def test_only_a_named_family_folds(self):
        from ..action_items import whole

        # Items that share no family each stand on their own row, whatever
        # else they share; a fold is drawn under its family's name.
        twin = {**ITEM, "label": "Another widget"}
        named = [{**ITEM, "key": f"example:{n}", "family": "Widgets"} for n in range(2)]

        (group,) = whole([ITEM, twin, *named])

        self.assertEqual(
            [(entry["folded"], entry["family"], len(entry["items"])) for entry in group["entries"]],
            [(False, "", 1), (False, "", 1), (True, "Widgets", 2)],
        )

    def test_a_family_whose_items_each_press_one_command_offers_one_press_counting_those_it_runs(self):
        from ..action_items import whole

        def item(name, refusal=""):
            link = {
                "name": "remedy",
                "label": "Approve",
                "effect": "remote_write",
                "url": f"/updates/{name}/approve/",
                "method": "POST",
                "capability": "example.update.approve",
                "refusal": refusal,
                "recommended": True,
            }
            return {**ITEM, "key": f"example:{name}", "family": "Updates", "steps": [{"kind": "press", "link": link}]}

        # A refused press is its own row's, and not one the family's runs.
        (group,) = whole([item("a"), item("b"), item("c", refusal="Its checks are not passing.")])
        (entry,) = group["entries"]
        (press,) = entry["lead"]

        self.assertEqual(press.label, "Approve 2")
        self.assertEqual(press.method, "POST")
        self.assertEqual(parse_qs(urlsplit(press.url).query), {"press": ["/updates/a/approve/", "/updates/b/approve/"]})

    def test_a_family_named_as_its_items_claim_lists_what_each_is_about(self):
        from ..action_items import whole

        # Under a heading that says the claim, a row says it no more.
        items = finding_rows(
            "example",
            "Example",
            (
                Finding(
                    rule="",
                    subject="",
                    part=name,
                    part_label=name,
                    severity="attention",
                    claim="No visitor counts",
                    family="No visitor counts",
                    steps=(Do("Turn on analytics.", label="Turn on analytics"),),
                )
                for name in ("example.org", "2 services")
            ),
        )

        (group,) = whole(list(items))
        (entry,) = group["entries"]

        self.assertEqual([item["label"] for item in entry["items"]], ["example.org", "2 services"])
        self.assertEqual(entry["summary"], "example.org, and 1 more")


class RowTests(TestCase):
    def test_a_row_says_each_fact_once(self):
        def fact(label, value):
            return {"label": label, "value": value, "code": False, "url": ""}

        item = {
            **ITEM,
            "label": "app: Update available, v1.2.0 to v1.2.1",
            "detail": "Checks failed at Gates.",
            "facts": [
                fact("Pin", "v1.2.0 to v1.2.1"),
                fact("Checks", "Failed at Gates."),
                fact("Checks", "compose.yaml: no such image"),
                # A figure alone is never taken as one its title counts.
                fact("Failing", "1"),
            ],
        }

        said = decision(item)["facts"]

        self.assertEqual(
            [(each["label"], [value["text"] for value in each["values"]]) for each in said],
            [("Checks", ["compose.yaml: no such image"]), ("Failing", ["1"])],
        )

    def test_a_fact_of_measures_its_line_gives_is_left_to_the_line(self):
        def fact(label, value):
            return {"label": label, "value": value, "code": False, "url": ""}

        item = {
            **ITEM,
            "label": "example-host: The filesystem at / is nearly full",
            "detail": "56 MB free of 29.0 GB.",
            "facts": [
                # The share in parentheses says the same two measures again.
                fact("Free on /", "56 MB of 29.0 GB (0.2%)"),
                fact("Free on /data", "3 GB of 29.0 GB (10%)"),
            ],
        }

        said = decision(item)["facts"]

        self.assertEqual([each["label"] for each in said], ["Free on /data"])

    def test_a_row_whose_title_opens_its_subject_leaves_that_pages_links_to_it(self):
        own = read_link("open", "Open run", "/runs/1/")
        host = read_link("open", "Open example-host", "/machines/example-host/")
        finding = Finding(
            rule="",
            subject="",
            severity="attention",
            claim="Restart pending",
            gist="Since Monday.",
            offers=(own, read_link("its-kind", "Open machines", "/machines/"), host),
            investigations=(read_link("topology", "Map neighborhood", "/topology/?focus=machine:example-host"),),
            subject_reads=(host,),
        )

        subject = read_link("subject", "example-host", "/machines/example-host/")
        (linked,) = finding_rows("example", "Example", (replace(finding, subject_link=subject),))
        (alone,) = finding_rows("example", "Example", (finding,))

        self.assertEqual([link["label"] for link in linked["links"]], ["Open run"])
        self.assertEqual(
            [link["label"] for link in alone["links"]],
            ["Map neighborhood", "Open run", "Open machines", "Open example-host"],
        )

    def test_a_step_done_elsewhere_is_never_the_words_of_a_link(self):
        # No page of its own: its rule's list of findings is not where it is done.
        finding = Finding(
            rule="certificate-expiring",
            subject="",
            severity="attention",
            claim="Expires soon",
            steps=(Do("Renew it at its provider.", label="Renew certificate"),),
        )

        (item,) = finding_rows("example", "Example", (finding,))

        self.assertEqual(decision(item)["actions"], [])
        self.assertEqual([step["text"] for step in decision(item)["steps"]], ["Renew it at its provider."])

    def test_a_row_with_a_press_opens_its_pages_below_it(self):
        press = {"name": "remedy", "label": "Restart", "effect": "remote_write", "url": "/restart/", "method": "POST"}
        item = {
            **ITEM,
            "action": "Open widgets",
            "url": "/widgets/",
            "steps": [{"kind": "press", "link": {**press, "capability": "example.widget.restart"}}],
        }

        decided = decision(item)

        self.assertEqual([action.label for action in decided["actions"]], ["Restart"])
        self.assertIn("/widgets/", [link.url for link in decided["links"]])


class PageTests(TestCase):
    def setUp(self):
        self.user = operator(self.client, "op")
        # The page and the header's count both read the queue through it.
        patcher = mock.patch("hq.platform.application.dashboard.work_queue", return_value=[ITEM, OTHER])
        patcher.start()
        self.addCleanup(patcher.stop)

    def shown(self, page, name="action_groups"):
        return [item["label"] for group in page.context[name] for item in group["items"]]

    def test_setting_one_aside_moves_it_below_and_lowers_the_count(self):
        self.client.post(reverse("action_items_set_aside"), form_keyed({"key": row_value(ITEM)}))

        page = self.client.get(reverse("action_items"))

        self.assertEqual(self.shown(page), [OTHER["label"]])
        self.assertEqual(self.shown(page, "aside_groups"), [ITEM["label"]])
        self.assertEqual(page.context["profile_action_count"], 1)
        self.assertEqual(self.client.get(reverse("action_item_count")).context["profile_action_count"], 1)
        # A dismissed item is not one the filters hid, so nothing is counted as hidden.
        self.assertNotContains(page, "data-filter-bar-shown")

    def test_a_command_run_by_hand_is_copied_by_its_rows_one_control_never_pressed_in_its_words(self):
        from ..findings.steps import ByHand, Why

        finding = Finding(
            rule="",
            subject="",
            severity="serious",
            claim="example.service failed",
            fixes=ByHand.on("example-host", "Restart", "systemctl restart example.service", Why.NOT_GRANTED),
        )
        with mock.patch(
            "hq.platform.application.dashboard.work_queue", return_value=finding_rows("x", "X", (finding,))
        ):
            page = self.client.get(reverse("action_items"))

        (copy,) = [button for button in elements(page, "button") if button.attrs.get("data-copy")]
        (box,) = select(page, "id", copy.attrs["data-copy"])
        self.assertEqual(copy.text.strip(), "Copy command")
        self.assertIn("systemctl restart example.service", box.text)
        # No control says the step's words: it would press what it only copies.
        self.assertNotIn("Restart", [each.text.strip() for each in (*elements(page, "button"), *elements(page, "a"))])

    def test_a_filter_with_one_choice_is_not_offered(self):
        # Both items come from one area, so narrowing to it would narrow nothing.
        page = self.client.get(reverse("action_items"))

        self.assertEqual([element.attrs["name"] for element in elements(page, "select")], ["status"])

    def test_the_dashboard_counts_what_waits_and_items_not_the_numbers_they_carry(self):
        # ITEM stands for two widgets and still waits: one thing needs you.
        self.client.post(reverse("action_items_set_aside"), form_keyed({"key": row_value(OTHER)}))

        with mock.patch("hq.platform.application.dashboard.work_queue", return_value=[ITEM, OTHER]):
            page = self.client.get(reverse("dashboard"))

        expected = self.client.get(reverse("action_item_count")).context["profile_action_count"]
        self.assertEqual(expected, 1)
        self.assertEqual(page.context["action_queue_count"], expected)
        self.assertEqual(page.context["profile_action_count"], expected)
        self.assertIn("1 thing needs you", plain(page.content))

    def test_a_row_button_posts_its_key_to_a_route_that_names_the_state(self):
        page = self.client.get(reverse("action_items"))
        self.assertContains(page, f'formaction="{reverse("action_items_set_aside")}"')

        self.client.post(reverse("action_items_set_aside"), form_keyed({"key": row_value(ITEM)}))
        self.assertEqual(waiting_count([ITEM, OTHER], self.user), 1)
        self.assertContains(
            self.client.get(reverse("action_items")), f'formaction="{reverse("action_items_bring_back")}"'
        )

        self.client.post(reverse("action_items_bring_back"), form_keyed({"key": row_value(ITEM)}))
        self.assertEqual(waiting_count([ITEM, OTHER], self.user), 2)

    def test_a_held_requests_row_offers_no_dismiss_and_any_other_row_does(self):
        held = {**OTHER, "held": True}
        with mock.patch("hq.platform.application.dashboard.work_queue", return_value=[ITEM, held]):
            page = self.client.get(reverse("action_items"))

        dismissed = [
            button.attrs.get("value") for button in select(page, "formaction", reverse("action_items_set_aside"))
        ]
        self.assertIn(row_value(ITEM), dismissed)
        self.assertNotIn(row_value(held), dismissed)

    def test_one_row_is_dismissed_without_composing_the_queue(self):
        with mock.patch("hq.platform.application.dashboard.work_queue", side_effect=AssertionError("composed")):
            reply = self.client.post(
                reverse("action_items_set_aside"),
                form_keyed({"key": row_value(ITEM)}),
                headers={"x-requested-with": "XMLHttpRequest"},
            )
            self.assertEqual(reply.status_code, 204)
            self.client.post(reverse("action_items_bring_back"), form_keyed({"key": row_value(ITEM)}))
            self.client.post(reverse("action_items_set_aside"), form_keyed({"key": row_value(OTHER)}))

        self.assertEqual(
            [item["key"] for item in with_aside_state([ITEM, OTHER], self.user) if item["aside"]],
            [OTHER["key"]],
        )

    def test_a_row_dismissed_at_an_old_revision_does_not_hide_the_item(self):
        self.client.post(reverse("action_items_set_aside"), form_keyed({"key": f"old0 {ITEM['key']}"}))

        self.assertEqual(waiting_count([ITEM, OTHER], self.user), 2)

    def test_a_malformed_row_names_nothing(self):
        self.assertEqual(named_rows(["", "nospace", " key", "bad!rev key", "x" * 17 + " key", "r1 " + "k" * 201]), {})
        self.assertEqual(named_rows(["r1 example:a b"]), {"example:a b": "r1"})

    def test_a_family_folds_and_can_be_dismissed_whole(self):
        family = [
            {
                **ITEM,
                "key": f"example:advisory:{n}",
                "label": f"Image {n} has advisories",
                "in_family": f"Image {n} has advisories",
                "family": "Image advisories",
            }
            for n in range(3)
        ]
        with (
            mock.patch("hq.platform.application.dashboard.work_queue", return_value=[*family, OTHER]),
        ):
            page = self.client.get(reverse("action_items"))
            (group,) = page.context["action_groups"]
            self.assertEqual(
                [(entry["family"], entry["folded"], len(entry["items"])) for entry in group["entries"]],
                [("Image advisories", True, 3), ("", False, 1)],
            )
            self.assertContains(page, "data-queue-family", count=1)

            self.client.post(f"{page.context['dismiss_all'].url}&family={group['entries'][0]['id']}", form_keyed())
            page = self.client.get(reverse("action_items"))

        self.assertEqual(self.shown(page), [OTHER["label"]])
        self.assertEqual(len(page.context["action_aside"]), 3)

    def test_restoring_names_what_it_restores(self):
        self.client.post(reverse("action_items_set_aside"), form_keyed({"key": [row_value(ITEM), row_value(OTHER)]}))

        self.client.post(reverse("action_items_bring_back"), form_keyed())

        self.assertEqual(waiting_count([ITEM, OTHER], self.user), 0)

    def test_setting_all_aside_means_all_the_filters_show(self):
        page = self.client.get(reverse("action_items"), {"q": "gadget"})
        self.assertFalse(page.context["page"].actions)
        url = urlsplit(page.context["dismiss_all"].url)
        self.assertEqual(url.path, reverse("action_items_set_aside"))
        self.assertEqual(parse_qs(url.query)["q"], ["gadget"])

        self.client.post(page.context["dismiss_all"].url, form_keyed())

        self.assertEqual(self.shown(self.client.get(reverse("action_items"))), [ITEM["label"]])
        filtered = self.client.get(reverse("action_items"), {"q": "gadget"})
        self.assertEqual(self.shown(filtered), [])
        self.assertContains(filtered, "data-empty-state")

    def test_a_notice_is_kept_apart_from_what_needs_doing_and_out_of_that_count(self):
        told = {**ITEM, "key": "example:run", "label": "A run drifted", "notice": True}
        with (
            mock.patch("hq.platform.application.dashboard.work_queue", return_value=[ITEM, told]),
        ):
            page = self.client.get(reverse("action_items"))
            self.assertEqual(self.shown(page), [ITEM["label"]])
            self.assertEqual(self.shown(page, "notice_groups"), [told["label"]])
            # The header counts only what needs doing; dismissing the notices
            # leaves it where it was.
            self.assertEqual(page.context["profile_action_count"], 1)
            self.client.post(page.context["dismiss_notices"].url, form_keyed())
            page = self.client.get(reverse("action_items"))
            self.assertEqual(self.shown(page), [ITEM["label"]])
            self.assertEqual(page.context["action_told"], [])
            self.assertEqual(self.shown(page, "aside_groups"), [told["label"]])
            self.client.post(reverse("action_items_bring_back"), form_keyed({"key": row_value(told)}))

        with mock.patch("hq.platform.application.dashboard.work_queue", return_value=[ITEM, told]):
            dashboard = self.client.get(reverse("dashboard"))
        self.assertIn("1 thing needs you", plain(dashboard.content))
        self.assertIn("1 notice", plain(dashboard.content))

    def test_what_needs_doing_is_one_section(self):
        page = self.client.get(reverse("action_items"))

        self.assertEqual(len(select(page, "data-queue")), 1)


class RouteTests(TestCase):
    def test_no_route_marks_one_item_read(self):
        from django.urls import NoReverseMatch

        with self.assertRaises(NoReverseMatch):
            reverse("action_items_mark_read")


class ActivityActorTests(TestCase):
    def test_an_agent_row_names_the_agent_not_system(self):
        from hq.platform.core.models import AuditLog

        from ..resources import list_resource

        AuditLog.objects.create(
            action=AuditLog.Action.CREATED, object_type="Approval", metadata={"actor": "example-agent"}
        )

        self.assertEqual(
            list_resource("audit", {"events": True, "limit": 1}, principal=cli_principal())["items"][0]["actor"],
            "example-agent",
        )

    def test_the_audit_trail_needs_its_own_capability(self):
        from hq.platform.core.models import AuditLog

        from ..dashboard import operating_snapshot
        from ..security import Capability, Principal

        AuditLog.objects.create(action=AuditLog.Action.CREATED, object_type="Approval")
        reader = Principal("example-agent", "mcp", frozenset({Capability.READ}))

        self.assertEqual(operating_snapshot(principal=reader)["recent_activity"], [])
        self.assertTrue(operating_snapshot(principal=cli_principal())["recent_activity"])

    def test_a_withheld_trail_reads_differently_from_an_empty_one(self):
        from ..dashboard import operating_snapshot
        from ..security import Capability, Principal

        reader = Principal("example-agent", "mcp", frozenset({Capability.READ}))
        auditor = Principal("example-auditor", "mcp", frozenset({Capability.READ, Capability.READ_AUDIT_LOG}))

        withheld = operating_snapshot(principal=reader)
        empty = operating_snapshot(principal=auditor)

        self.assertEqual(empty["recent_activity"], [])
        self.assertEqual(empty["unread"], [])
        self.assertEqual(withheld["recent_activity"], [])
        self.assertTrue(any("recent_activity" in reason for reason in withheld["unread"]))


class ReadableValueTests(TestCase):
    def test_a_timestamp_reads_as_a_date_and_anything_else_is_left_alone(self):
        from hq.platform.core.templatetags.value_tags import readable, when

        self.assertEqual(
            readable("2026-09-20T22:08:26.284763+00:00"),
            when("2026-09-20T22:08:26.284763+00:00"),
        )
        self.assertIn("Sep\xa020", readable("2026-09-20T22:08:26.284763+00:00"))
        self.assertEqual(readable("2d"), "2d")
        self.assertEqual(readable("Tailnet"), "Tailnet")


class AsideCapabilityTests(TestCase):
    """Setting aside is the person's own: through the chokepoint, audited, and refused to any token."""

    def setUp(self):
        self.user = operator(self.client, "op")
        patcher = mock.patch("hq.platform.application.dashboard.work_queue", return_value=[ITEM, OTHER])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_setting_aside_and_bringing_back_are_audited_as_the_person(self):
        self.client.post(reverse("action_items_set_aside"), form_keyed({"key": row_value(ITEM)}))
        self.client.post(reverse("action_items_bring_back"), form_keyed({"key": row_value(ITEM)}))

        for operation in (SET_ASIDE, RESTORE):
            with self.subTest(operation=operation):
                self.assertTrue(
                    AuditLog.objects.filter(
                        user=self.user, metadata__operation=operation, metadata__interface="web", metadata__actor="op"
                    ).exists()
                )

    def test_the_page_says_when_it_is_refused_and_keeps_nothing(self):
        lacking = Principal("op", "web", frozenset({Capability.READ}))
        with mock.patch("hq.platform.application.web_writes.web_principal", return_value=lacking):
            response = self.client.post(
                reverse("action_items_set_aside"), form_keyed({"key": row_value(ITEM)}), follow=True
            )

        self.assertContains(response, Capability.SET_ASIDE_ACTION_ITEMS.value)
        self.assertFalse(ActionItemRead.objects.exists())
        self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.DENIED, metadata__capability=SET_ASIDE).exists())
