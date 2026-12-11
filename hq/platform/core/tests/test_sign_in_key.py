"""HQ's sign-in proves its client with a key the operator registered, never a secret."""

import io
import json
import secrets
import socketserver
import stat
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import jwt
import requests
from cryptography.hazmat.primitives.asymmetric import ec
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.platform.api.tests.tokens import ISSUER, _serving
from hq.platform.core import checks
from hq.platform.core.oidc import SSO_FAILURE_SESSION_KEY, HQOIDCAuthenticationBackend
from hq.platform.core.tests.test_id_token import CLIENT, NONCE, _id_token
from hq.platform.core.tests.test_sign_in_roles import SIGN_IN
from hq.platform.core.tests.unix_serving import socket_directory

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


class HostSigner:
    """The host's TPM signer as the web reaches it (``hq-host sign --serve``):
    one request word on a Unix socket, one line of JSON back. Its key is its
    own, a P-384 one as a TPM without P-521 holds, and it signs for whatever
    subject the host's configuration names."""

    def __init__(self, directory: Path, subject: str = CLIENT):
        self.path = directory / "sign.sock"
        self.key = ec.generate_private_key(ec.SECP384R1())
        public = jwt.algorithms.ECAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        self.jwk = {**public, "kid": "example-kid", "alg": "ES384", "use": "sig"}
        self.subject = subject
        self.asked: list[str] = []
        signer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                request = self.rfile.readline().decode().rstrip("\n")
                signer.asked.append(request)
                self.wfile.write(json.dumps(signer.answer(request)).encode() + b"\n")

        self.server = socketserver.UnixStreamServer(str(self.path), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def answer(self, request: str) -> dict:
        claims = {"iss": f"https://{HOST}", "sub": self.subject, "aud": ISSUER}
        if request == "registration":
            return {
                "issuer": claims["iss"],
                "subject": claims["sub"],
                "audience": claims["aud"],
                "key": self.jwk,
                "held_by": "TPM 2.0 MSFT IoT Software TPM",
            }
        if request == "assertion":
            now = int(timezone.now().timestamp())
            minted = {**claims, "iat": now, "exp": now + 60, "jti": secrets.token_urlsafe(16)}
            return {"assertion": jwt.encode(minted, self.key, algorithm="ES384", headers={"kid": self.jwk["kid"]})}
        return {"refused": "a request is `assertion` or `registration`"}

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


@SIGN_IN
class HostSignerSignInTests(AssertedSignInTests):
    """On a host whose TPM holds the key, sign-in takes each assertion from the
    host's signer and HQ never makes or holds a key of its own."""

    def setUp(self):
        super().setUp()
        directory = self.enterContext(socket_directory())
        self.signer = self.enterContext(HostSigner(directory))
        self.enterContext(override_settings(SEVERINO_SIGNER_SOCKET=str(self.signer.path)))

    def tearDown(self):
        self.assertFalse(self.key_path.exists(), "HQ made a key file on a host whose TPM holds the key")
        super().tearDown()

    def test_the_registration_names_what_holds_the_key(self):
        registered = self.registered()

        self.assertEqual(json.loads(registered["Public key"])["alg"], "ES384")
        self.assertEqual(registered["Held by"], "TPM 2.0 MSFT IoT Software TPM")

    def test_each_sign_in_is_an_assertion_the_signer_minted(self):
        endpoint = TokenEndpoint(self.registered())

        self.assertTrue(self._sign_in(endpoint))
        self.assertEqual(self.signer.asked.count("assertion"), 1)

    def test_a_signer_away_refuses_sign_in_saying_where_to_look(self):
        endpoint = TokenEndpoint(self.registered())
        self.signer.__exit__()
        self.signer.path.unlink()

        self.assertFalse(self._sign_in(endpoint))
        self.assertIn("severino-hq-sign.socket", self.client.session[SSO_FAILURE_SESSION_KEY])

    def test_a_signer_signing_for_another_client_refuses_sign_in_naming_both(self):
        endpoint = TokenEndpoint(self.registered())
        self.signer.subject = "example-manager"

        self.assertFalse(self._sign_in(endpoint))
        failure = self.client.session[SSO_FAILURE_SESSION_KEY]
        self.assertIn("example-manager", failure)
        self.assertIn(CLIENT, failure)
