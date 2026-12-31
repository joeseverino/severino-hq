"""A page a person loads is answered from what is stored, sweeps or not."""

import json
from unittest import mock

from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.tests import bridge_client
from hq.platform.application import derivations
from hq.platform.application.cadence import note_activity
from hq.platform.application.dashboard import waiting
from hq.platform.application.derivation_testing import uncached
from hq.platform.application.derivations import counting, derive_ahead
from hq.platform.application.projection import projection_scope
from hq.platform.application.security import web_principal
from hq.platform.core import ahead, database
from hq.platform.core.attribution import from_the_shell
from hq.platform.core.bench import CONTROLLER, seed, unchanged_sweep
from hq.platform.core.models import ServerError
from hq.platform.core.testing import declare, operator


class SweepTests(TestCase):
    """A page a person loads is answered from what is stored, sweeps or not.

    Runs with whatever extensions are installed: their providers are part of
    every page here.
    """

    PAGES = ("notification_count", "dashboard", "notifications")

    @classmethod
    def setUpTestData(cls):
        cls.seeded = seed(0.05)
        # The first sweep of a seeded estate adopts what it finds; every one
        # after it changes nothing but when it was read. Run from the shell's
        # door, as a bench command runs it.
        with from_the_shell("manage.bench_contention"):
            unchanged_sweep()

    def setUp(self):
        derivations.forget()
        self.addCleanup(derivations.forget)
        self.client.force_login(self.seeded.user)
        # In use: whether HQ is in use is part of what an estate answer is
        # keyed on, and asked ahead it is always in use, so a request here
        # asks as one in use does.
        note_activity()

    def _load(self) -> None:
        for name in self.PAGES:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)

    def _kept(self, write) -> None:
        """``write``, then the pass the keeper of derived answers makes for it."""

        keeper = ahead.Keeper()
        keeper.turn()
        write()
        keeper.turn()

    def _swept(self) -> None:
        self._kept(unchanged_sweep)

    def test_a_request_after_a_sweep_that_changed_nothing_derives_nothing(self):
        self._load()

        self._swept()

        for name in self.PAGES:
            with self.subTest(page=name):
                with counting() as (ran, _served):
                    self.assertEqual(self.client.get(reverse(name)).status_code, 200)
                self.assertEqual(dict(ran), {})

    def test_the_count_is_still_not_modified_after_a_sweep_that_changed_nothing(self):
        url = reverse("notification_count")
        first = self.client.get(url)
        held = first.headers["ETag"]
        self.assertEqual(first.headers["Cache-Control"], "private, no-cache")

        self._swept()

        with counting() as (ran, _served):
            again = self.client.get(url, headers={"if-none-match": held})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.headers["ETag"], held)
        self.assertEqual(dict(ran), {})
        # Whose count it is is part of what the validator names.
        operator(self.client)
        self.assertEqual(self.client.get(url, headers={"if-none-match": held}).status_code, 200)

    def _fresh_count(self) -> int:
        with projection_scope(), uncached():
            return waiting(web_principal(self.seeded.user))

    def test_a_real_change_is_seen_by_the_very_next_request(self):
        url = reverse("notification_count")
        first = self.client.get(url)
        # One nothing waits on yet, by name: a key is random, and a record already in Notifications moves no count.
        record = ManagedResource.objects.filter(kind="machine").earliest("key")
        fault = [{"type": "Degraded", "status": True, "reason": "Failed", "message": "The provider refused it."}]

        for conditions, ahead_of_it in ((fault, False), (record.conditions, True)):
            with self.subTest(derived_ahead=ahead_of_it):
                held = self.client.get(url).headers["ETag"]
                ManagedResource.objects.filter(pk=record.pk).update(conditions=conditions)
                if ahead_of_it:
                    derive_ahead()

                again = self.client.get(url, headers={"if-none-match": held})

                self.assertEqual(again.status_code, 200)
                self.assertEqual(again.context["notification_count"], self._fresh_count())
                self.assertNotEqual(again.headers["ETag"], held)
        self.assertEqual(again.context["notification_count"], first.context["notification_count"])

    def test_a_reading_that_changed_in_a_sweep_is_seen_by_the_very_next_request(self):
        self._load()
        row = ProviderInventory.objects.exclude(records=[]).order_by("kind").first()
        before = self.client.get(reverse("control_plane:findings")).content

        self._kept(lambda: ProviderInventory.objects.filter(pk=row.pk).update(reachable=False, error="refused"))

        with counting() as (ran, _served):
            after = self.client.get(reverse("control_plane:findings")).content
        self.assertNotEqual(after, before)
        self.assertEqual(dict(ran), {})


class SweepStepTests(TransactionTestCase):
    def test_a_step_that_fails_holds_no_lock_stops_no_other_and_is_kept_on_errors(self):
        held = []

        def fails(payload):
            held.append(database.holds_write_lock())
            raise RuntimeError("One bad step.")

        declare("example-gone", "example.gone")
        body = json.dumps({"adguard.rewrite": {"ok": True, "records": []}}).encode()
        with mock.patch("hq.platform.application.sweep.confirm_observed", fails):
            answer = bridge_client.request("/inventory", query={"controller-id": CONTROLLER}, body=body)

        self.assertEqual((answer.status, held), (200, [False]))
        self.assertTrue(ProviderInventory.objects.filter(kind="adguard.rewrite").exists())
        self.assertFalse(ManagedResource.objects.filter(key="example-gone").exists(), "a later step ran")
        self.assertEqual([each.message for each in ServerError.objects.all()], ["One bad step."])
