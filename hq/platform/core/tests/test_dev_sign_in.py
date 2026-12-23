"""The scratch server's sign-in link: routed there alone, for its throwaway account alone, once, briefly."""

import importlib
import time
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import signing
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import Resolver404, clear_url_caches, resolve, reverse

from hq.config import urls
from hq.platform.core.tests.test_settings_env import answered

ACCOUNT = "operator"
SIGN_IN = "/dev/sign-in/token/"
SCRATCH = {"HQ_DEV_PROFILE": "scratch", "DJANGO_DEBUG": "1", "UVICORN_HOST": "127.0.0.1", "HQ_DEV_ACCOUNT": ACCOUNT}

# Loads the settings and the URL configuration as a server started under the
# given environment does, outside the suite, and says whether the link is routed.
PROBE = f"""
import json, os, django
os.environ["DJANGO_SETTINGS_MODULE"] = "hq.config.settings"
django.setup()
from django.urls import resolve, Resolver404
try:
    resolve({SIGN_IN!r})
    routed = True
except Resolver404:
    routed = False
print(json.dumps(routed))
"""


def routed_under(**env: str) -> bool:
    return answered(
        PROBE,
        drop=("HQ_DEV_PROFILE", "HQ_DEV_ACCOUNT", "UVICORN_HOST", "DJANGO_DEBUG"),
        DJANGO_SECRET_KEY="sign-in-probe-key-0123456789abcdef0123456789abcdef",
        **env,
    )


class RoutedTests(SimpleTestCase):
    def test_a_scratch_server_on_loopback_routes_it_and_no_other_does(self):
        for name, env, routed in (
            ("scratch", SCRATCH, True),
            ("dev", {**SCRATCH, "HQ_DEV_PROFILE": "secure", "DJANGO_DEBUG": "0"}, False),
            ("production", {"DJANGO_DEBUG": "0", "HQ_DEV_ACCOUNT": ACCOUNT}, False),
            ("a wide bind", {**SCRATCH, "UVICORN_HOST": "0.0.0.0"}, False),
        ):
            with self.subTest(name):
                self.assertEqual(routed_under(**env), routed)
        with self.assertRaises(Resolver404):
            resolve(SIGN_IN)

    def test_every_condition_is_required(self):
        from hq.config.devtools import scratch_account

        loopback = {"debug": True, "profile": "scratch", "host": "127.0.0.1", "account": ACCOUNT, "testing": False}
        self.assertEqual(scratch_account(**loopback), ACCOUNT)
        self.assertEqual(scratch_account(**{**loopback, "host": "::1"}), ACCOUNT)
        for name, change in {
            "DEBUG off": {"debug": False},
            "the dev profile": {"profile": "secure"},
            "no profile": {"profile": ""},
            "the suite": {"testing": True},
            "every address": {"host": "0.0.0.0"},
            "a tailnet address": {"host": "100.64.0.1"},
            "a public address": {"host": "192.0.2.10"},
            "a name": {"host": "hq.example.com"},
        }.items():
            with self.subTest(name):
                self.assertEqual(scratch_account(**{**loopback, **change}), "")


def _remount() -> None:
    importlib.reload(urls)
    clear_url_caches()


class SignInLinkTests(TestCase):
    def setUp(self):
        # Registered first, so it runs once the setting is back off.
        self.addCleanup(_remount)
        self.enterContext(override_settings(SEVERINO_SCRATCH_ACCOUNT=ACCOUNT))
        _remount()
        users = get_user_model().objects
        self.account = users.create_user(ACCOUNT)
        self.other = users.create_user("someone-else")

    def addressed(self, token: str) -> str:
        return reverse("scratch_sign_in", args=[token])

    def link(self, user=None) -> str:
        from hq.platform.core.dev_sign_in import mint

        return self.addressed(mint(user or self.account))

    def assert_signed_out(self):
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_the_printed_link_signs_the_account_in_once(self):
        from hq.config.dev_asgi import sign_in_link

        with mock.patch.dict("os.environ", {"UVICORN_PORT": "8123"}):
            printed = sign_in_link()

        # localhost, which the server answers on both loopback stacks.
        origin = "http://localhost:8123"
        self.assertTrue(printed.startswith(f"{origin}/"))
        link = printed.removeprefix(origin)
        response = self.client.get(link)
        self.assertRedirects(response, reverse("dashboard"))
        self.assertEqual(response.wsgi_request.user, self.account)
        self.client.logout()
        self.assertEqual(self.client.get(link).status_code, 403)
        self.assert_signed_out()

    def test_a_link_too_old_for_another_or_not_made_here_signs_nobody_in(self):
        from hq.platform.core.dev_sign_in import LIFETIME, SALT

        made = time.time() - LIFETIME.total_seconds() - 1
        with mock.patch("django.core.signing.time.time", return_value=made):
            expired = self.link()
        named = [self.account.pk, ""]
        for name, link in {
            "expired": expired,
            "another account": self.link(self.other),
            "garbage": SIGN_IN,
            "another salt": self.addressed(signing.dumps(named, salt="example.other", compress=False)),
            "another key": self.addressed(signing.dumps(named, key="example-other-key", salt=SALT, compress=False)),
        }.items():
            with self.subTest(name):
                self.assertEqual(self.client.get(link).status_code, 403)
                self.assert_signed_out()

    def test_a_caller_beyond_loopback_or_a_guess_is_refused_and_spends_nothing(self):
        link = self.link()

        # A tailnet caller, whom every other page answers.
        self.assertEqual(self.client.get(link, REMOTE_ADDR="100.64.0.1").status_code, 404)
        self.assertEqual(self.client.get(link, headers={"Sec-Purpose": "prefetch"}).status_code, 503)
        self.assertRedirects(self.client.get(link), reverse("dashboard"))

    def test_it_declares_what_it_writes_without_a_session(self):
        from hq.platform.core.speculation import sessionless_views
        from hq.platform.core.write_bounds import declared

        self.assertTrue(declared(dict(sessionless_views())[SIGN_IN.replace("token", "*")]))
