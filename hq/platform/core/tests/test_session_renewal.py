"""A signed-in session renewed with the provider: by one request, at most once, and ended where it is refused."""

from datetime import timedelta
from unittest import mock

import requests
from django.contrib.auth import BACKEND_SESSION_KEY, SESSION_KEY
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.signed_cookies import SessionStore
from django.contrib.sessions.models import Session
from django.http import HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, modify_settings, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.platform.api.tests.tokens import _serving
from hq.platform.application.role_choices import Role
from hq.platform.core.models import PersonRole, SessionGrant
from hq.platform.core.oidc import CONFIRMED_WITHIN, RETRY_AFTER, HQOIDCAuthenticationBackend, HQSessionRenewal
from hq.platform.core.tests.test_id_token import NONCE
from hq.platform.core.tests.test_sign_in_key import KeyedTestCase, TokenEndpoint, _answer
from hq.platform.core.tests.test_sign_in_roles import SIGN_IN

PAGE = "/projects/"
POLLED = {"X-Requested-With": "XMLHttpRequest"}


@SIGN_IN
@modify_settings(MIDDLEWARE={"append": "hq.platform.core.oidc.HQSessionRenewal"})
class RenewalTests(KeyedTestCase, TestCase):
    """A person signed in through the provider, whose renewal has come due."""

    def setUp(self):
        super().setUp()
        self.provider = TokenEndpoint(self.registered())
        self.claims = {"sub": "example-person", "preferred_username": "example-person", "groups": ["admins"]}
        self.enterContext(_serving())
        self.post = self.enterContext(mock.patch("mozilla_django_oidc.auth.requests.post", side_effect=self.answered))
        self.enterContext(
            mock.patch.object(HQOIDCAuthenticationBackend, "get_userinfo", side_effect=lambda *_: self.claims)
        )
        self.sign_in()

    def answered(self, *args, **sent):
        """What the provider in place now answers."""

        return self.provider(*args, **sent)

    def sign_in(self) -> None:
        # The test client keeps, empty, the cookie an ended session deleted.
        self.client.cookies.clear()
        Session.objects.all().delete()
        self.answer()
        self.assertTrue(SessionGrant.objects.filter(session_id=self.client.session.session_key).exists())
        self.due()
        self.post.reset_mock()

    def answer(self):
        """The provider's answer to a sign-in of the session the client holds."""

        session = self.client.session
        session["oidc_states"] = {"example-state": {"nonce": NONCE, "code_verifier": "example-verifier"}}
        session.save()
        return self.client.get(reverse("oidc_authentication_callback"), {"code": "example", "state": "example-state"})

    def due(self, **grant) -> None:
        session = self.client.session
        session["oidc_id_token_expiration"] = 0
        session.save()
        SessionGrant.objects.update(**{"renew_at": timezone.now(), **grant})

    def assert_ended(self) -> None:
        self.assertEqual(self.client.get(PAGE, headers=POLLED).status_code, 401)
        self.assertRedirects(self.client.get(PAGE), f"/accounts/login/?next={PAGE}", fetch_redirect_response=False)
        self.assertFalse(SessionGrant.objects.exists())

    def test_the_request_that_finds_it_due_renews_and_is_answered(self):
        for headers in ({"Sec-Fetch-Mode": "navigate"}, POLLED):
            with self.subTest(headers):
                self.due(confirmed_at=timezone.now() - timedelta(days=1))
                self.post.reset_mock()
                spent = SessionGrant.objects.get().refresh_token
                self.claims = {**self.claims, "groups": ["family"]}

                self.assertEqual(self.client.get(PAGE, headers=headers).status_code, 200)
                self.assertEqual(self.client.get(PAGE, headers=headers).status_code, 200)

                self.assertEqual(self.post.call_args.kwargs["data"]["refresh_token"], spent)
                self.assertEqual(self.post.call_count, 1)
                grant = SessionGrant.objects.get()
                self.assertNotEqual(grant.refresh_token, spent)
                self.assertGreater(grant.confirmed_at, timezone.now() - timedelta(minutes=1))
                self.assertEqual(PersonRole.objects.get().role, Role.VIEWER)

    def test_signing_in_again_renews_with_what_the_later_sign_in_was_granted(self):
        self.answer()

        grant = SessionGrant.objects.get()
        self.assertEqual(grant.refresh_token, self.provider.granted)
        self.assertGreater(grant.renew_at, timezone.now())

    def test_a_logout_beside_signing_in_again_holds(self):
        def signed_out(answer):
            def answered(*args, **sent):
                Session.objects.all().delete()
                return answer(*args, **sent)

            return answered

        for case, target, name in (
            ("while the code is exchanged", self, "provider"),
            ("while the person is read", HQOIDCAuthenticationBackend, "get_userinfo"),
        ):
            with self.subTest(case):
                self.sign_in()
                with mock.patch.object(target, name, signed_out(getattr(target, name))):
                    self.assertLess(self.answer().status_code, 500)
                self.assert_ended()

    def test_a_session_the_provider_or_a_check_refuses_ends(self):
        stranger = {**self.claims, "groups": ["strangers"]}
        other = {"sub": "example-other"}
        another = {**self.claims, **other, "preferred_username": "example-other"}
        for case, refuse in (
            ("a spent token", lambda: SessionGrant.objects.update(refresh_token="example-spent")),
            ("nothing to renew with", lambda: SessionGrant.objects.all().delete()),
            ("no admitted group", lambda: setattr(self, "claims", stranger)),
            ("another person", lambda: (setattr(self, "claims", another), setattr(self.provider, "id_token", other))),
            ("a token for another client", lambda: setattr(self.provider, "id_token", {"aud": "example-other"})),
        ):
            with self.subTest(case):
                self.sign_in()
                claims = self.claims
                refuse()

                self.assert_ended()
                self.claims, self.provider.id_token = claims, {}

    def test_a_provider_that_does_not_answer_is_asked_again_later_and_for_an_hour(self):
        for case, down in (
            ("no connection", mock.Mock(side_effect=requests.ConnectionError)),
            ("an error of its own", mock.Mock(side_effect=lambda *_a, **_s: _answer(503, {}))),
        ):
            with self.subTest(case), mock.patch.object(self, "provider", down):
                self.due(confirmed_at=timezone.now())
                for _ in range(3):
                    self.assertEqual(self.client.get(PAGE).status_code, 200)
                self.assertEqual(down.call_count, 1)
                self.assertLessEqual(SessionGrant.objects.get().renew_at, timezone.now() + RETRY_AFTER)

                self.due()
                self.assertEqual(self.client.get(PAGE).status_code, 200)
                self.assertEqual(down.call_count, 2)

        with mock.patch.object(self, "provider", down):
            self.due(confirmed_at=timezone.now() - CONFIRMED_WITHIN)
            self.assert_ended()

    def test_a_request_beside_a_renewal_is_answered_and_a_logout_beside_it_holds(self):
        provider, beside = self.provider, Client()
        beside.cookies = self.client.cookies
        answers = []

        def meanwhile(*args, **sent):
            answers.append(beside.get(PAGE).status_code)
            return provider(*args, **sent)

        with mock.patch.object(self, "provider", meanwhile):
            answers.append(self.client.get(PAGE).status_code)
        self.assertEqual((answers, self.post.call_count), ([200, 200], 1))

        def signed_out(*args, **sent):
            Session.objects.all().delete()
            return provider(*args, **sent)

        self.due()
        with mock.patch.object(self, "provider", signed_out):
            self.assertEqual(self.client.get(PAGE, headers=POLLED).status_code, 401)
        self.assert_ended()

    def test_a_prefetch_and_a_route_that_needs_no_session_renew_nothing(self):
        self.assertEqual(self.client.get(PAGE, headers={"Sec-Purpose": "prefetch"}).status_code, 503)
        self.client.get("/health/live/")
        self.client.get(reverse("oidc_authentication_callback"))

        self.post.assert_not_called()
        self.assertLessEqual(SessionGrant.objects.get().renew_at, timezone.now())


