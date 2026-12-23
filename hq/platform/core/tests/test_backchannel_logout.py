"""A session ends here and at the provider together, whichever is asked: a sign-out
is sent on to the provider, and its back-channel logout ends the HQ sessions of
the person it names, and nothing else.

The tokens take their shape from Pocket ID's (backend/internal/backchannellogout/logout_token.go):
`typ` logout+jwt, `aud` a list naming the client, `sub`, `iat`, `exp`, `jti`
and the back-channel logout event, and a `sid` when it ends one session.
"""

import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import jwt
from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.backends.db import SessionStore
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.platform.api.tests.tokens import _KEY, ISSUER, KID, OTHER_KEY, _serving
from hq.platform.application.linked_accounts import bind_sign_in, sign_in_subject
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import operator
from hq.platform.core.tests.test_id_token import CLIENT, _id_token
from hq.platform.core.tests.test_sign_in_roles import SIGN_IN, CallbackMixin

SUBJECT = "example-person"
EVENT = "http://schemas.openid.net/event/backchannel-logout"
CLAIMS = {"sub": SUBJECT, "preferred_username": "example-person", "groups": ["admins"]}


def _logout_token(key=_KEY, typ="logout+jwt", **overrides) -> str:
    now = timezone.now()
    claims = {
        "iss": ISSUER,
        "aud": [CLIENT],
        "sub": SUBJECT,
        "iat": now,
        "exp": now + timedelta(minutes=2),
        "jti": str(uuid.uuid4()),
        "events": {EVENT: {}},
    }
    claims.update(overrides)
    claims = {name: value for name, value in claims.items() if value is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": KID, "typ": typ})


def _post(token):
    with _serving():
        # As the provider's server sends it: a form post, with no session and no CSRF token.
        return Client(enforce_csrf_checks=True).post(reverse("oidc_backchannel_logout"), {"logout_token": token})


@SIGN_IN
class BackchannelLogoutTests(CallbackMixin, TestCase):
    def setUp(self):
        self.person = operator(username="example-person")
        bind_sign_in(self.person, sign_in_subject(ISSUER, SUBJECT))
        # Signed in from two Pocket ID sessions (the first renewed into it from another), and by a token naming none.
        self.sessions = [self._signed_in("example-a", "example-b"), self._signed_in("example-c"), self._signed_in(None)]
        operator(other := Client(), username="example-other")
        self.others = other.session.session_key

    def _signed_in(self, *sids) -> str:
        self.client = Client()  # A browser signed in through the provider, then renewed, once for each sid.
        for sid in sids:
            self._callback(CLAIMS, id_token=_id_token(sub=SUBJECT, sid=sid))
        return self.client.session.session_key

    def _live(self, key) -> bool:
        return SessionStore().exists(key)

    def test_a_token_naming_no_session_ends_every_session_of_its_person_and_no_other(self):
        response = _post(_logout_token())

        self.assertEqual(response.status_code, 200)
        self.assertEqual([self._live(key) for key in self.sessions], [False, False, False])
        self.assertTrue(self._live(self.others))
        ended = AuditLog.objects.get(action=AuditLog.Action.LOGOUT, object_id=str(self.person.pk))
        self.assertEqual(ended.metadata["sessions"], 3)

    def test_a_token_naming_a_session_ends_those_from_it_and_those_that_named_none(self):
        self.assertEqual(_post(_logout_token(sid="example-a")).status_code, 200)
        self.assertTrue(self._live(self.sessions[0]))
        _post(_logout_token(sid="example-b"))
        self.assertEqual([self._live(key) for key in [*self.sessions, self.others]], [False, True, False, True])

    def test_a_redelivered_token_acts_once(self):
        token = _logout_token()
        first = _post(token)
        self.sessions.append(self._signed_in(None))
        again = _post(token)

        self.assertEqual([first.status_code, again.status_code], [200, 200])
        # The first delivery ended every session; the second ends nothing, not even a later sign-in.
        self.assertEqual([self._live(key) for key in self.sessions], [False, False, False, True])
        self.assertEqual(
            AuditLog.objects.filter(action=AuditLog.Action.LOGOUT, object_id=str(self.person.pk)).count(), 1
        )

    def test_a_person_hq_does_not_know_is_done(self):
        response = _post(_logout_token(sub="example-stranger"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(all(self._live(key) for key in [*self.sessions, self.others]))
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.LOGOUT).exists())

    def test_every_check_refuses_its_token_and_ends_nothing(self):
        past = timezone.now() - timedelta(minutes=5)
        for case, token in (
            ("an ID token", _logout_token(typ="JWT")),
            ("an access token", _logout_token(typ="at+jwt")),
            ("another client", _logout_token(aud=["example-other"])),
            ("another issuer", _logout_token(iss="https://evil.example.test")),
            ("no events", _logout_token(events=None)),
            ("another event", _logout_token(events={"https://example.com/other-event": {}})),
            ("a nonce", _logout_token(nonce="example-nonce")),
            ("no subject", _logout_token(sub=None)),
            ("an empty subject", _logout_token(sub=" ")),
            ("no jti", _logout_token(jti=None)),
            ("expired", _logout_token(iat=past - timedelta(minutes=2), exp=past)),
            ("another key", _logout_token(key=OTHER_KEY)),
            ("not a token", "example-not-a-token"),
            ("nothing", ""),
        ):
            with self.subTest(case):
                self.assertEqual(_post(token).status_code, 400)
        self.assertTrue(all(self._live(key) for key in [*self.sessions, self.others]))

    def _forwarded(self, token: str, delivery: str) -> None:
        """``token`` as the events Worker on HQ's host forwards a logout
        Pocket ID posts it: whole, under its digest, on the local channel."""

        from hq.platform.application.report_testing import bridged

        arrival = {"provider": "pocket_id", "event": "backchannel_logout", "delivery_id": delivery,
                   "received_at": "2026-12-12T14:08:21Z", "token": token}  # fmt: skip
        with _serving():
            bridged("events", {"source": "local", "events": [arrival]})

    def test_a_token_forwarded_by_the_hosts_events_worker_ends_its_persons_sessions(self):
        from hq.domains.control_plane.bridge_actions import CONTROLLER
        from hq.domains.control_plane.models import InboundEvent, InboundOutcome

        self._forwarded(_logout_token(), "example-delivery")

        self.assertEqual([self._live(key) for key in [*self.sessions, self.others]], [False, False, False, True])
        ended = AuditLog.objects.get(action=AuditLog.Action.LOGOUT, object_id=str(self.person.pk))
        # The provider's act, written as the controller's that carried it.
        self.assertEqual((ended.metadata["sessions"], ended.actor), (3, CONTROLLER))
        event = InboundEvent.objects.get()
        self.assertEqual((event.subject, event.outcome, event.source), (SUBJECT, InboundOutcome.APPLIED, "local"))

    def test_a_forwarded_token_that_does_not_verify_ends_nothing(self):
        from hq.domains.control_plane.models import InboundEvent, InboundOutcome

        self._forwarded(_logout_token(key=OTHER_KEY), "example-forged")

        self.assertTrue(all(self._live(key) for key in [*self.sessions, self.others]))
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.LOGOUT).exists())
        self.assertEqual(InboundEvent.objects.get().outcome, InboundOutcome.IGNORED)


@SIGN_IN
class SignOutTests(CallbackMixin, TestCase):
    def test_signing_out_goes_on_to_end_the_providers_session_with_the_token_the_sign_in_kept(self):
        token = _id_token(sub=SUBJECT)
        self._callback(CLAIMS, id_token=token)
        self.assertIn(SESSION_KEY, self.client.session)

        with override_settings(OIDC_OP_LOGOUT_ENDPOINT=f"{ISSUER}/api/oidc/end-session"):
            response = self.client.post(reverse("logout"))

        target = urlsplit(response["Location"])
        self.assertEqual(f"{target.scheme}://{target.netloc}{target.path}", f"{ISSUER}/api/oidc/end-session")
        self.assertEqual(
            parse_qs(target.query),
            {
                "id_token_hint": [token],
                "client_id": [CLIENT],
                "post_logout_redirect_uri": [f"http://testserver{settings.LOGOUT_REDIRECT_URL}"],
            },
        )
        self.assertNotIn(SESSION_KEY, self.client.session)
