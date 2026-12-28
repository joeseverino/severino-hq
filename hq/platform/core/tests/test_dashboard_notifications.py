"""What a finding says and offers reaches Notifications whole, and the dashboard reads in place only what fits."""

from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import CapabilityRule
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application import cadence
from hq.platform.application.action_links import read_link
from hq.platform.application.cadence import ControllerSweepCommand
from hq.platform.application.capabilities import execute_capability
from hq.platform.application.dashboard import composed_notifications, offered_rows
from hq.platform.application.derivation_testing import uncached
from hq.platform.application.findings.model import Finding, Level, opens
from hq.platform.application.findings.steps import Do, OfferedPress
from hq.platform.application.inventory_testing import asked_kinds
from hq.platform.application.markup_testing import hrefs, links, select
from hq.platform.application.notification_sources import rows as queued_rows
from hq.platform.application.notifications import set_dismissed
from hq.platform.application.plugins import gather_notifications
from hq.platform.application.security import Capability, Principal, cli_principal
from hq.platform.application.tests.writers import keyed, runbook
from hq.platform.application.tone import Tone
from hq.platform.core.testing import SignedInTestCase


def serious(count):
    return tuple(
        Finding(
            rule="example",
            subject=str(n),
            crossed=Level(Tone.SERIOUS),
            claim=f"Example finding {n}",
            gist="Inspect it.",
            steps=(Do("Look into it.", label="Look into it"),),
        )
        for n in range(count)
    )


MIXED = (
    Finding(
        rule="example-reading",
        subject="one",
        crossed=Level(Tone.ATTENTION),
        claim="Check the reading",
        gist="Supporting facts.",
        primary=opens("Reconcile the bill", ""),
        steps=(OfferedPress(read_link("remedy", "Inspect evidence", "/example/evidence/", recommended=True)),),
        read_now=ControllerSweepCommand(kinds=("github.repository",)),
    ),
    Finding(
        rule="example-service",
        crossed=Level(Tone.SERIOUS),
        claim="A service needs a person",
        gist="Inspect the dependency.",
        primary=opens("", "/infrastructure/services/"),
    ),
    Finding(rule="example-context", crossed=Level(Tone.NEUTRAL), claim="An observation", gist="No decision."),
)


class DashboardQueueTests(SignedInTestCase):
    def setUp(self):
        super().setUp()
        # Notifications is replaced, not written: derive with the store bypassed.
        self.enterContext(uncached())
        self.holding(MIXED)

    def holding(self, findings, *beside):
        entries = gather_notifications((("example.utility", "Example", lambda: findings, ()), *beside))
        self.enterContext(patch("hq.platform.application.dashboard.domain_notifications", return_value=entries))

    def test_an_item_keeps_its_severity_its_steps_and_what_reads_it_again(self):
        urgent, calm = offered_rows(composed_notifications(), cli_principal())

        self.assertEqual((urgent["severity"], calm["severity"]), ("serious", "attention"))
        self.assertEqual((calm["action"], calm["presses"][0]["url"]), ("Reconcile the bill", "/example/evidence/"))
        # Notifications' one Refresh is a write: posted, never a link, and nothing is read until it is.
        notified = self.client.get("/notifications/")
        read = reverse("control_plane:read_now")
        (refresh,) = [each for each in select(notified, "formaction") if each.attrs["formaction"].startswith(read)]
        self.assertIn("kind=github.repository", refresh.attrs["formaction"])
        self.assertFalse([href for href in hrefs(notified) if href.startswith(read)])
        self.assertEqual(asked_kinds(), [])
        # What it recommends finds it.
        found = self.client.get("/notifications/", {"q": "Reconcile the bill"})
        self.assertContains(found, "Check the reading")
        self.assertNotContains(found, "A service needs a person")

    def test_the_dashboard_reads_in_place_what_is_urgent_and_fits_and_counts_the_rest(self):
        page = self.client.get("/")
        (title,) = select(page, "data-notification-title")
        path, _, anchor = title.attrs["href"].partition("#")
        self.assertEqual(path, "/notifications/")
        self.assertTrue(select(self.client.get(path), "id", anchor), "a card opens its whole card")
        # The one it leaves out is said under the one it shows, so the two add up to the head's count.
        self.assertEqual(page.context["notification_count"], 2)
        self.assertIn(("1 more", path), links(page))

        self.holding(serious(4))
        page = self.client.get("/")
        self.assertFalse(select(page, "data-notification-row"))
        self.assertEqual(page.context["notification_count"], 4)

        # Set aside, it is counted as that, never as resolved.
        items = composed_notifications()
        set_dismissed(self.user, [item["key"] for item in items], dismissed=True, current=items)
        page = self.client.get("/")
        self.assertEqual((page.context["notification_count"], page.context["dismissed_count"]), (0, 4))

    def test_the_dashboard_asks_for_what_its_queue_is_drawn_from_only_when_it_is_due(self):
        ask = f'action="{reverse("control_plane:visit")}"'
        # A controller that reached this HQ a moment ago, to take what is asked.
        cadence.note_controller()
        for age, asks in ((timedelta(0), False), (timedelta(hours=3), True)):
            with self.subTest(age=age):
                read = timezone.now() - age
                held = {"records": [], "reachable": True, "observed_at": read}
                ProviderInventory.objects.update_or_create(kind="github.repository", defaults=held)
                ProviderInventory.objects.filter(kind="github.repository").update(read_at=read)

                self.assertEqual(ask in self.client.get("/").content.decode(), asks)

    def test_a_held_request_is_read_in_place_whatever_else_is_open_by_who_may_see_it(self):
        CapabilityRule.objects.create(subject="example-agent", capability="documentation.sync", rule="approve")
        agent = Principal("example-agent", "mcp", frozenset({Capability.READ, Capability.SYNC_DOCUMENTATION}))
        asked = execute_capability("documentation.sync", keyed({"manifest": [runbook("rb-example")]}), principal=agent)
        approve = reverse("control_plane:approval_approve", kwargs={"approval_id": asked["approval"]["id"]})
        waiting = ("example.approvals", "Waiting for approval", queued_rows, ())

        # Beside more findings than fit, it is read in place with its buttons.
        self.holding(serious(5), waiting)
        crowded = self.client.get("/")
        self.assertEqual(len(select(crowded, "data-notification-row")), 1)
        self.assertTrue(select(crowded, "formaction", approve))
        self.assertIn("/notifications/", hrefs(crowded))

        # A reader who may not see another caller's held request is not shown it.
        stranger = Principal("example-other", "mcp", frozenset({Capability.READ}))
        with patch("hq.platform.core.dashboard_views.web_principal", return_value=stranger):
            hidden = self.client.get("/")
        self.assertFalse(select(hidden, "formaction", approve))
        self.assertFalse(select(hidden, "data-notification-row"))

        # A short list is read whole, the held request first.
        self.holding(serious(2), waiting)
        short = self.client.get("/")
        rows = select(short, "data-notification-row")
        self.assertEqual(len(rows), 3)
        (button,) = select(short, "formaction", approve)
        self.assertTrue(button.inside(rows[0]))
