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
HOST = "hq.example.com"


class KeyedTestCase(SimpleTestCase):
    """A test whose HQ, at ``HOST``, keeps its sign-in key in a directory of the test's own."""

    def setUp(self):
        super().setUp()
        self.key_path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "sign-in-key.pem"
        self.enterContext(override_settings(OIDC_RP_CLIENT_KEY_PATH=self.key_path, SEVERINO_SITE_HOST=HOST))

    def registered(self) -> dict[str, str]:
        """The federated credential as the operator reads it, by each field of the provider's form."""

        out = io.StringIO()
        call_command("sign_in_key", stdout=out)
        return dict(line.split(": ", 1) for line in out.getvalue().splitlines())


def _answer(status: int, body: dict) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    response.headers["Content-Type"] = "application/json"
    return response


class TokenEndpoint:
    """A provider's token endpoint that authenticates the client by RFC 7523,
    with the federated credential it was given and replay protection on.

    Its form, as Pocket ID's, takes an Issuer only as a URL.
    """

    def __init__(self, registered: dict[str, str] | None):
        if registered is not None and not registered["Issuer"].startswith("https://"):
            raise ValueError(f"Issuer must be a URL: {registered['Issuer']}")
        self.registered = registered or {}
        self.seen: set[str] = set()

    def __call__(self, url, data, auth=None, **_options) -> requests.Response:
        if auth is not None or "client_secret" in data or data.get("client_assertion_type") != JWT_BEARER:
            return _answer(401, {"error": "invalid_client"})
        try:
            public = json.loads(self.registered["Public key"])
            claims = jwt.decode(
                data["client_assertion"],
                jwt.PyJWK(public).key,
                algorithms=[public["alg"]],
                audience=self.registered["Audience"],
                issuer=self.registered["Issuer"],
                subject=self.registered["Subject"],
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

    def test_a_provider_holding_the_printed_credential_signs_the_person_in_each_time(self):
        registered = self.registered()
        # HQ is the issuer, by its address; its client the subject; the provider the audience.
        self.assertEqual(
            (registered["Issuer"], registered["Subject"], registered["Audience"]), (f"https://{HOST}", CLIENT, ISSUER)
        )
        endpoint = TokenEndpoint(registered)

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
        self.assertNotIn("d", json.loads(printed["Public key"]))
        self.assertEqual(self.registered(), printed)

    def test_a_deployment_with_sign_in_and_no_key_is_told_to_register_one(self):
        def warned():
            return [problem.id for problem in checks.deployment_identity_is_set() if problem.id == "hq.W113"]

        with override_settings(SEVERINO_OIDC_ENABLED=True, OIDC_ISSUER=ISSUER):
            self.assertEqual(warned(), ["hq.W113"])
            self.registered()
            self.assertEqual(warned(), [])
