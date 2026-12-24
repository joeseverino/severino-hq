"""A person's picture: fetched from the provider's own origin, kept, and served only to them."""

from datetime import timedelta
from unittest import mock

import httpx2
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from hq.platform.application.markup_testing import Element, within
from hq.platform.core.models import AuditLog, Avatar
from hq.platform.core.oidc import SIGNED_IN_SESSION_KEY, HQOIDCAuthenticationBackend
from hq.platform.core.testing import operator

from .. import avatars
from ..avatars import MAX_BYTES, SESSION_KEY, fetch_picture, picture_allowed, remember_avatar
from ..derivation_testing import frozen

ISSUER = "https://sso.example.test"
PICTURE = f"{ISSUER}/api/users/1/profile-picture.png"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32


class FetchTests(SimpleTestCase):
    """The provider is answered at httpx2's transport, so redirects, headers and
    streaming are the client's own."""

    def _fetch(self, *replies: httpx2.Response):
        asked: list[httpx2.Request] = []

        def answer(_transport, request):
            asked.append(request)
            return replies[len(asked) - 1]

        with mock.patch.object(httpx2.HTTPTransport, "handle_request", answer):
            return fetch_picture(PICTURE), asked

    def test_only_the_providers_own_origin_is_asked(self):
        for issuer in (ISSUER, f"{ISSUER}:443", ISSUER.upper()):
            with self.subTest(issuer):
                self.assertTrue(picture_allowed(PICTURE, issuer))
        for nobody in ("", "https://", "https://[sso", f"{ISSUER}:port", "https://sso.exam ple.test"):
            with self.subTest(nobody):
                self.assertFalse(picture_allowed(PICTURE, nobody))
        for elsewhere in (
            "https://evil.example.test/a.png",
            "http://sso.example.test/a.png",
            "https://sso.example.test:8443/a.png",
            "https://sso.example.test.evil.test/a.png",
            "https://sso.example.test@evil.test/a.png",
            "file:///etc/passwd",
            "//sso.example.test/a.png",
            "http://169.254.169.254/latest/meta-data/",
            "",
        ):
            with self.subTest(elsewhere):
                self.assertFalse(picture_allowed(elsewhere, ISSUER))

    def test_a_redirect_is_not_followed_and_is_no_picture(self):
        moved = httpx2.Response(302, headers={"Location": "https://evil.example.test/a.png"})
        fetched, asked = self._fetch(moved, httpx2.Response(200, content=PNG))

        self.assertIsNone(fetched)
        self.assertEqual([str(request.url) for request in asked], [PICTURE])

    def test_only_an_image_is_kept_as_what_its_bytes_say_it_is(self):
        self.assertEqual(self._fetch(httpx2.Response(200, content=JPEG))[0], ("image/jpeg", JPEG))
        for body in (b"<svg xmlns='http://www.w3.org/2000/svg'><script/></svg>", b"<html>", b""):
            with self.subTest(body):
                self.assertIsNone(self._fetch(httpx2.Response(200, content=body))[0])

    def test_a_file_past_the_limit_is_not_kept_and_no_more_of_it_is_read(self):
        sent = []

        def endless():
            while True:
                sent.append(PNG)
                yield PNG

        self.assertIsNone(self._fetch(httpx2.Response(200, content=endless()))[0])
        self.assertLessEqual(len(sent) * len(PNG), MAX_BYTES + 2 * len(PNG))


class RememberAvatarTests(TestCase):
    def test_the_kept_picture_is_fetched_once_a_day_and_recorded_only_when_it_changes(self):
        user, now = operator(username="op"), timezone.now()

        def remember(days, *, url=PICTURE, fetched=("image/png", PNG)):
            """Whether the picture was fetched, the digest answered, and what is kept and recorded since."""

            with (
                frozen(now + timedelta(days=days, minutes=1)),
                mock.patch.object(avatars, "fetch_picture", return_value=fetched) as fetch,
            ):
                digest = remember_avatar(user, url, issuer=ISSUER)
            kept = Avatar.objects.filter(user=user).first()
            self.assertEqual(digest, kept.digest if kept else "")
            recorded = AuditLog.objects.filter(object_type="Avatar").count()
            return fetch.called, kept and bytes(kept.image), recorded

        # From elsewhere, it is never asked for.
        self.assertEqual(remember(0, url="https://evil.example.test/a.png"), (False, None, 0))
        self.assertEqual(remember(0), (True, PNG, 1))
        self.assertEqual(remember(0), (False, PNG, 1), "a renewed session")
        self.assertEqual(remember(1), (True, PNG, 1), "unchanged a day on")
        self.assertEqual(remember(3, fetched=None), (True, PNG, 1), "a fetch that failed")
        self.assertEqual(remember(5, fetched=("image/jpeg", JPEG)), (True, JPEG, 2), "a new one")
        fetched, kept, _recorded = remember(5, url="")
        self.assertEqual((fetched, kept), (False, None), "a provider that names none")


