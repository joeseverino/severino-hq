"""What an operator keeps at the top, and in what order.

A pin is a preference about a person, never about the thing pinned: starring a
hostname must not reach a spec, bump a generation or queue a reconcile. The
order is the substance of it: alphabetical among favorites is an ordering
nobody chose, which is the whole reason the list needed one.
"""

from django.contrib.auth.models import AnonymousUser
from django.test import TestCase
from django.urls import reverse

from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.tests.writers import keyed
from hq.platform.core.models import Pin
from hq.platform.core.testing import operator

from ..capabilities import execute_capability
from ..pins import CHOOSE, DASHBOARD_LINK, DOMAIN, PIN, SERVICE, move, ordered, pinned, reorder, toggle
from ..projection import projection_scope
from ..security import OPERATOR_CAPABILITIES, Principal

ONE, TWO, THREE = "one.example.test", "two.example.test", "three.example.test"
AN_OPERATOR = Principal("an-operator", "web", OPERATOR_CAPABILITIES)


class OrderTests(TestCase):
    def test_favorites_keep_the_order_they_were_given(self):
        user = operator(username="an-operator")

        def order():
            return list(ordered(user, SERVICE))

        # Anywhere but the end silently rearranges what was already arranged.
        for name in (ONE, TWO, THREE):
            toggle(user, SERVICE, name)
        self.assertEqual(order(), [ONE, TWO, THREE])
        move(user, SERVICE, THREE, -1)
        self.assertEqual(order(), [ONE, THREE, TWO])
        move(user, SERVICE, ONE, -1)
        self.assertEqual(order(), [ONE, THREE, TWO], "moved past the end")
        # An order says what comes first, never what belongs in the list.
        reorder(user, SERVICE, ["a-stranger.example.test", TWO, ONE, THREE])
        self.assertEqual(order(), [TWO, ONE, THREE])
        toggle(user, SERVICE, ONE)
        self.assertEqual(order(), [TWO, THREE])
        self.assertEqual(ordered(AnonymousUser(), SERVICE), ())


class PinCommandTests(TestCase):
    """A pin is the person's own, whatever spelling it was pinned in."""

    def setUp(self):
        self.user = operator(self.client, "an-operator")

    def test_each_page_pins_and_reorders_for_the_person_who_pressed(self):
        self.client.post(reverse("zones:pin", args=["example.com"]), form_keyed())
        for name in (ONE, TWO):
            self.client.post(reverse("control_plane:service_pin", args=[name]), form_keyed())
        self.client.post(reverse("control_plane:service_move", args=[TWO]), form_keyed({"up": "true"}))

        self.assertEqual(list(ordered(self.user, DOMAIN)), ["example.com"])
        self.assertEqual(list(ordered(self.user, SERVICE)), [TWO, ONE])

    def test_a_domain_pinned_in_any_spelling_matches_its_zone_with_no_read_of_its_own(self):
        self.assertTrue(
            execute_capability(PIN, keyed({"kind": DOMAIN, "key": " Example.COM. "}), principal=AN_OPERATOR)["ok"]
        )

        with projection_scope():
            ordered(self.user, DOMAIN)
            with self.assertNumQueries(0):
                self.assertEqual(pinned(self.user, DOMAIN), frozenset({"example.com"}))

    def test_a_dashboard_link_hq_never_offered_is_invalid_input(self):
        # A shortcut to nothing.
        payload = {"kind": DASHBOARD_LINK, "keys": ["/health/ready/", "https://elsewhere.example"]}

        result = execute_capability(CHOOSE, keyed(payload), principal=AN_OPERATOR)

        self.assertEqual(result["error"]["code"], "invalid_input")
        self.assertFalse(Pin.objects.exists())
