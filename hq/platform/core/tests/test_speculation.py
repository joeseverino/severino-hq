"""A page fetched on a guess: where pages point the browser, and what the guess may not do."""

import json

from django.contrib.auth.decorators import login_not_required
from django.http import HttpResponse
from django.test import Client, TestCase, override_settings, tag
from django.urls import path, reverse

from hq.platform.core import revisions, speculation
from hq.platform.core.bench import seed
from hq.platform.core.bench_requests import page_routes, pages
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import SignedInTestCase, operator

PREFETCH = {"Sec-Purpose": "prefetch"}


class RulesTests(SignedInTestCase):
    def test_a_signed_in_page_names_the_rules_and_nothing_else_does(self):
        page = self.client.get(reverse("calendar:month"))
        part = self.client.get(reverse("calendar:month"), headers={"X-Requested-With": "XMLHttpRequest"})

        self.assertEqual(page["Speculation-Rules"], f'"{reverse("speculation_rules")}"')
        self.assertNotIn("Speculation-Rules", part)
        self.assertNotIn("Speculation-Rules", Client().get(reverse("login")))

    def test_the_rules_prefetch_on_press_and_never_prerender(self):
        response = self.client.get(reverse("speculation_rules"))
        rules = json.loads(response.content)

        self.assertEqual(response["Content-Type"], speculation.RULES_TYPE)
        self.assertEqual(list(rules), ["prefetch"])
        self.assertEqual([rule["eagerness"] for rule in rules["prefetch"]], ["conservative"])
        excluded = rules["prefetch"][0]["where"]["and"][1]["not"]["href_matches"]
        self.assertEqual(excluded, list(speculation.sessionless()))

    def test_the_routes_that_answer_without_a_session_are_left_out(self):
        left_out = speculation.sessionless()

        for name in ("logout", "login", "oidc_authentication_init", "oidc_authentication_callback"):
            with self.subTest(route=name):
                self.assertIn(reverse(name), left_out)
        self.assertNotIn(reverse("dashboard"), left_out)

    def test_the_routes_left_out_are_the_url_configuration_in_force(self):
        speculation.sessionless()

        with override_settings(ROOT_URLCONF=__name__):
            self.assertEqual(speculation.sessionless(), ("/example/open/",))
        self.assertIn(reverse("login"), speculation.sessionless())


@login_not_required
def _open(_request):
    return HttpResponse()


def _closed(_request):
    return HttpResponse()


urlpatterns = [path("example/open/", _open), path("example/closed/", _closed)]


class SpeculativeRequestTests(TestCase):
    """A speculative request has no effect, on any page there is."""

    @tag("walk")
    def test_no_page_writes_when_it_is_only_prefetched(self):
        seeded = seed(0.05)
        self.client.force_login(seeded.user)
        walked = pages(seeded)
        bare = {name for name, route in page_routes().items() if not route.pattern.pattern.converters}
        self.assertLessEqual(bare, walked.keys())
        refused = []
        for name, url in walked.items():
            if "?" in name:
                continue  # the same view asked a narrower question
            # Once as a person, so what the page derives is already stored.
            self.client.get(url)
            before = revisions.read().counts
            response = self.client.get(url, headers=PREFETCH)
            with self.subTest(page=name):
                self.assertEqual(revisions.read().counts, before)
            if response.status_code == 503:
                refused.append(name)

        # The exports record that they were taken, and the live stream holds a
        # connection open: each is refused, unrecorded.
        self.assertIn("live", refused)
        self.assertTrue(all(name == "live" or name.startswith(("reports:", "hq_api:")) for name in refused), refused)

    def test_an_act_a_read_outside_and_a_prerender_are_refused_unrecorded(self):
        operator(self.client)
        before = AuditLog.objects.count()
        for case, ask, sent in (
            ("a page before the session", lambda **asked: self.client.get(reverse("login"), **asked), "prefetch"),
            ("signing out", lambda **asked: self.client.post(reverse("logout"), **asked), "prefetch"),
            (
                "a lookup",
                lambda **asked: self.client.get(
                    reverse("control_plane:tools"), {"tab": "dns", "name": "example.com"}, **asked
                ),
                "prefetch",
            ),
            ("a prerender", lambda **asked: self.client.get(reverse("dashboard"), **asked), "prefetch;prerender"),
        ):
            with self.subTest(case):
                response = ask(headers={"Sec-Purpose": sent})

                self.assertEqual((response.status_code, response["Cache-Control"]), (503, "no-store"))
                self.assertTrue(response["X-Speculation-Refused"])
        self.assertEqual(AuditLog.objects.count(), before)
        # Still signed in, and what is only read is the page itself.
        page = self.client.get(reverse("calendar:month"), headers=PREFETCH)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Sec-Purpose", page["Vary"])

    def test_the_outbound_boundary_refuses_a_guess(self):
        from hq.platform.core.outbound_allowed import allowed

        with speculation._refused.set([]), self.assertRaises(speculation.Speculative), allowed("lookup"):
            self.fail("a speculative request reached outside")

    def test_a_request_somebody_made_is_untouched(self):
        speculation.refuse("nothing")
