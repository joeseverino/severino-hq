"""The access boundary, asserted rather than assumed.

Every test here fails closed. The properties they pin: every route
authenticates, sign-in is rate limited, a page tells the browser what it may
do, are ones whose loss is invisible in review of the change that causes it.
Who is served at all, and whose forwarded header is believed:
test_forwarded_caller.
"""

import re
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from django.conf import settings
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import Resolver404, resolve, reverse
from django.urls.resolvers import RoutePattern
from django.utils import timezone

from hq.platform.application.routes import routed
from hq.platform.core import speculation
from hq.platform.core.audit import stamped
from hq.platform.core.hashers import Argon2PasswordHasher
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import operator
from hq.platform.core.write_bounds import declared

TAILNET = "100.64.0.1"
SSO_ALONE = override_settings(
    SEVERINO_OIDC_ENABLED=True,
    SEVERINO_PASSWORD_LOGIN_ENABLED=False,
    AUTHENTICATION_BACKENDS=["hq.platform.core.oidc.HQOIDCAuthenticationBackend"],
)
BREAK_GLASS = override_settings(
    SEVERINO_OIDC_ENABLED=True,
    SEVERINO_PASSWORD_LOGIN_ENABLED=True,
    AUTHENTICATION_BACKENDS=[
        "hq.platform.core.oidc.HQOIDCAuthenticationBackend",
        "django.contrib.auth.backends.ModelBackend",
    ],
)


class PasswordSignInTests(TestCase):
    """Guessing has to get expensive, and the evidence has to agree."""

    PASSWORD = "correct-horse"

    def attempt(self, username="joe", ip=TAILNET, password="wrong"):
        sent = {"username": username, "password": password}
        # A visitor of its own each time, so what one answer signs in never answers the next.
        self.client = Client(REMOTE_ADDR=ip)
        return self.client.post("/accounts/login/", sent)

    def assert_answered(self, response, status):
        self.assertEqual(response.status_code, status)
        self.assertEqual("_auth_user_id" in self.client.session, status == 302)

    def test_five_failures_by_one_account_or_from_one_source_close_the_form(self):
        for name in ("joe", "kim", "sam"):
            operator(username=name, password=self.PASSWORD)
        for case, guesses, last in (
            # A lock the real password opens is not a lock.
            ("one account from one source", [("joe", TAILNET)] * 5, ("joe", TAILNET)),
            ("many accounts from one source", [(f"user{n}", "100.64.0.2") for n in range(5)], ("kim", "100.64.0.2")),
            (
                "one account from many sources",
                [("sam", f"100.64.0.{n}") for n in range(10, 15)],
                ("sam", "100.64.0.99"),
            ),
        ):
            with self.subTest(case):
                for username, ip in guesses:
                    self.assert_answered(self.attempt(username, ip), 200)
                closed = self.attempt(*last, password=self.PASSWORD)
                self.assert_answered(closed, 429)
                # The form's own words: the page's random token could spell a name.
                (said,) = closed.context["form"].non_field_errors()
                self.assertIn("too many failed", said.lower())
                self.assertNotIn(last[0], said.lower())
        first = AuditLog.objects.filter(action=AuditLog.Action.LOGIN_FAILED).earliest("pk")
        self.assertEqual((first.metadata["username"], first.metadata["ip"]), ("joe", TAILNET))

    def test_the_form_opens_again_with_time_or_where_the_throttle_is_off(self):
        operator(username="joe", password=self.PASSWORD)
        with stamped(lambda *_: {"created_at": timezone.now() - timezone.timedelta(hours=2)}):
            for _ in range(5):
                self.attempt()
        self.assert_answered(self.attempt(password=self.PASSWORD), 302)

        with override_settings(SEVERINO_LOGIN_MAX_ATTEMPTS=0):
            for _ in range(8):
                self.attempt()
            self.assert_answered(self.attempt(password=self.PASSWORD), 302)

    def test_a_password_is_refused_where_the_provider_alone_signs_people_in(self):
        """A hidden form is not a closed one, until the operator opens it again."""

        operator(username="joe", password=self.PASSWORD)
        for case, mode, status in (("single sign-on alone", SSO_ALONE, 403), ("break glass", BREAK_GLASS, 302)):
            with self.subTest(case), mode:
                self.assert_answered(self.attempt(password=self.PASSWORD), status)

    def test_a_corrupt_hash_is_a_password_that_does_not_match(self):
        hasher = Argon2PasswordHasher()
        for corrupt in ("argon2$garbage", "argon2$argon2id$v=19$m=102400,t=2,p=8$bad"):
            with self.subTest(corrupt=corrupt):
                self.assertFalse(hasher.verify(self.PASSWORD, corrupt))
                self.assertFalse(hasher.must_update(corrupt))