class SignInTests(TestCase):
    """The backend's part: the session learns which picture, and nothing here stops a sign-in."""

    def setUp(self):
        self.user = operator(username="op")
        self.backend = HQOIDCAuthenticationBackend()
        self.backend.request = mock.Mock(session={})
        self.backend._userinfo = {"picture": PICTURE}
        self.enterContext(self.settings(OIDC_ISSUER=ISSUER))

    def test_the_session_is_told_which_picture_fetched_with_no_credential(self):
        with mock.patch.object(
            httpx2.HTTPTransport, "handle_request", return_value=httpx2.Response(200, content=PNG)
        ) as sent:
            self.backend._remember_picture(self.user)

        self.assertEqual(self.backend.request.session[SESSION_KEY], Avatar.objects.get().digest)
        self.assertNotIn("Authorization", sent.call_args.args[0].headers)

        self.backend._userinfo = {}
        self.backend._remember_picture(self.user)
        self.assertNotIn(SESSION_KEY, self.backend.request.session)

    def test_a_picture_that_breaks_does_not_break_the_sign_in(self):
        self.backend.request.session[SESSION_KEY] = "kept"
        with mock.patch.object(avatars, "fetch_picture", side_effect=RuntimeError("anything")):
            self.backend._remember_picture(self.user)

        self.assertEqual(self.backend.request.session[SESSION_KEY], "kept")


class DrawnTests(TestCase):
    def setUp(self):
        self.user = operator(self.client, "op")

    def _menu(self, **session) -> list[Element]:
        held = self.client.session
        held.update(session)
        held.save()
        return within(self.client.get(reverse("connection")), "class", "user-menu")

    def test_a_person_is_served_their_own_picture_locked_down_and_nobody_elses(self):
        for user, digest in ((self.user, "a" * 64), (operator(username="other"), "b" * 64)):
            Avatar.objects.create(user=user, content_type="image/png", image=PNG, digest=digest, source=PICTURE)

        response = self.client.get(reverse("avatar", args=["a" * 64]))

        self.assertEqual((response.status_code, response.content, response["Content-Type"]), (200, PNG, "image/png"))
        self.assertIn("immutable", response["Cache-Control"])
        self.assertIn("private", response["Cache-Control"])
        self.assertEqual(response["Content-Security-Policy"], "default-src 'none'; sandbox")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.client.get(reverse("avatar", args=["b" * 64])).status_code, 404)

    def test_the_menu_draws_the_sessions_picture_from_hq_itself_and_marks_only_a_superuser(self):
        menu = self._menu()
        self.assertNotIn("img", [element.tag for element in menu])
        self.assertFalse([element for element in menu if "role-mark" in element.classes])

        get_user_model().objects.filter(pk=self.user.pk).update(is_staff=True, is_superuser=True)
        menu = self._menu(**{SESSION_KEY: "a" * 64})

        sources = [element.attrs.get("src") for element in menu]
        self.assertEqual(sources.count(reverse("avatar", args=["a" * 64])), 2)
        self.assertEqual([element.words for element in menu if "role-mark" in element.classes], ["Admin"])

    def test_the_sign_in_is_aged_in_hours_or_days_never_minutes(self):
        for age, said in (
            (timedelta(minutes=7), "Signed in within the hour"),
            (timedelta(hours=1, minutes=5), "Signed in 1 hour ago"),
            (timedelta(days=3, hours=2), "Signed in 3 days ago"),
        ):
            with self.subTest(said):
                menu = self._menu(**{SIGNED_IN_SESSION_KEY: (timezone.now() - age).isoformat()})
                self.assertIn(said, " ".join(element.words for element in menu))
