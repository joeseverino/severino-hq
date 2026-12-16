"""A command that needs what only one page hands out is started from that page."""

from django.urls import reverse

from hq.platform.application.command_center import command_center
from hq.platform.application.security import Capability, Principal
from hq.platform.core.testing import SignedInTestCase

OPERATOR = Principal("operator", "web", frozenset(Capability))


def commands_found(query: str) -> dict:
    return {item.name: item for item in command_center(query, principal=OPERATOR)["commands"]}


class CommandStartTests(SignedInTestCase):
    def test_search_links_a_page_held_command_to_its_page(self):
        approve = commands_found("approval.approve")["approval.approve"]

        self.assertEqual(approve.url, reverse("action_items"))
        self.assertTrue(approve.destination_label)

    def test_a_page_is_listed_once_and_found_by_every_resource_it_shows(self):
        everything = command_center("", principal=OPERATOR)["resources"]
        urls = [item.url for item in everything if item.url]
        self.assertEqual(len(urls), len(set(urls)))

        runs = [item for item in everything if item.url == reverse("jobs:list")]
        self.assertEqual(len(runs), 1)
        found = command_center("runs", principal=OPERATOR)["resources"]
        self.assertIn(runs[0].name, {item.name for item in found})
