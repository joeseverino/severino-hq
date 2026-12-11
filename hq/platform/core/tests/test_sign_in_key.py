"""HQ's sign-in proves its client with a key the operator registered, never a secret."""

import io
import json
import stat
import tempfile
from pathlib import Path
from unittest.mock import patch

import jwt
import requests
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from hq.platform.api.tests.tokens import ISSUER, _serving
from hq.platform.core import checks
from hq.platform.core.oidc import SSO_FAILURE_SESSION_KEY, HQOIDCAuthenticationBackend
from hq.platform.core.tests.test_id_token import CLIENT, NONCE, _id_token
from hq.platform.core.tests.test_sign_in_roles import SIGN_IN

# RFC 7523 section 2.2.
JWT_BEARER = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
STATE = "example-state"


class KeyedTestCase(SimpleTestCase):
    """A test whose HQ keeps its sign-in key in a directory of the test's own."""

    def setUp(self):
        super().setUp()
        self.key_path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "sign-in-key.pem"
        self.enterContext(override_settings(OIDC_RP_CLIENT_KEY_PATH=self.key_path))

    def registered(self) -> dict:
        """The public key as the operator reads it, to register at the provider."""

        out = io.StringIO()
        call_command("sign_in_key", stdout=out)
        return json.loads(out.getvalue())


def _answer(status: int, body: dict) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    response.headers["Content-Type"] = "application/json"
    return response


class TokenEndpoint:
    """A provider's token endpoint that authenticates the client by RFC 7523,
    with the public key it was given and replay protection on."""

    def __init__(self, registered: dict | None):
        self.registered = registered
        self.seen: set[str] = set()

    def __call__(self, url, data, auth=None, **_options) -> requests.Response:
        if auth is not None or "client_secret" in data or data.get("client_assertion_type") != JWT_BEARER:
            return _answer(401, {"error": "invalid_client"})
        try:
            key = jwt.PyJWK(self.registered or {}).key
            claims = jwt.decode(
                data["client_assertion"],
                key,
                algorithms=[self.registered["alg"]],
                audience=ISSUER,
                issuer=CLIENT,
                subject=CLIENT,
                options={"require": ["exp", "jti"]},
            )
        except jwt.PyJWTError, KeyError, TypeError:
            return _answer(401, {"error": "invalid_client"})
        if claims["jti"] in self.seen:
            return _answer(401, {"error": "invalid_client"})
        self.seen.add(claims["jti"])
        return _answer(200, {"id_token": _id_token(), "access_token": "example-access", "token_type": "Bearer"})


@SIGN_IN
class AssertedSignInTests(KeyedTestCase, TestCase):
    def _sign_in(self, endpoint: TokenEndpoint):
        session = self.client.session
        session["oidc_states"] = {STATE: {"nonce": NONCE, "code_verifier": "example-verifier"}}
        session.save()
        claims = {"sub": "example-person", "preferred_username": "example-person", "groups": ["admins"]}
        with (
            _serving(),
            patch("mozilla_django_oidc.auth.requests.post", endpoint),
            patch.object(HQOIDCAuthenticationBackend, "get_userinfo", return_value=claims),
        ):
            self.client.get(reverse("oidc_authentication_callback"), {"code": "example", "state": STATE})
        return "_auth_user_id" in self.client.session

    def test_a_provider_holding_the_printed_key_signs_the_person_in_each_time(self):
        endpoint = TokenEndpoint(self.registered())

        self.assertTrue(self._sign_in(endpoint))
        self.client.logout()
        # A renewal is the same exchange, with an assertion of its own.
        self.assertTrue(self._sign_in(endpoint))
        self.assertEqual(len(endpoint.seen), 2)

    def test_a_provider_without_the_key_refuses_and_the_page_says_what_to_register(self):
        self.registered()
        other = TokenEndpoint(None)

        self.assertFalse(self._sign_in(other))
        self.assertIn("manage.py sign_in_key", self.client.session[SSO_FAILURE_SESSION_KEY])


class KeyTests(KeyedTestCase):
    def test_the_key_is_kept_for_hqs_account_alone_and_printed_public(self):
        printed = self.registered()

        self.assertEqual(stat.S_IMODE(self.key_path.stat().st_mode), 0o600)
        self.assertNotIn("d", printed)
        self.assertEqual(self.registered(), printed)

    def test_a_deployment_with_sign_in_and_no_key_is_told_to_register_one(self):
        def warned():
            return [problem.id for problem in checks.deployment_identity_is_set() if problem.id == "hq.W113"]

        with override_settings(SEVERINO_OIDC_ENABLED=True, OIDC_ISSUER=ISSUER):
            self.assertEqual(warned(), ["hq.W113"])
            self.registered()
            self.assertEqual(warned(), [])
