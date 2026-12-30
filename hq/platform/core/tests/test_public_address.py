"""The public address a connection crosses from: a GET reads what HQ holds, its press looks up."""

from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from hq.platform.application import roles
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.role_choices import Role
from hq.platform.application.security import Capability
from hq.platform.application.tests.connection_requests import A_TAILNET_ADDRESS, a_device, a_tailnet
from hq.platform.application.tests.test_lookup import AN_ADDRESS, AN_ALLOCATION, GLOBAL as ADDRESS
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import operator, person

from .forwarding import arrived


class PublicAddressTests(TestCase):
    def setUp(self):
        a_tailnet(
            a_device("a-laptop", A_TAILNET_ADDRESS, direct_endpoint=f"{ADDRESS}:41641"),
            a_device("hq-host", "100.64.0.9", observer=True),
        )
        self.url = reverse("connection")

    def region(self):
        return self.client.get(
            self.url,
            headers={"X-Fragment": "public_address"},
            **arrived(REMOTE_ADDR=A_TAILNET_ADDRESS),
        )

    def test_the_connection_asks_no_one_until_its_press_which_comes_back_to_what_was_read(self):
        operator(self.client)
        with (
            patch("hq.platform.application.lookup.resolve", return_value=AN_ADDRESS) as resolve,
            patch("hq.platform.application.lookup.registry", return_value=AN_ALLOCATION),
        ):
            self.assertContains(self.region(), ADDRESS)
            resolve.assert_not_called()
            pressed = self.client.post(
                reverse("address_look_up"), form_keyed({"address": ADDRESS, "next": self.url}), follow=False
            )
        self.assertRedirects(pressed, self.url, fetch_redirect_response=False)
        self.assertContains(self.region(), AN_ALLOCATION["handle"])

    def test_a_reader_who_may_not_look_one_up_is_refused_and_recorded_once_a_minute(self):
        roles.assign(person(self.client), Role.VIEWER)
        held = roles.viewer_capabilities() - {Capability.LOOK_UP_PUBLIC_RECORDS}
        with patch("hq.platform.application.roles.viewer_capabilities", return_value=held):
            for _ in range(2):
                answered = self.region()
                self.assertNotContains(answered, "formaction")
                self.assertNotContains(answered, "reverse DNS")
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.DENIED).count(), 1)
