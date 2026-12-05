"""Subscribed calendars: the address held sealed, and the feed's events kept on the calendar."""

import json
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.calendars import feeds
from hq.domains.calendars.models import FeedEvent
from hq.domains.calendars.services import list_agenda
from hq.domains.control_plane.models import ManagedResource, ReadRequest, SealedSecret
from hq.domains.control_plane.observations.calendar import FEED_KIND
from hq.domains.projects.models import Project
from hq.platform.application import references
from hq.platform.application.calendar import CalendarEvent
from hq.platform.application.capabilities import execute_capability
from hq.platform.application.inventory import record_inventory
from hq.platform.application.references import Referable, Target, referenced_by_row
from hq.platform.application.security import cli_principal
from hq.platform.application.tests.test_certificates import SEAL_PUBLIC_KEY, opened
from hq.platform.application.tests.writers import keyed
from hq.platform.core import secrets, seeds
from hq.platform.core.attribution import outside_every_door
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import operator

ADDRESS = "webcal://feeds.example.com/user/42.ics?token=example-feed-token"
SLOT = "calendar:address"


def subscribe(name="Example school", address=ADDRESS):
    return execute_capability(feeds.ADD, keyed({"name": name, "address": address}), principal=cli_principal())


def read(*records, refused=()):
    """What a controller sweep that read the feeds reports, stored as HQ stores it."""

    report = {"ok": True, "records": list(records), "refused_parts": list(refused)}
    record_inventory({FEED_KIND: report}, controller_id="example-controller")
    feeds.store_events()


def an_event(key, uid, starts, **fields):
    return {"subscription": key, "uid": uid, "starts": starts, **fields}


@override_settings(SEVERINO_SEAL_PUBLIC_KEY=SEAL_PUBLIC_KEY)
class SubscribeTests(TestCase):
    def test_the_address_is_sealed_to_the_controller_and_shown_nowhere(self):
        result = subscribe()

        self.assertTrue(result["ok"], result)
        key = result["calendar"]
        sealed = SealedSecret.objects.get(resource__key=key, slot=SLOT)
        self.assertEqual(
            opened(sealed.sealed, key, SLOT), "https://feeds.example.com/user/42.ics?token=example-feed-token"
        )
        written = json.dumps(
            [
                result,
                list(ManagedResource.objects.values("spec", "status")),
                list(AuditLog.objects.values("message", "metadata")),
            ],
            default=str,
        )
        self.assertNotIn("example-feed-token", written)
        # The controller is handed it sealed, and asked to read now.
        self.assertEqual(feeds.plan(), {"feeds": [{"key": key, "address": sealed.sealed}], "due": True})
        self.assertTrue(ReadRequest.objects.filter(kind=FEED_KIND).exists())

    def test_an_address_that_is_not_an_https_feed_is_refused(self):
        for address in ("http://feeds.example.com/a.ics", "https://user:pass@feeds.example.com/a.ics", "feeds"):
            with self.subTest(address=address):
                result = subscribe(address=address)

                self.assertEqual(result["error"]["code"], "invalid_input", result)
        self.assertFalse(ManagedResource.objects.exists())

    @override_settings(SEVERINO_SEAL_PUBLIC_KEY="")
    def test_nothing_is_held_without_the_controllers_key(self):
        result = subscribe()

        self.assertEqual(result["error"], {"code": "precondition", "message": secrets.NO_SEAL_KEY})
        self.assertFalse(ManagedResource.objects.exists())

    def test_removing_it_forgets_its_address_and_its_events(self):
        key = subscribe()["calendar"]
        read(an_event(key, "a@example.com", (timezone.localdate() + timedelta(days=3)).isoformat()))

        result = execute_capability(feeds.REMOVE, keyed({"confirm": key}), principal=cli_principal(), target=key)

        # The person is told which calendar went by its name, never its key.
        self.assertEqual(result["deleted"]["label"], "Example school", result)
        self.assertFalse(SealedSecret.objects.exists())
        self.assertFalse(FeedEvent.objects.exists())


