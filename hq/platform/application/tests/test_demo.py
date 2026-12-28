"""What a demo may change, and what it must not, and the theme switch beside it."""

from decimal import Decimal

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from hq.platform.application.markup_testing import with_class, within
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import operator

from ..appearance import SET_THEME, theme_for
from ..capabilities import execute_capability
from ..demo import SET_DEMO, amount_for
from ..security import web_principal
from .writers import keyed


class StandInTests(SimpleTestCase):
    def test_a_small_amount_keeps_its_size_and_every_amount_its_sign(self):
        """A coffee replaced by a salary reads as broken, and what is owed goes
        on reading as owed."""

        owed = amount_for(Decimal("-817.00"), "card")
        self.assertEqual(len(str(int(amount_for(Decimal("12.34"), "coffee")))), 2)
        self.assertLess(owed, 0)
        self.assertEqual(len(str(int(abs(owed)))), 3)

    def test_a_large_amount_comes_of_its_key_alone(self):
        """The size of a large amount is most of what there is to know of it."""

        five, seven = amount_for(Decimal("12345.00"), "k"), amount_for(Decimal("2500000.00"), "k")
        self.assertEqual((five, len(str(int(five)))), (seven, 4))
        self.assertNotEqual(five, amount_for(Decimal("12345.00"), "other"))


class ToggleTests(TestCase):
    def setUp(self):
        self.user = operator(self.client, "op")

    def test_it_is_on_from_one_switch_to_the_next_and_the_header_and_the_trail_say_so(self):
        """An operator who forgets the mode is on can screenshot fiction and file it as fact."""

        for showing in (False, True, False):
            page = self.client.get(reverse("dashboard"))
            self.assertEqual(page.wsgi_request.showing_demo, showing)
            self.assertEqual(["Demo" in flag.words for flag in with_class(page, "demo-flag")], [True] * showing)
            self.assertContains(page, f'role="switch" aria-checked="{str(showing).lower()}"')
            self.client.post(reverse("demo_mode"), form_keyed())

        said = AuditLog.objects.filter(metadata__operation=SET_DEMO).order_by("id").values_list("message", flat=True)
        self.assertEqual(list(said), ["Demo mode on", "Demo mode off", "Demo mode on"])

    def test_it_returns_to_the_page_it_was_flipped_from_and_never_off_this_host(self):
        for asked, answered in (
            (reverse("notifications"), reverse("notifications")),
            ("https://example.test/elsewhere", reverse("dashboard")),
        ):
            response = self.client.post(reverse("demo_mode"), form_keyed({"next": asked}))
            self.assertRedirects(response, answered, fetch_redirect_response=False)

    def test_only_a_saved_copy_says_what_the_copy_is_and_leads_to_the_playbooks(self):
        """The About dialog describes the public demo; an operator's own HQ
        with demo data on is still a running HQ, so it shows the plain mark."""

        self.client.post(reverse("demo_mode"), form_keyed())
        self.assertEqual(with_class(self.client.get(reverse("dashboard")), "demo-about"), [])

        with override_settings(SEVERINO_RENDERED_COPY=True):
            copy = self.client.get(reverse("dashboard"))
        (opener,) = with_class(copy, "demo-about")
        self.assertTrue(opener.attrs["href"].startswith("https://"), "without script it is a link")
        inside = [
            element.attrs.get("href") for element in within(copy, "id", f"modal-{opener.attrs['data-modal-open']}")
        ]
        self.assertIn(reverse("control_plane:playbooks"), inside)


class ThemeTests(TestCase):
    def test_a_theme_chosen_twice_is_kept_and_recorded_once(self):
        user = operator(username="op")
        for _ in range(2):
            answer = execute_capability(SET_THEME, keyed({"theme": "dark"}), principal=web_principal(user))
            self.assertTrue(answer["ok"], answer)

        self.assertEqual(theme_for(user), "dark")
        self.assertEqual(AuditLog.objects.filter(object_type="Appearance").count(), 1)