@override_settings(AUTHENTICATION_BACKENDS=["hq.platform.core.oidc.HQOIDCAuthenticationBackend"])
class RenamedBackendTests(SimpleTestCase):
    def test_a_session_naming_a_backend_that_is_gone_is_ended(self):
        request = RequestFactory().get("/")
        request.session = SessionStore()
        request.session.update({SESSION_KEY: "1", BACKEND_SESSION_KEY: "core.oidc.HQOIDCAuthenticationBackend"})
        # What Django's own middleware makes of a backend it does not have.
        request.user = AnonymousUser()

        HQSessionRenewal(lambda request: HttpResponse())(request)

        self.assertNotIn(SESSION_KEY, request.session)


class ExpiredSessionPurgeTests(TestCase):
    """A session row outlives its expiry until the daily job deletes it."""

    def test_the_scheduled_job_deletes_sessions_past_their_expiry(self):
        from hq.platform.application.outbound_work import run_for_host

        now = timezone.now()
        Session.objects.create(session_key="expired", session_data="", expire_date=now - timedelta(hours=1))
        Session.objects.create(session_key="current", session_data="", expire_date=now + timedelta(hours=1))

        answer = run_for_host("sessions.clear")

        self.assertEqual(answer["state"], "succeeded")
        self.assertEqual(list(Session.objects.values_list("session_key", flat=True)), ["current"])
