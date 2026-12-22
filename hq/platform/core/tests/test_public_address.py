"""The public-address fragment: a GET reads what HQ holds, its press looks up."""

from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from hq.domains.control_plane.observations.public_registry import REVERSE_DNS_KIND, ReverseDnsRecord
from hq.platform.application.facts import kept_by
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.tests.test_lookup import AN_ADDRESS, AN_ALLOCATION, GLOBAL as ADDRESS
from hq.platform.application.url_query import with_query
from hq.platform.core.testing import operator


def held():
    return kept_by(REVERSE_DNS_KIND, "address", ReverseDnsRecord).get(ADDRESS)


class PublicAddressViewTests(TestCase):
    def setUp(self):
        operator(self.client, "op")
        self.url = reverse("address_look_up")

    def look_up(self, address):
        return self.client.post(self.url, form_keyed({"address": address}), HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def test_a_form_post_without_script_returns_to_the_connection_page(self):
        with (
            patch("hq.platform.application.lookup.resolve", return_value=AN_ADDRESS),
            patch("hq.platform.application.lookup.registry", return_value=AN_ALLOCATION),
        ):
            response = self.client.post(self.url, form_keyed({"address": ADDRESS}))

        self.assertRedirects(response, reverse("connection"), fetch_redirect_response=False)
        self.assertIsNotNone(held())

    def test_a_press_from_the_fragment_is_answered_with_the_fragment(self):
        with (
            patch("hq.platform.application.lookup.resolve", return_value=AN_ADDRESS),
            patch("hq.platform.application.lookup.registry", return_value=AN_ALLOCATION),
        ):
            response = self.look_up(ADDRESS)

        shown = with_query(reverse("tool_public_address"), {"address": ADDRESS})
        self.assertRedirects(response, shown, fetch_redirect_response=False)
