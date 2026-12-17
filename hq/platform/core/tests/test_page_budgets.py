"""What a page costs over the bench estate: the same at any size, and nothing derived twice."""

from collections import Counter
from datetime import timedelta
from itertools import count

from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ProviderConnection
from hq.platform.application import readings
from hq.platform.application.cadence import ask
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.derivations import counting, forget
from hq.platform.application.findings import rules, rules_testing
from hq.platform.application.tests.host_only import host_only
from hq.platform.core import page_costs
from hq.platform.core.bench import Seeded, seed
from hq.platform.core.management.commands.bench_pages import _pages
from hq.platform.core.models import ServerError

from .estate_sizes import SMALL, at_both_sizes


class _Numbered(RuntimeError):
    """A check's error whose words differ each time it is raised, as one naming an id or a time does."""

    raised = count()

    def __str__(self) -> str:
        return f"An example check raised, as call {next(self.raised)}."


# The pages measured once their derivations are stored.
STORED_PAGES = (
    "action_item_count",
    "dashboard",
    "action_items",
    "control_plane:findings",
    "control_plane:topology",
    "control_plane:tailnet",
    "control_plane:machine",
    "control_plane:detail",
    "jobs:list",
    "command:run",
    "control_plane:services",
    "control_plane:service",
    "control_plane:connections",
    "control_plane:events",
    "control_plane:containers",
    "control_plane:machines",
    "hq_self",
    "zones:detail",
    "calendar:month",
    "search?q=example",
)
# What a page's queue is derived from, each costly over a real estate.
ESTATE_CHAIN = ("estate.services", "estate.topology", "estate.findings", "attention.queue", "dashboard.sections")
# The topology and its findings are derived per reader: the queue's and the operator's.
READERS = 2


# Public DNS changes on, so the domain page draws every control its records offer.
@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class StoredPageBudgetTests(TestCase):
    """What a reader pays for a page, its whole response, is the same at any
    size, on the visit that derives and between two changes of the estate,
    where it derives nothing.

    The estate adopts the example procedures, so it holds automation runs in
    every state at both sizes, which Jobs, the machine's page and the
    procedure's command list.
    """

    # A failure names every statement sent twice.
    maxDiff = None

    def _costs(
        self, seeded: Seeded
    ) -> tuple[
        dict[str, int], dict[str, tuple[int, int]], Counter, Counter, dict, tuple[dict[str, int], dict[str, int]]
    ]:
        # Each size starts as a process that has served no page.
        forget()
        self.client.force_login(seeded.user)
        urls = dict(_pages(seeded)[0])
        with host_only(), frozen():
            deriving = {}
            with counting() as (first, _served):
                for name in STORED_PAGES:
                    with page_costs.sending() as sent:
                        self.assertEqual(self.client.get(urls[name]).status_code, 200, name)
                    deriving[name] = page_costs.queries(sent)
            found, again, repeated = {}, Counter(), {}
            for name in STORED_PAGES:
                with counting() as (ran, served), page_costs.sending() as sent:
                    self.client.get(urls[name])
                again.update(ran)
                found[name] = (page_costs.queries(sent), sum(served.values()))
                if twice := page_costs.repeats(sent):
                    repeated[name] = sorted(twice)
            # Each page as the release walk measures it, then with a read asked of every
            # connection, and of each, that no pass has answered yet.
            walked = {name: page_costs.cost(self.client, urls[name])["queries"] for name in STORED_PAGES}
            for ref in ProviderConnection.objects.values_list("connection_ref", flat=True).distinct():
                ask(connection=ref)
            ask(every=True)
            pending = {name: page_costs.cost(self.client, urls[name])["queries"] for name in STORED_PAGES}
        return deriving, found, Counter(first), again, repeated, (pending, walked)

    def test_a_page_costs_the_same_at_any_size_asks_each_query_once_and_a_second_visit_derives_nothing(self):
        small, large = at_both_sizes(self._costs)
        (small_deriving, small_stored, small_first, small_again, small_twice, small_pending) = small
        (large_deriving, large_stored, large_first, large_again, large_twice, large_pending) = large

        self.assertEqual(large_deriving, small_deriving)
        self.assertEqual(large_stored, small_stored)
        self.assertEqual(large_first, small_first)
        self.assertLessEqual(max(large_first.values()), READERS)
        self.assertEqual((small_again, large_again), (Counter(), Counter()))
        self.assertEqual((small_twice, large_twice), ({}, {}))
        # A read waiting on the controller changes what a page's controls say, never what it costs.
        self.assertEqual(small_pending[0], small_pending[1])
        self.assertEqual(large_pending[0], large_pending[1])

    def test_a_heartbeat_a_read_asked_or_a_sign_in_leaves_the_estate_derived_as_it_was(self):
        seeded = seed(SMALL)
        forget()
        self.client.force_login(seeded.user)
        urls = dict(_pages(seeded)[0])
        with host_only(), frozen() as clock:
            # A controller that reports, as it does every minute.
            readings.record(readings.heartbeat("controller"), {})
            for name in ("dashboard", "action_items"):
                self.client.get(urls[name])
            clock.shift(timedelta(seconds=1))
            readings.record(readings.heartbeat("controller"), {})
            # The same person signing in again, which moves when they last did.
            self.client.force_login(seeded.user)
            ask(every=True)
            with counting() as (ran, _served):
                for name in ("dashboard", "action_items"):
                    self.assertEqual(self.client.get(urls[name]).status_code, 200, name)

        self.assertEqual(sorted(name for name in ESTATE_CHAIN if ran[name]), [])

    # A check that raises is logged, not raised, as on a served page.
    @override_settings(SEVERINO_STRICT_PRINT=False)
    def test_a_check_that_raises_is_kept_once_and_leaves_the_estate_derived(self):
        seeded = seed(SMALL)
        forget()
        self.client.force_login(seeded.user)
        urls = dict(_pages(seeded)[0])
        error = _Numbered()
        pages = ("control_plane:findings", "dashboard", "action_items")
        with host_only(), frozen(), rules_testing.raising(rules.RULES[0], error):
            # The visits that keep the error, then derive each reader's
            # findings once more past the write that kept it.
            for _ in range(2):
                for name in pages:
                    self.client.get(urls[name])
            with counting() as (ran, _served):
                for name in pages:
                    self.assertEqual(self.client.get(urls[name]).status_code, 200, name)

        self.assertEqual(ServerError.objects.filter(exception=f"{__name__}._Numbered").count(), 1)
        self.assertEqual(sorted(name for name in ESTATE_CHAIN if ran[name]), [])