@override_settings(SEVERINO_SEAL_PUBLIC_KEY=SEAL_PUBLIC_KEY)
class StoredEventsTests(TestCase):
    def setUp(self):
        self.key = subscribe()["calendar"]
        self.today = timezone.localdate()

    def day(self, offset):
        return (self.today + timedelta(days=offset)).isoformat()

    def held(self):
        return {(row.uid, row.occurrence) for row in FeedEvent.objects.filter(subscription__key=self.key)}

    def test_a_read_writes_what_the_feed_lists_and_keeps_what_has_ended(self):
        read(
            an_event(self.key, "past@example.com", self.day(-3)),
            an_event(self.key, "next@example.com", self.day(2), url="javascript:alert(1)"),
            an_event(self.key, "weekly@example.com", f"{self.day(4)}T14:00:00Z", occurrence=f"{self.day(4)}T14:00:00Z"),
        )
        read(an_event(self.key, "later@example.com", self.day(9), title="Essay due"))

        # What the feed no longer lists goes, unless it has ended.
        self.assertEqual(self.held(), {("past@example.com", ""), ("later@example.com", "")})
        self.assertEqual(FeedEvent.objects.get(uid="later@example.com").title, "Essay due")

    def test_a_feed_that_could_not_be_read_keeps_its_last_events(self):
        read(an_event(self.key, "next@example.com", self.day(2)))
        refusal = {"part": "", "connection_ref": "", "scope": self.key, "refusal": "network", "reason": "x"}

        read(refused=[refusal])

        self.assertEqual(self.held(), {("next@example.com", "")})
        self.assertEqual(feeds.standing_of(ManagedResource.objects.get(key=self.key))["failure"], "x")

    def test_its_events_are_a_source_of_their_own_on_the_agenda(self):
        read(an_event(self.key, "next@example.com", self.day(2), title="Midterm", url="https://lms.example.com/1"))

        items = list_agenda(days=7, source=feeds.source_id(self.key))["items"]

        self.assertEqual(
            [(item["calendar"], item["title"], item["url"]) for item in items],
            [("Example school", "Midterm", "https://lms.example.com/1")],
        )
        # The same event keeps its id from one read to the next.
        read(an_event(self.key, "next@example.com", self.day(2), title="Midterm", url="https://lms.example.com/1"))
        again = list_agenda(days=7, source=feeds.source_id(self.key))["items"]
        self.assertEqual([item["id"] for item in again], [items[0]["id"]])

    def test_renaming_it_renames_its_calendar(self):
        result = execute_capability(
            feeds.RENAME,
            keyed({"name": "Example college"}),
            principal=cli_principal(),
            target=self.key,
        )

        self.assertTrue(result["ok"], result)
        labels = {source.id: source.label for source in feeds.sources()}
        self.assertEqual(labels[feeds.source_id(self.key)], "Example college")


def course_of(event):
    """What a kind of course declares: the course a title's code names."""

    return "ex-101" if "[EX-101]" in event.title else ""


@override_settings(SEVERINO_SEAL_PUBLIC_KEY=SEAL_PUBLIC_KEY)
class AboutTests(TestCase):
    """A referable kind says which of its rows an event is about, and the row lists its events."""

    def setUp(self):
        self.course = Project.objects.create(name="Example course", slug="ex-101")
        course = Target("example.course", Project, Referable(key="slug", shows=("name",), in_feeds=course_of))
        patched = mock.patch.object(references, "targets", lambda: {"example.course": course})
        patched.start()
        self.addCleanup(patched.stop)
        self.key = subscribe()["calendar"]
        self.soon = (timezone.localdate() + timedelta(days=3)).isoformat()

    def test_an_event_its_kind_names_is_listed_on_the_rows_page(self):
        read(
            an_event(self.key, "exam@example.com", self.soon, title="Midterm [EX-101]"),
            an_event(self.key, "game@example.com", self.soon, title="Home game"),
        )

        listed = referenced_by_row(self.course, principal=cli_principal())

        self.assertEqual(
            [(group.heading, [item.link.label for item in group.items]) for group in listed],
            [("On the calendar", ["Midterm [EX-101]"])],
        )
        self.assertEqual(
            [event.title for event in feeds.events_about([self.course])[self.course]], ["Midterm [EX-101]"]
        )

    def test_an_event_the_feed_retitles_follows_its_new_title(self):
        read(an_event(self.key, "exam@example.com", self.soon, title="Midterm [EX-101]"))
        read(an_event(self.key, "exam@example.com", self.soon, title="Midterm, moved"))

        self.assertEqual(feeds.events_about([self.course]), {self.course: ()})

    def test_a_demos_calendar_links_its_events_and_gives_the_controller_nothing_to_fetch(self):
        soon = timezone.localdate() + timedelta(days=3)
        with (
            seeds._DEMO_OWNER.set(operator()),
            outside_every_door(),
            seeds.seeded_by_hand(reverse("calendar:month"), at=timezone.now() - timedelta(days=7)),
        ):
            feeds.plant_calendar("Example demo school", (CalendarEvent("quiz@example.com", "Quiz [EX-101]", soon),))

        self.assertEqual([event.title for event in feeds.events_about([self.course])[self.course]], ["Quiz [EX-101]"])
        self.assertEqual([feed["key"] for feed in feeds.plan()["feeds"]], [self.key])
