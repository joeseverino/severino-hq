"""What a demo may change, and what it must not."""

from datetime import date
from decimal import Decimal

from django.test import TestCase, override_settings
from django.urls import reverse

from hq.platform.application.markup_testing import with_class, within
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.role_choices import Role
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import operator

from ..demo import SET_DEMO, amount, day, demo_scope, label, showing_demo


class SubstitutionTests(TestCase):
    def test_nothing_is_substituted_but_while_somebody_asks(self):
        """The call is unconditional at every call site, so the default has to
        be the real value: a domain that forgot to check must show the truth,
        never a stand-in."""

        with demo_scope(showing=True):
            self.assertTrue(showing_demo())
        self.assertFalse(showing_demo())
        self.assertEqual(amount(Decimal("1234.56"), key="a"), Decimal("1234.56"))
        self.assertEqual(label("Real Name", key="a"), "Real Name")
        self.assertEqual(day(date(2026, 5, 2), key="a"), date(2026, 5, 2))

    def test_a_small_amount_keeps_its_size_and_every_amount_its_sign(self):
        """A coffee replaced by a salary reads as broken, and what is owed goes
        on reading as owed."""

        with demo_scope(showing=True):
            small = amount(Decimal("12.34"), key="coffee")
            owed = amount(Decimal("-817.00"), key="card")

        self.assertEqual(len(str(int(small))), 2)
        self.assertLess(owed, 0)
        self.assertEqual(len(str(int(abs(owed)))), 3)

    def test_a_stand_in_comes_of_its_key_alone_so_nothing_of_the_real_value_survives(self):
        """The size of a large amount is most of what there is to know of it, and
        a partly masked name is still a name."""

        with demo_scope(showing=True):
            five, seven = amount(Decimal("12345.00"), key="k"), amount(Decimal("2500000.00"), key="k")
            owed = amount(Decimal("-48000.00"), key="k")
            named = label("Sam Example", key="k")
            self.assertEqual((five, len(str(int(five)))), (seven, 4))
            self.assertLess(owed, 0)
            self.assertNotEqual(five, amount(Decimal("12345.00"), key="other"))
            self.assertEqual(named, label("anything else", key="k"))
        self.assertNotIn("Sam", named)

    def test_a_date_is_shifted_so_an_ordering_survives(self):
        """A renewal that falls before another still does, so a page that sorts
        by date goes on making sense."""

        earlier, later = date(2026, 1, 1), date(2026, 6, 1)
        with demo_scope(showing=True):
            shifted_earlier = day(earlier, key="one")
            shifted_later = day(later, key="one")

        self.assertNotEqual(shifted_earlier, earlier)
        self.assertLess(shifted_earlier, shifted_later)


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
            (reverse("action_items"), reverse("action_items")),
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

    def test_signing_out_does_not_carry_the_mode_to_the_next_operator(self):
        self.client.post(reverse("demo_mode"), form_keyed())
        self.client.post(reverse("logout"))

        operator(self.client, "other")

        self.assertFalse(self.client.get(reverse("dashboard")).wsgi_request.showing_demo)


class DoorTests(TestCase):
    """The mode lives in one browser's session, so only the web holds its switch."""

    def test_a_viewer_may_switch_it(self):
        from hq.platform.application import roles

        viewer = operator(username="viewer")
        roles.assign(viewer, Role.VIEWER)
        self.client.force_login(viewer)

        self.client.post(reverse("demo_mode"), form_keyed())

        self.assertTrue(self.client.get(reverse("dashboard")).wsgi_request.showing_demo)
