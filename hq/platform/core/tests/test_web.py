"""The web shell's gate: who gets in, the security boundary, protected files and what every response carries."""

import json
import re
import tempfile
from itertools import cycle
from pathlib import Path
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.staticfiles.storage import staticfiles_storage
from django.core.management import call_command
from django.db import connection
from django.test import Client, RequestFactory, TestCase, override_settings

from hq.platform.application.markup_testing import elements, text, texts
from hq.platform.application.request import context as request_context
from hq.platform.core import middleware
from hq.platform.core.audit import record_event
from hq.platform.core.error_views import server_error
from hq.platform.core.log_lines import LineFormatter
from hq.platform.core.testing import operator

User = get_user_model()


class AuthGateTests(TestCase):
    @patch("hq.platform.core.health_views.collected", return_value=True)
    def test_health_probes_are_anonymous_and_operational(self, _collected):
        live = self.client.get("/health/live/")
        ready = self.client.get("/health/ready/")

        self.assertEqual((live.status_code, live.json()), (200, {"status": "ok"}))
        self.assertEqual((ready.status_code, ready.json()["status"]), (200, "ok"))
        # A subset: an extension's own check is no concern of the host's here.
        self.assertLessEqual({"database", "migrations", "storage", "assets"}, ready.json()["checks"].keys())

    @override_settings(MEDIA_ROOT=Path("/path/that/does/not/exist"))
    def test_readiness_fails_closed_when_required_storage_is_missing(self):
        response = self.client.get("/health/ready/")

        answer = response.json()
        self.assertEqual(
            (response.status_code, answer["status"], answer["checks"]["storage"]), (503, "unavailable", False)
        )

    def test_readiness_fails_closed_without_collected_assets(self):
        """A start collects nothing, so an image built without its assets is
        not ready, and names an asset plainly. Once collected, no static URL on the shell is plain."""

        with (
            tempfile.TemporaryDirectory() as root,
            override_settings(
                DEBUG=False,
                STATIC_LIVE=False,
                STATIC_ROOT=root,
                STORAGES={
                    **settings.STORAGES,
                    "staticfiles": {
                        **settings.STORAGES["staticfiles"],
                        "BACKEND": "hq.platform.core.static.HashedStaticStorage",
                    },
                },
            ),
        ):
            empty = self.client.get("/health/ready/")
            plain = staticfiles_storage.url("css/app.css")
            call_command("collectstatic", interactive=False, verbosity=0)
            collected = self.client.get("/health/ready/")
            shell = self.client.get("/accounts/login/").content.decode()
            modes = {path.stat().st_mode & 0o777 for path in Path(root).rglob("*") if path.is_file()}

        self.assertEqual((empty.status_code, empty.json()["checks"]["assets"]), (503, False))
        self.assertEqual(plain, "/static/css/app.css")
        self.assertEqual((collected.status_code, collected.json()["checks"]["assets"]), (200, True))
        # Root collects into the image and another account serves from it.
        self.assertEqual(modes, {0o644})
        assets = re.findall(r'/static/([^"?]+)', shell)
        self.assertTrue(assets)
        for asset in assets:
            with self.subTest(asset=asset):
                self.assertRegex(asset, r"\.[0-9a-f]{12}\.\w+$")

    @override_settings(STATIC_LIVE=True)
    @patch("hq.platform.core.health_views.collected", return_value=True)
    def test_a_database_short_of_a_migration_or_never_migrated_is_not_ready(self, _collected):
        # SQLite's DDL is transactional, so the test's rollback restores it.
        for change in (
            "DELETE FROM django_migrations WHERE id = (SELECT max(id) FROM django_migrations)",
            "ALTER TABLE django_migrations RENAME TO django_migrations_away",
        ):
            with self.subTest(change):
                with connection.cursor() as cursor:
                    cursor.execute(change)
                response = self.client.get("/health/ready/")

                self.assertEqual((response.status_code, response.json()["checks"]["migrations"]), (503, False))

    def _taking(self, ms: float):
        """The request middleware's clock read as each request taking ``ms``,
        so which log a request writes never rests on the machine's load."""

        clock = cycle((100.0, 100.0 + ms / 1000))
        return patch.object(middleware, "monotonic", lambda: next(clock))

    def test_a_request_is_timed_once_and_logged_by_how_long_it_took(self):
        slow = float(middleware.SLOW_REQUEST_MS)
        for path, taken, logged in (
            # The log names the page, never what was sent to it.
            ("/accounts/login/?next=/search/", 12.5, ("INFO", "request completed")),
            ("/health/live/", slow, ("WARNING", "slow request")),
            # A probe answered in time says nothing.
            ("/health/live/", 12.5, None),
        ):
            logs = self.assertLogs if logged else self.assertNoLogs
            with self.subTest(path, taken=taken), self._taking(taken), logs("severino.request", "INFO") as seen:
                response = self.client.get(path)
            # One measurement: the header and the access log cannot disagree.
            self.assertRegex(response["Server-Timing"], r"^app;dur=\d+(\.\d+)?$")
            if logged:
                (record,) = [record for record in seen.records if getattr(record, "event", "") == "http.request"]
                self.assertEqual(
                    (record.levelname, record.getMessage(), record.path), (*logged, path.partition("?")[0])
                )
                self.assertEqual(response["Server-Timing"], f"app;dur={record.duration_ms}")

    def test_a_slow_request_s_line_names_what_it_derived_and_nothing_it_was_asked(self):
        operator(self.client)
        with self._taking(float(middleware.SLOW_REQUEST_MS)), self.assertLogs("severino.request", "WARNING") as seen:
            response = self.client.get("/", {"month": "2026-01"})

        line = json.loads(LineFormatter().format(seen.records[-1]))
        timed = re.findall(r'ran;desc="([^"]+)"', response["Server-Timing"])
        # The header is held to what a proxy's buffer takes; the line names them all.
        self.assertEqual(len(timed), middleware.TIMED_DERIVATIONS)
        self.assertLess(set(timed), set(line["ran"]))
        self.assertNotIn("2026-01", json.dumps(line))

    def test_a_refusal_says_what_a_reader_can_use_and_none_of_hqs_internals(self):
        request = RequestFactory().get("/calendar/")
        self.assertEqual(server_error(request).status_code, 500)
        # A 500 gives the request id its log carries.
        request.request_id = "0123abcd"
        self.assertIn("0123abcd", texts(server_error(request).content.decode(), "code"))

        client = Client(enforce_csrf_checks=True)
        client.force_login(operator(username="reader"))
        stale = client.post("/theme/", {"theme": "dark"})
        self.assertEqual(stale.status_code, 403)
        self.assertNotIn("CSRF", text(stale))