@SSO_ALONE
class SingleSignOnPageTests(TestCase):
    def test_signing_in_goes_straight_to_the_provider_with_the_page_asked_for(self):
        response = self.client.get("/accounts/login/?next=/expenses/")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"{reverse('oidc_authentication_init')}?next=%2Fexpenses%2F")

    def test_a_failed_sign_in_and_a_sign_out_each_stop_on_the_page(self):
        """Bounced back, a failure would loop and a sign-out would appear to do nothing."""

        session = self.client.session
        session["oidc_failure"] = "Pocket ID refused HQ's client credentials."
        session.save()
        for query, said in (("sso_failed", "refused HQ&#x27;s client credentials."), ("signed_out", "signed out")):
            with self.subTest(query=query):
                response = self.client.get(f"/accounts/login/?{query}=1")

                self.assertContains(response, said)
                self.assertContains(response, f'href="{reverse("oidc_authentication_init")}')


def _routes():
    """Every leaf route in the composed URLconf, with its view."""

    return ((route.path.removeprefix("/"), route.pattern.callback) for route in routed())


# What answers without a session, by path prefix. The reviewed list the
# sweep below holds every route to; nothing at runtime reads it.
PUBLIC_SURFACE = (
    "/health/",  # container probes, which cannot sign in
    "/accounts/login/",
    "/accounts/logout/",
    "/oidc/",  # the SSO handshake itself
    "/api/v2/",  # bearer-token authenticated, tested above; /api/docs/ is a page
    # A browser reporting a refused policy sends no credentials, so requiring a
    # session here would silence the reports that matter most: the ones from
    # the sign-in page. It stores nothing it was not sent and answers 204.
    "/csp-report/",
    # Icons a browser asks for at the root whatever the page links, on the
    # sign-in page too: each a redirect to a public static file.
    "/favicon.ico",
    "/apple-touch-icon.png",
    "/apple-touch-icon-precomposed.png",
)

# A value each URL converter accepts, so a parameterized route can be asked for.
_CONVERTER_SAMPLES = {
    "IntConverter": "1",
    "StringConverter": "sample",
    "SlugConverter": "sample",
    "PathConverter": "sample",
    "UUIDConverter": "00000000-0000-0000-0000-000000000000",
}


def _sample(pattern) -> str:
    if isinstance(pattern, RoutePattern):
        return re.sub(
            r"<(?:\w+:)?(\w+)>",
            lambda m: _CONVERTER_SAMPLES[type(pattern.converters[m.group(1)]).__name__],
            str(pattern),
        )
    regex = pattern._regex.lstrip("^").rstrip("$").replace("\\Z", "")
    # A group of alternatives takes its first; any other group, a word.
    regex = re.sub(
        r"\(\?P<\w+>([^()]*)\)",
        lambda m: m.group(1).split("|")[0] if "|" in m.group(1) else "sample",
        regex,
    )
    return regex.replace("\\", "")


def _sampled_routes():
    """Every leaf route as a path that should resolve to it, with its view."""

    for route in routed():
        mounts = "".join(_sample(mount.pattern) for mount in route.mounts)
        yield "/" + mounts + _sample(route.pattern.pattern), route.pattern.callback


def _sent_to_sign_in(response, view) -> bool:
    """A redirect to sign in, carrying where to come back to."""

    if response.status_code != 302:
        return False
    location = urlsplit(response["Location"])
    sign_in = {settings.LOGIN_URL, str(getattr(view, "login_url", "") or settings.LOGIN_URL)}
    return location.path in sign_in and "next=" in location.query


