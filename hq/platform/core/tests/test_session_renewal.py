"""Renewing a session: once, from the page a person opened, returning to it."""

from unittest import mock

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.signed_cookies import SessionStore
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, modify_settings, override_settings

from hq.platform.core.oidc import HQSessionRefresh
from hq.platform.core.testing import operator


# A session whose ID token has aged out, as every one signed in here starts.
@modify_settings(MIDDLEWARE={"append": "hq.platform.core.oidc.HQSessionRefresh"})
class RenewalTests(TestCase):
    def setUp(self):
        operator(self.client)

    def test_a_background_request_is_sent_to_the_page_it_serves_and_records_nothing(self):
        # A page's own request, and its live stream, which can carry only what the browser says.
        page = "http://testserver/infrastructure/connections/?kind=dns"
        fetched, streamed = {"X-Requested-With": "XMLHttpRequest"}, {"Sec-Fetch-Mode": "cors"}
        # Another site's page, or none, sends it home.
        for headers, serves in (
            (fetched | {"Referer": page}, "/infrastructure/connections/?kind=dns"),
            (streamed | {"Referer": page}, "/infrastructure/connections/?kind=dns"),
            (fetched | {"Referer": "https://evil.example.net/x"}, "/"),
            (fetched, "/"),
        ):
            with self.subTest(headers):
                response = self.client.get("/api/count/", headers=headers)

                self.assertEqual(response.status_code, 403)
                self.assertEqual(response["refresh_url"], serves)
                self.assertNotIn("oidc_states", self.client.session)

    def test_a_page_the_operator_opened_renews_and_returns_to_itself(self):
        response = self.client.get("/projects/?q=hq", headers={"Sec-Fetch-Mode": "navigate"})

        self.assertTrue(response["Location"].startswith(settings.OIDC_OP_AUTHORIZATION_ENDPOINT))
        self.assertEqual(len(self.client.session["oidc_states"]), 1)
        self.assertEqual(self.client.session["oidc_login_next"], "/projects/?q=hq")

    def test_a_prefetched_page_does_not_renew(self):
        response = self.client.get("/projects/", headers={"Sec-Purpose": "prefetch"})

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("oidc_states", self.client.session)

    def test_the_probes_never_renew(self):
        exempt = HQSessionRefresh(lambda request: HttpResponse()).exempt_urls
        self.assertLessEqual({"/health/live/", "/health/ready/"}, exempt)


@override_settings(
    ALLOWED_HOSTS=["hq.example.com"],
    AUTHENTICATION_BACKENDS=["hq.platform.core.oidc.HQOIDCAuthenticationBackend"],
)
class RenamedBackendTests(SimpleTestCase):
    """A session from before a backend was renamed ends; it is not an error."""

    def request(self, backend):
        request = RequestFactory().get("/", secure=True, HTTP_HOST="hq.example.com")
        request.session = SessionStore()
        request.session["_auth_user_id"] = "1"
        request.session["_auth_user_backend"] = backend
        request.session["oidc_id_token_expiration"] = 0
        # What Django's own middleware makes of a backend it does not have.
        request.user = AnonymousUser()
        return request

    def test_a_session_naming_a_backend_that_is_gone_is_ended(self):
        request = self.request("core.oidc.HQOIDCAuthenticationBackend")
        # The real refresh, which imports whatever backend the session names.
        HQSessionRefresh(lambda request: HttpResponse()).process_request(request)
        self.assertNotIn("_auth_user_backend", request.session)
        self.assertNotIn("_auth_user_id", request.session)

    def test_a_session_naming_the_current_backend_is_kept(self):
        request = self.request("hq.platform.core.oidc.HQOIDCAuthenticationBackend")
        with mock.patch("mozilla_django_oidc.middleware.SessionRefresh.process_request", return_value=None):
            HQSessionRefresh(lambda request: HttpResponse()).process_request(request)
        self.assertEqual(request.session["_auth_user_id"], "1")


class ExpiredSessionPurgeTests(TestCase):
    """A session row outlives its expiry until the daily job deletes it."""

    def test_the_scheduled_job_deletes_sessions_past_their_expiry(self):
        from datetime import timedelta

        from django.contrib.sessions.models import Session
        from django.utils import timezone

        from hq.platform.application.outbound_work import run_for_host

        now = timezone.now()
        Session.objects.create(session_key="expired", session_data="", expire_date=now - timedelta(hours=1))
        Session.objects.create(session_key="current", session_data="", expire_date=now + timedelta(hours=1))

        answer = run_for_host("sessions.clear")

        self.assertEqual(answer["state"], "succeeded")
        self.assertEqual(list(Session.objects.values_list("session_key", flat=True)), ["current"])
