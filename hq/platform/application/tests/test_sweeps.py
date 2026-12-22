"""A page a person loads is answered from what is stored, sweeps or not."""

from unittest import mock

from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from hq.domains.control_plane.bridge_actions import ACTIONS
from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application import derivations
from hq.platform.application.cadence import note_activity
from hq.platform.application.dashboard import waiting
from hq.platform.application.derivation_testing import uncached
from hq.platform.application.derivations import counting, derive_ahead
from hq.platform.application.projection import projection_scope
from hq.platform.application.refused_reports import READINGS_ACTION
from hq.platform.application.security import web_principal
from hq.platform.core import ahead, database
from hq.platform.core.attribution import from_the_shell
from hq.platform.core.bench import CONTROLLER, seed, unchanged_sweep
from hq.platform.core.example_estate import doors


class SweepTests(TestCase):
    """A page a person loads is answered from what is stored, sweeps or not.

    Runs with whatever extensions are installed: their providers are part of
    every page here.
    """

    PAGES = ("action_item_count", "dashboard", "action_items")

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

    def test_the_sweep_moves_what_the_estate_is_keyed_on(self):
        self._load()
        before = derivations.every_revision()

        unchanged_sweep()

        self.assertNotEqual(derivations.every_revision(), before)

    def test_a_request_after_a_sweep_that_changed_nothing_derives_nothing(self):
        self._load()

        self._swept()

        for name in self.PAGES:
            with self.subTest(page=name):
                with counting() as (ran, _served):
                    self.assertEqual(self.client.get(reverse(name)).status_code, 200)
                self.assertEqual(dict(ran), {})

    def test_without_deriving_ahead_that_request_pays_for_the_estate(self):
        self._load()

        unchanged_sweep()

        with counting() as (ran, _served):
            self.client.get(reverse("dashboard"))
        self.assertIn("estate.topology", ran)

    def test_the_count_is_still_not_modified_after_a_sweep_that_changed_nothing(self):
        url = reverse("action_item_count")
        held = self.client.get(url).headers["ETag"]

        self._swept()

        with counting() as (ran, _served):
            again = self.client.get(url, headers={"if-none-match": held})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.headers["ETag"], held)
        self.assertEqual(dict(ran), {})

    def _fresh_count(self) -> int:
        with projection_scope(), uncached():
            return waiting(web_principal(self.seeded.user), self.seeded.user.pk)

    def test_a_real_change_is_seen_by_the_very_next_request(self):
        url = reverse("action_item_count")
        first = self.client.get(url)

        for enabled, ahead_of_it in ((False, False), (True, True)):
            with self.subTest(enabled=enabled, derived_ahead=ahead_of_it):
                held = self.client.get(url).headers["ETag"]
                ManagedResource.objects.update(enabled=enabled)
                if ahead_of_it:
                    derive_ahead()

                again = self.client.get(url, headers={"if-none-match": held})

                self.assertEqual(again.status_code, 200)
                self.assertEqual(again.context["profile_action_count"], self._fresh_count())
                self.assertNotEqual(again.headers["ETag"], held)
        self.assertEqual(again.context["profile_action_count"], first.context["profile_action_count"])

    def test_a_reading_that_changed_in_a_sweep_is_seen_by_the_very_next_request(self):
        self._load()
        row = ProviderInventory.objects.exclude(records=[]).order_by("kind").first()
        before = self.client.get(reverse("control_plane:findings")).content

        self._kept(lambda: ProviderInventory.objects.filter(pk=row.pk).update(reachable=False, error="refused"))

        with counting() as (ran, _served):
            after = self.client.get(reverse("control_plane:findings")).content
        self.assertNotEqual(after, before)
        self.assertEqual(dict(ran), {})


class SweepLockTests(TransactionTestCase):
    def test_a_sweep_derives_without_the_write_lock_and_keeps_what_it_recorded(self):
        held = []

        def derive(payload):
            held.append(database.holds_write_lock())
            raise RuntimeError("A derivation failed.")

        sweep = next(action for action in ACTIONS if action.name == READINGS_ACTION)
        with (
            mock.patch("hq.platform.application.sweep.confirm_observed", derive),
            doors.controller(READINGS_ACTION),
            self.assertRaises(RuntimeError),
        ):
            sweep.run({"controller-id": CONTROLLER}, {"adguard.rewrite": {"ok": True, "records": []}})

        self.assertEqual(held, [False])
        self.assertTrue(ProviderInventory.objects.filter(kind="adguard.rewrite").exists())