class RouteExposureTests(TestCase):
    """No route reaches production unauthenticated by accident."""

    def test_a_route_with_no_session_check_declares_who_may_call_it_and_what_it_writes(self):
        """A view added to the API without its decorator is served to anybody
        who can reach the port, and one open to a stranger that says nothing of
        what it writes has no bound on it. A page mounted under /api/ that keeps
        the login redirect (the reference at /api/docs/) is a page like any other."""

        unguarded = [
            route
            for route, view in _routes()
            if route.startswith("api/")
            and getattr(view, "login_required", True) is False
            and not callable(getattr(getattr(view, "__hq_requires__", None), "check", None))
        ]
        self.assertEqual(unguarded, [], f"API routes served without declaring who may call them: {unguarded}")
        self.assertEqual(
            sorted(route for route, view in speculation.sessionless_views() if not declared(view)),
            [],
            "A route that answers without a session declares what it writes where it is defined: "
            "@writes(NOTHING), or @writes(<the Bound that holds it>) from hq.platform.core.write_bounds.",
        )

    def test_only_the_reviewed_surface_answers_without_a_session(self):
        """Every route in the composed URLconf, asked for without a session.

        A change detector, on purpose: a route is public exactly when its path
        falls under PUBLIC_SURFACE, and every other route sends a stranger to
        sign in. Widening what the public may reach should be a deliberate
        edit to that list with a reason attached, not a side effect.
        """

        client = Client(raise_request_exception=False)
        wrong, asked = [], 0
        for path, view in _sampled_routes():
            try:
                if resolve(path).func is not view:
                    continue  # shadowed by an earlier route; nothing reaches it
            except Resolver404:
                wrong.append(f"{path}: the sample does not resolve")
                continue
            asked += 1
            response = client.get(path, REMOTE_ADDR="127.0.0.1")
            if _sent_to_sign_in(response, view) == path.startswith(PUBLIC_SURFACE):
                wrong.append(f"{path}: {response.status_code} {response.get('Location', '')}")
        self.assertEqual(wrong, [])
        self.assertGreater(asked, 100)


