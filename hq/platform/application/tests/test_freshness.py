"""One freshness rule per reading kind, used by every surface."""

from dataclasses import replace
from datetime import timedelta

from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import ProviderConnection
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import STORED_KINDS
from hq.platform.application.markup_testing import links, text
from hq.platform.core.testing import connection, operator

from ..cadence import slowest_sweep_interval
from ..entity_links import entity_link
from ..freshness import (
    CURRENT,
    DUE,
    NEVER,
    PAGE_VISIT,
    SSH_PROBE,
    STALE,
    ReadCadence,
    age_of,
    cadence,
    freshness,
    stale_after,
)
from ..plugin_testing import installed, sibling

# A kind the controller sweeps, read through a provider's API.
SWEPT = "adguard.rewrite"


class FreshnessTests(TestCase):
    def test_states_follow_the_kinds_cadence(self):
        now = timezone.now()
        every = cadence(SWEPT).every

        self.assertEqual(freshness(SWEPT, now).state, CURRENT)
        self.assertEqual(freshness(SWEPT, now - every).state, DUE)
        self.assertEqual(freshness(SWEPT, now - stale_after(SWEPT)).state, STALE)
        self.assertEqual(freshness(SWEPT, None).state, NEVER)

    def test_a_reading_taken_on_open_is_out_of_date_only_when_its_ask_goes_unanswered(self):
        now = timezone.now()
        for kind in ("machine.telemetry", PAGE_VISIT):
            with self.subTest(kind=kind):
                every, within = cadence(kind).every, cadence(kind).stale_after
                # Its age only says how long nobody looked: due, never stale.
                self.assertEqual(freshness(kind, now - every).state, DUE)
                self.assertEqual(freshness(kind, now - timedelta(days=30)).state, DUE)
                aged = now - timedelta(days=1)
                self.assertEqual(freshness(kind, aged, asked_at=now - within / 2).state, DUE)
                self.assertEqual(freshness(kind, aged, asked_at=now - within).state, STALE)
                self.assertEqual(freshness(kind, now, failed=True).state, STALE)
                # A scheduled kind is judged by its age alone.
                self.assertEqual(freshness(SWEPT, now, asked_at=now - within, failed=True).state, CURRENT)

    def test_what_an_idle_hq_holds_still_speaks_of_now_until_a_whole_sweep_is_missed(self):
        from ..facts import speaks_now

        now, idle = timezone.now(), slowest_sweep_interval()
        for kind in STORED_KINDS:
            read = cadence(kind)
            # A kind on a slower clock is read by the first idle sweep after it falls due.
            longest = read.every + idle if read.every > idle else idle
            with self.subTest(kind=kind):
                held = ProviderInventory(kind=kind, observed_at=now - longest, read_at=now - longest)
                self.assertTrue(speaks_now(held, "example"))
                held.observed_at = now - max(read.stale_after, timedelta(days=30))
                # One read only when asked ages while nobody asks, which is no fault.
                self.assertEqual(speaks_now(held, "example"), read.on_open)
                held.reachable = False
                self.assertFalse(speaks_now(held, "example"))

    def test_a_record_is_left_behind_once_its_kind_is_read_over_an_hour_after_it(self):
        from ..freshness import behind

        newest = timezone.now()
        self.assertFalse(behind(newest - timedelta(hours=1), newest))
        self.assertTrue(behind(newest - timedelta(hours=1, seconds=1), newest))
        self.assertFalse(behind(None, newest))
        self.assertFalse(behind(newest, None))


# An extension's own kind, read when somebody asks.
EXAMPLE_KIND = "example.readings"


def declaring(identifier, declared):
    """An example extension whose ``cadences`` answers ``declared``."""

    manifest, integration = sibling(identifier=identifier)
    return manifest, replace(integration, cadences=lambda: declared)


def every(days, stale_days):
    found = ReadCadence(timedelta(days=days), timedelta(days=stale_days))
    return lambda: found


class ExtensionCadenceTests(TestCase):
    """An extension's kind is judged by the cadence it declares, on every surface."""

    def test_its_readings_and_its_connections_are_due_and_stale_on_its_own_cadence(self):
        from ..connections.catalog import instance_standing
        from ..connections.reachable import ConnectionInstance

        now = timezone.now()
        with installed(declaring("example.alpha", {EXAMPLE_KIND: every(1, 4)})):
            for age, state, standing in (
                (timedelta(hours=1), CURRENT, "reachable"),
                (timedelta(days=2), DUE, "reachable"),
                (timedelta(days=4), STALE, "stale"),
            ):
                with self.subTest(age=age):
                    reached = ConnectionInstance(
                        "one", "One", EXAMPLE_KIND, "good", credential_model="none", observed_at=now - age
                    )
                    self.assertEqual(freshness(EXAMPLE_KIND, now - age).state, state)
                    self.assertEqual(instance_standing(reached, "proven"), standing)

    def test_a_kind_the_host_declares_or_two_extensions_claim_is_refused(self):
        weekly = every(7, 7)
        cases = {
            "the host's": (declaring("example.alpha", {SSH_PROBE: weekly}),),
            "twice": (
                declaring("example.alpha", {EXAMPLE_KIND: weekly}),
                declaring("example.beta", {EXAMPLE_KIND: weekly}),
            ),
            "not a callable": (declaring("example.alpha", {EXAMPLE_KIND: weekly()}),),
            "answered with none": (declaring("example.alpha", {EXAMPLE_KIND: lambda: timedelta(days=7)}),),
        }
        for case, siblings in cases.items():
            with self.subTest(case), installed(*siblings), self.assertRaises(ImproperlyConfigured):
                freshness(EXAMPLE_KIND, timezone.now())


class OldestReadingTests(TestCase):
    def test_the_oldest_reading_is_named_and_linked_only_once_out_of_date(self):
        operator(self.client)
        now = timezone.now()
        for age, said in ((timedelta(minutes=5), False), (stale_after("ssh") + timedelta(hours=1), True)):
            with self.subTest(age=age):
                ProviderConnection.objects.all().delete()
                connection("ssh", "example-fresh", observed_at=now, reported_at=now)
                connection("ssh", "example-old", observed_at=now - age, reported_at=now - age)
                response = self.client.get(reverse("control_plane:connections"))
                oldest = entity_link("connection", "example-old").label
                self.assertEqual(f"Oldest reading {oldest}" in text(response), said)
                named = [
                    href
                    for name, href in links(response)
                    if name == f"Oldest reading {oldest}" and href.startswith("#")
                ]
                self.assertEqual(bool(named), said)


class ReadingAgeTests(TestCase):
    def test_a_failed_try_leads_in_place_of_out_of_date_and_a_cadence_of_one_unit_says_the_unit_alone(self):
        reading = freshness(SWEPT, timezone.now() - stale_after(SWEPT) - timedelta(hours=1))
        age = age_of(reading, tried=timezone.now())
        self.assertTrue(age.words.startswith("Could not be read"))
        self.assertTrue(age.note.startswith("tried "))

        hourly = replace(reading, read=ReadCadence(timedelta(hours=1), timedelta(hours=1)))
        self.assertTrue(hourly.cadence.endswith("every hour"))