class SecurityBoundaryTests(TestCase):
    def test_an_audit_row_names_who_the_bound_request_signed_in(self):
        auditor = User.objects.create_user("example-auditor")
        signed = RequestFactory().get("/")
        signed.user = auditor
        anonymous = RequestFactory().get("/")
        anonymous.user = AnonymousUser()

        for request, expected in ((signed, auditor), (anonymous, None), (None, None)):
            with self.subTest(request=request):
                with request_context.bind(request):
                    row = record_event(action="example.read", required=True)
                self.assertEqual(row.user, expected)


class CompressedResponseTests(TestCase):
    """A page big enough to compress reaches the server in the smallest coding
    the client takes, with one Content-Length that is the encoded body's: h11
    refuses a response carrying two, which would be a 502 on every large page."""

    def _fetch(self, accepted):
        import httpx2

        from hq.config.asgi import application

        async def fetch():
            transport = httpx2.ASGITransport(app=application, client=("100.64.0.10", 50000))
            async with (
                httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client,
                client.stream("GET", "/accounts/login/", headers={"Accept-Encoding": accepted}) as response,
            ):
                # As sent, not as the client would decode it.
                return response, b"".join([chunk async for chunk in response.aiter_raw()])

        return async_to_sync(fetch)()

    def test_a_large_page_arrives_compressed_with_one_length(self):
        import gzip

        import brotli

        # A browser's header over HTTPS, then a client of gzip alone, then none.
        for accepted, coding, decoded in (
            ("gzip, deflate, br, zstd", "br", brotli.decompress),
            ("gzip", "gzip", gzip.decompress),
            ("identity", None, bytes),
        ):
            with self.subTest(accepted=accepted):
                response, sent = self._fetch(accepted)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers.get("content-encoding"), coding)
                self.assertIn("Accept-Encoding", response.headers["vary"])
                self.assertEqual(len(response.headers.get_list("content-length")), 1)
                self.assertEqual(int(response.headers["content-length"]), len(sent))
                self.assertTrue(elements(decoded(sent).decode(), "form"))
