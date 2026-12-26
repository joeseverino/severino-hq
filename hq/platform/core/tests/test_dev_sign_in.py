"""How a development server signs a person in: the scratch server's link, for its throwaway account alone
and once, and a session the command line mints, never outside DEBUG."""

import importlib
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import clear_url_caches, reverse

from hq.config import urls

ACCOUNT = "operator"
SIGN_IN = "/dev/sign-in/token/"


class RoutedTests(SimpleTestCase):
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


class DevSessionTests(TestCase):
    @override_settings(DEBUG=False)
    def test_a_server_outside_debug_is_minted_no_session(self):
        get_user_model().objects.create_user(ACCOUNT)
        with self.assertRaisesMessage(CommandError, "DEBUG"):
            call_command("dev_session", ACCOUNT)
        self.assertFalse(Session.objects.exists())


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
