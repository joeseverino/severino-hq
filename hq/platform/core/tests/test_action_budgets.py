"""What an action costs: a constant number of queries, whatever the estate holds."""

from django.test import Client, TestCase

from hq.platform.application.cadence_testing import controller_arrived
from hq.platform.application.tests.host_only import host_only
from hq.platform.core import page_costs
from hq.platform.core.bench import Seeded
from hq.platform.core.bench_requests import ACTIONS, actions, held_outside, post

from .estate_sizes import at_both_sizes

SCRIPT = {"X-Requested-With": "XMLHttpRequest"}


class ActionBudgetTests(TestCase):
    def cost(self, seeded: Seeded) -> dict[str, int]:
        client = Client(headers=SCRIPT)
        client.force_login(seeded.user)
        costs = {}
        controller_arrived()
        with host_only(), held_outside():
            for name, (url, action) in actions(seeded).items():
                # Once to warm what a process caches, then the measured post.
                post(client, url, action, seeded)
                response, sent = post(client, url, action, seeded)
                self.assertIn(response.status_code, (200, 302), name)
                costs[name] = page_costs.queries(sent)
        return costs

    def test_an_action_costs_the_same_at_any_size(self):
        small, large = at_both_sizes(self.cost)

        self.assertEqual(set(large), set(ACTIONS))
        self.assertEqual(large, small)