class StaticFilesTests(SimpleTestCase):
    """An asset is compressed once, when it is collected, and that copy is
    what is sent. Served live, the source tree answers and nothing is kept."""

    HASHED = "/app.0123456789ab.css"
    PINNED = "public, max-age=31536000, immutable"
    BODY = "body { color: red }\n" * 200
    # Not BODY compressed: what arrives shows which file was read.
    COPY = "the brotli copy"
    EDITED = "the source, edited"

    def fetch(self, path, accepted="identity", *, method="GET", live=False, copies=True, held=""):
        import gzip
        import os

        import brotli
        import httpx2
        from asgiref.sync import async_to_sync
        from starlette.applications import Starlette
        from starlette.routing import Mount

        from hq.platform.core.static import CachedStaticFiles

        async def request(root):
            # Mounted, as production mounts it, so a refusal is a response.
            app = Starlette(routes=[Mount("/", app=CachedStaticFiles(directory=root))])
            headers = {"Accept-Encoding": accepted, **({"If-None-Match": held} if held else {})}
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                return await client.request(method, path, headers=headers)

        manifest = SimpleNamespace(hashed_files={"app.css": self.HASHED.removeprefix("/")})
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as source:
            Path(source, "app.css").write_text(self.EDITED, encoding="utf-8")
            for name in ("app.css", self.HASHED.removeprefix("/")):
                Path(root, name).write_text(self.BODY, encoding="utf-8")
                # Beside a gzip copy collectstatic no longer writes, which is never sent.
                Path(root, f"{name}.gz").write_bytes(gzip.compress(b"an older copy", mtime=0))
                if copies:
                    Path(root, f"{name}.br").write_bytes(brotli.compress(self.COPY.encode()))
            for written in Path(root).iterdir():
                # A validator is the file's time and size: the same in every scratch tree.
                os.utime(written, (1_700_000_000, 1_700_000_000))
            with (
                override_settings(STATIC_LIVE=live, STATICFILES_DIRS=[source]),
                patch("hq.platform.core.static.staticfiles_storage", manifest),
            ):
                return async_to_sync(request)(root)

    def test_what_each_request_is_sent_and_how_long_it_is_kept(self):
        taken = "gzip, deflate, br, zstd"
        for case, path, asked, body, coding, kept in (
            ("the copy", self.HASHED, {"accepted": taken}, self.COPY, "br", self.PINNED),
            ("no brotli taken", self.HASHED, {"accepted": "gzip"}, self.BODY, None, self.PINNED),
            ("no copy written", self.HASHED, {"accepted": taken, "copies": False}, self.BODY, None, self.PINNED),
            ("a name that may change", "/app.css", {"accepted": "br"}, self.COPY, "br", "public, max-age=3600"),
            ("served live", "/app.css", {"accepted": taken, "live": True}, self.EDITED, None, "no-cache"),
        ):
            with self.subTest(case):
                response = self.fetch(path, **asked)
                headers = response.headers

                self.assertEqual((response.status_code, response.text), (200, body))
                self.assertEqual((headers.get("content-encoding"), headers["cache-control"]), (coding, kept))
                for header, said in (
                    # One name has a compressed representation whether or not this one is it.
                    ("vary", None if "live" in asked else "Accept-Encoding"),
                    ("content-type", "text/css; charset=utf-8"),
                    # This mount is above the middleware that says these for every other response.
                    ("x-content-type-options", "nosniff"),
                    ("cross-origin-resource-policy", "same-origin"),
                ):
                    with self.subTest(case, header=header):
                        self.assertEqual(headers.get(header), said)

    def test_each_representation_is_revalidated_as_itself(self):
        plain, copy = (self.fetch(self.HASHED, accepted).headers["etag"] for accepted in ("identity", "br"))
        self.assertNotEqual(plain, copy)

        again = self.fetch(self.HASHED, "br", held=copy)

        self.assertEqual((again.status_code, again.content), (304, b""))
        self.assertEqual((again.headers["vary"], again.headers["cache-control"]), ("Accept-Encoding", self.PINNED))
        self.assertEqual(self.fetch(self.HASHED, "br", held=plain).status_code, 200)

    def test_an_asset_that_is_not_there_and_a_write_are_refused_whatever_is_taken(self):
        for accepted in ("br", "identity"):
            with self.subTest(accepted=accepted):
                self.assertEqual(self.fetch("/absent.css", accepted).status_code, 404)
                self.assertEqual(self.fetch("/app.css", accepted, method="POST").status_code, 405)

    def test_which_codings_a_request_takes(self):
        from hq.platform.core.static import acceptable_codings

        cases = {
            True: ("br", "BR", "br;q=0.5, gzip", "*", "gzip;q=0, *;q=1", "zstd, *;q=0.1", "gzip;q=1, br;q=0.1"),
            False: ("", "gzip", "br;q=0", "br;q=nonsense", "xbr, brotli", "*;q=1, br;q=0", "*;q=0", "gzip, br; q=0.0"),
        }
        for takes, headers in cases.items():
            for header in headers:
                with self.subTest(header=header):
                    scope = {"type": "http", "headers": [(b"accept-encoding", header.encode())]}
                    self.assertEqual(acceptable_codings(scope), ["br"] if takes else [])
        self.assertEqual(acceptable_codings({"type": "http", "headers": []}), [])


class BrowserBoundaryTests(TestCase):
    """What HQ tells the browser it may do with a page holding credentials."""

    def test_each_page_tells_the_browser_what_it_may_do(self):
        response = self.client.get("/accounts/login/")

        policy = f"{response['Content-Security-Policy']};"
        for directive in (
            "default-src 'self';",
            "style-src-elem 'self';",
            "frame-ancestors 'none';",
            "object-src 'none';",
            "report-uri /csp-report/;",
            # Exactly one policy name, where a response body becomes markup, and
            # no duplicates: injected script may not make a second one. No script
            # needs the directive to work, so its loss would show nowhere else.
            "require-trusted-types-for 'script';",
            "trusted-types hq-fragment;",
        ):
            with self.subTest(directive=directive):
                self.assertIn(directive, policy)
        # A script comes only from a tag HQ rendered.
        self.assertRegex(policy, r"script-src 'nonce-[^']+' 'strict-dynamic' 'self';")
        # The one relaxation, so a second joins it only here: Safari reports a violation for every
        # ``<select>`` without it (webkit.org/b/327212), and HQ writes no style attribute.
        relaxed = [directive.split()[0] for directive in policy.split(";") if "'unsafe-" in directive]
        self.assertEqual(relaxed, ["style-src-attr"])
        for header, said in (
            ("Reporting-Endpoints", 'csp="/csp-report/"'),
            ("Permissions-Policy", "camera=()"),
            ("Cross-Origin-Resource-Policy", "same-origin"),
        ):
            with self.subTest(header=header):
                self.assertIn(said, response[header])

    @override_settings(SECURE_SSL_REDIRECT=True, SECURE_SSL_HOST="hq.example.com")
    def test_the_plain_port_is_no_second_front_door_but_to_the_containers_probe(self):
        response = self.client.get("/accounts/login/")

        self.assertEqual((response.status_code, response["Location"]), (301, "https://hq.example.com/accounts/login/"))
        # The probe asks the raw port from inside its own network namespace.
        self.assertEqual(self.client.get("/health/live/").status_code, 200)


