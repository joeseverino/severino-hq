"""The public-address fragment: a GET reads what HQ holds, its press looks up."""

from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from hq.domains.control_plane.observations.public_registry import ReverseDnsRecord
from hq.platform.application.facts import kept_by
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.tests.test_lookup import AN_ADDRESS, AN_ALLOCATION, GLOBAL as ADDRESS
from hq.platform.application.url_query import with_query
from hq.platform.core.testing import operator


class PublicAddressViewTests(TestCase):
    def setUp(self):
        operator(self.client, "op")
        self.url = reverse("address_look_up")

    def test_a_press_is_answered_with_the_fragment_it_came_from_or_the_page_without_script(self):
        fragment = with_query(reverse("tool_public_address"), {"address": ADDRESS})
        for headers, gone_to in (({}, reverse("connection")), ({"X-Requested-With": "XMLHttpRequest"}, fragment)):
            with (
                self.subTest(gone_to=gone_to),
                patch("hq.platform.application.lookup.resolve", return_value=AN_ADDRESS),
                patch("hq.platform.application.lookup.registry", return_value=AN_ALLOCATION),
            ):
                response = self.client.post(self.url, form_keyed({"address": ADDRESS}), headers=headers)

                self.assertRedirects(response, gone_to, fetch_redirect_response=False)
        self.assertIsNotNone(kept_by(ReverseDnsRecord, "address").get(ADDRESS))