class SafeNextTests(SimpleTestCase):
    """Where `next` may send a caller: back to this host, and within a scope when one is given."""

    def test_what_is_honored_and_what_falls_back(self):
        from hq.platform.application.security import safe_next

        for next_, asked, honored in (
            ("/calendar/2026/", {}, True),
            ("/calendar/2026/", {"scope": "/calendar/"}, True),
            ("/expenses/", {"scope": "/calendar/"}, False),
            ("/expenses/", {"method": "post"}, True),
            ("https://example.net/calendar/", {"scope": "/calendar/"}, False),
            ("//example.net/calendar/", {}, False),
            ("https://example.net/", {}, False),
            ("", {}, False),
            ("http://testserver/expenses/", {"secure": True}, False),
            ("https://testserver/expenses/", {"secure": True}, True),
        ):
            with self.subTest(next=next_, **asked):
                make = getattr(RequestFactory(), asked.get("method", "get"))
                request = make("/", {"next": next_}, secure=asked.get("secure", False))
                gone = safe_next(request, fallback="/fallback/", scope=asked.get("scope", ""))
                self.assertEqual(gone, next_ if honored else "/fallback/")

    def test_the_page_a_form_was_opened_from(self):
        from hq.platform.application.security import opened_from

        form, other, page = "/expenses/new/", "/projects/new/", "/projects/?page=2"
        for why, referer, back, asked in (
            ("a page", page, page, {}),
            ("another site", "https://example.net/projects/", "", {}),
            ("an address of another host once its own is cut", "http://testserver//example.net/", "", {}),
            ("the form itself, reloaded or opened from its own link", form, "", {}),
            ("the form itself, which says where it was opened from", f"{form}?next=/projects/", "/projects/", {}),
            ("another form, which it would lead round to", other, "", {}),
            ("another form, which says where it was opened from", f"{other}?next=/projects/", "/projects/", {}),
            ("what its address says first", "/projects/", "/", {"next": "/"}),
            ("another form its address names", "/projects/", other, {"next": other}),
            ("a page whose form shows it again", "/agents/", "/agents/", {}),
            ("a record that is gone", "/expenses/7/", "", {"gone": ["/expenses/7/"]}),
            ("a page of a record that is gone", "/expenses/7/history/", "", {"gone": ["/expenses/7/"]}),
            ("the page of a record beside it", "/expenses/70/", "/expenses/70/", {"gone": ["/expenses/7/"]}),
            ("the part of its page a Referer drops", page, f"{page}#list", {"home": "/projects/#list"}),
            ("the page it is drawn on", "/projects/", form, {"home": form}),
        ):
            with self.subTest(why):
                sent = {"next": asked["next"]} if "next" in asked else {}
                referer = referer if "//" in referer else f"http://testserver{referer}"
                request = RequestFactory().get(form, sent, headers={"referer": referer})
                self.assertEqual(opened_from(request, asked.get("home", ""), gone=asked.get("gone", ())), back)

    def test_a_form_page_says_where_it_was_opened_from_in_each_address_of_a_form(self):
        from hq.platform.application.security import as_opened

        form, other, page = "/expenses/new/", "/projects/new/", "/projects/"
        for at, address, links in (
            (form, "", f"{form}?next=%2Fprojects%2F"),
            (form, other, f"{other}?next=%2Fprojects%2F"),
            (form, f"{other}?next=/", f"{other}?next=/"),
            (form, page, page),
            ("/expenses/", other, other),
        ):
            with self.subTest(at=at, address=address):
                request = RequestFactory().get(at, headers={"referer": f"http://testserver{page}"})
                self.assertEqual(as_opened(request, address), links)
