"""HQ's sign-in proves its client with a key the operator registered, never a secret."""

import io
import json
import secrets
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import jwt
import requests
from cryptography.hazmat.primitives.asymmetric import ec
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.config import sandbox
from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND, API_RECORD
from hq.platform.api.tests.tokens import ISSUER, _serving
from hq.platform.application.markup_testing import select
from hq.platform.core import checks, sign_in_key
from hq.platform.core.models import AuditLog
from hq.platform.core.oidc import SIGNER_REFUSED, SSO_FAILURE_SESSION_KEY, HQOIDCAuthenticationBackend
from hq.platform.core.testing import declare, operator
from hq.platform.core.tests.test_id_token import CLIENT, NONCE, _id_token
from hq.platform.core.tests.test_settings_env import REPO_ROOT, subprocess_env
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

    def test_the_key_file_signs_with_the_algorithm_its_curve_names(self):
        public = json.loads(self.registered()["Public key"])

        self.assertEqual((public["crv"], public["alg"]), ("P-521", "ES512"))
        self.assertEqual(jwt.get_unverified_header(sign_in_key.assertion())["alg"], public["alg"])

    def test_a_deployment_with_sign_in_and_no_key_is_told_to_register_one(self):
        def warned():
            return [problem.id for problem in checks.deployment_identity_is_set() if problem.id == "hq.W113"]

        with override_settings(SEVERINO_OIDC_ENABLED=True, OIDC_ISSUER=ISSUER):
            self.assertEqual(warned(), ["hq.W113"])
            self.registered()
            self.assertEqual(warned(), [])


class HolderTests(SimpleTestCase):
    """What holds the key is the host's explicit choice: a value that is not
    one stops HQ, and is never taken for a key file."""

    def test_only_a_file_or_the_tpm_by_its_socket_is_a_choice(self):
        for chosen, held in (
            ("file", sign_in_key.KeyFile()),
            ("tpm:/run/example/sign.sock", sign_in_key.HostTPM("/run/example/sign.sock")),
        ):
            with self.subTest(chosen=chosen), override_settings(SEVERINO_CLIENT_KEY=chosen):
                self.assertEqual(sign_in_key.holder(), held)
                self.assertEqual(checks.client_key_is_chosen(), [])
        for chosen in ("", "tpm:", "tpm:sign.sock", "TPM:/run/example/sign.sock", "files"):
            with self.subTest(chosen=chosen), override_settings(SEVERINO_CLIENT_KEY=chosen):
                self.assertEqual([problem.id for problem in checks.client_key_is_chosen()], ["hq.E114"])

    def test_only_a_development_server_keeps_the_file_unasked(self):
        """A server started outside development that is not told what holds
        the key has no choice, which hq.E114 refuses, never the file."""

        def chosen_under(**env: str) -> str:
            with tempfile.TemporaryDirectory() as directory:
                result = subprocess.run(
                    [sys.executable, "-c", "from hq.config import settings; print(settings.SEVERINO_CLIENT_KEY)"],
                    cwd=REPO_ROOT,
                    env=subprocess_env(
                        drop=("SEVERINO_CLIENT_KEY", "SEVERINO_SANDBOX", sandbox.RUN, "HQ_DEV_PROFILE"),
                        SEVERINO_DATABASE_PATH=str(Path(directory) / "db.sqlite3"),
                        DJANGO_SECRET_KEY="client-key-probe-0123456789abcdef0123456789abcdef",
                        **env,
                    ),
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            return result.stdout.splitlines()[-1] if result.stdout.strip() else ""

        self.assertEqual(chosen_under(), "")
        self.assertEqual(chosen_under(HQ_DEV_PROFILE="secure"), "file")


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

    def refuse(self, refused: str, command: str) -> None:
        """Answer every request as a signer whose key cannot be used does."""

        self.answer = lambda _request: {"refused": refused, "command": command}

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
        self.enterContext(override_settings(SEVERINO_CLIENT_KEY=f"tpm:{self.signer.path}"))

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

    def refused(self, endpoint: TokenEndpoint) -> str:
        """The audit row of a sign-in the signer refused, once the page has
        said only the public sentence."""

        self.assertFalse(self._sign_in(endpoint))
        self.assertEqual(self.client.session[SSO_FAILURE_SESSION_KEY], SIGNER_REFUSED)
        return AuditLog.objects.filter(action=AuditLog.Action.DENIED).latest("pk").message

    def test_a_signer_away_refuses_sign_in_and_only_the_audit_row_says_where_to_look(self):
        endpoint = TokenEndpoint(self.registered())
        self.signer.__exit__()
        self.signer.path.unlink()

        audited = self.refused(endpoint)
        self.assertIn(str(self.signer.path), audited)
        self.assertIn("severino-hq-sign-web.socket", audited)

    def test_a_key_the_tpm_no_longer_loads_refuses_sign_in_and_the_audit_row_names_the_command(self):
        endpoint = TokenEndpoint(self.registered())
        self.signer.refuse("this host's TPM no longer loads HQ's web key", "hq-host sign --renew web")

        self.assertIn("hq-host sign --renew web", self.refused(endpoint))

    def test_a_signer_signing_for_another_client_refuses_sign_in_and_the_audit_row_names_both(self):
        endpoint = TokenEndpoint(self.registered())
        self.signer.subject = "example-manager"

        audited = self.refused(endpoint)
        self.assertIn("example-manager", audited)
        self.assertIn(CLIENT, audited)


@SIGN_IN
@override_settings(SEVERINO_OIDC_ENABLED=True, SEVERINO_OUTBOUND_IN_REQUEST="refuse")
class ConnectionsPageTests(KeyedTestCase, TestCase):
    """The Connections page shows what holds the sign-in key as the web read
    it outside any request, and drawing it never asks the host's signer, as
    production refuses a request that waits."""

    def setUp(self):
        super().setUp()
        self.signer = self.enterContext(HostSigner(self.enterContext(socket_directory())))
        self.enterContext(override_settings(SEVERINO_CLIENT_KEY=f"tpm:{self.signer.path}"))
        # HQ's API in Pocket ID, whose last apply found the sign-in client,
        # so the Pocket ID card judges it against the key HQ signs in with.
        declare(
            API_RECORD,
            API_KIND,
            {"issuer": ISSUER, "resource": f"https://{HOST}/api", "permissions": {}},
            status={"read": True, "sign_in_client": {"client": CLIENT, "found": True, "replay": True}},
        )
        operator(self.client)

    def sign_in_card(self) -> str:
        asked = list(self.signer.asked)
        response = self.client.get(reverse("control_plane:connections"), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.signer.asked, asked, "drawing the page asked the host's signer")
        (card,) = select(response, "id", "sign-in-key")
        return card.words

    def test_the_key_read_as_the_web_started_is_shown(self):
        sign_in_key.read()

        card = self.sign_in_card()
        self.assertIn("example-kid", card)
        self.assertIn("TPM 2.0 MSFT IoT Software TPM", card)

    def test_a_key_the_tpm_no_longer_loads_is_shown_with_the_command_that_renews_it(self):
        self.signer.refuse("this host's TPM no longer loads HQ's web key", "sudo hq-host sign --renew web")
        sign_in_key.read()

        self.assertIn("sudo hq-host sign --renew web", self.sign_in_card())

    def test_before_the_web_reads_its_signer_the_page_says_so(self):
        self.assertIn("HQ has not read the host's TPM signer since it started.", self.sign_in_card())

    def test_a_sign_in_corrects_the_key_kept_from_the_start(self):
        sign_in_key.read()
        self.signer.jwk = {**self.signer.jwk, "kid": "example-renewed-kid"}
        sign_in_key.assertion()

        self.assertIn("example-renewed-kid", self.sign_in_card())

    def test_a_key_provisioned_or_renewed_is_shown_once_the_host_proves_it(self):
        """A key ``hq-host sign`` writes starts its probe, whose end the
        host's event reader tells HQ: the web reads its signer again, and the
        controller's next pass reads the manager's key, with no sign-in,
        apply or recheck."""

        from hq.domains.control_plane.models import ManagedResource, OperationRequest
        from hq.domains.jobs.testing import held_jobs
        from hq.platform.application import cadence
        from hq.platform.application.controller import schedule_automatic_operations
        from hq.platform.application.report_testing import bridged

        sign_in_key.read()
        ManagedResource.objects.filter(key=API_RECORD).update(last_observed_at=timezone.now() - timedelta(minutes=5))
        self.signer.jwk = {**self.signer.jwk, "kid": "example-renewed-kid"}

        # As severino-hq-events.service tells of each probe's job ending.
        probed = {"provider": "host", "received_at": "2026-12-12T14:08:21Z"}
        with (
            held_jobs() as jobs,
            patch.object(cadence, "_ring", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            bridged("events", {"source": "host", "events": [
                {**probed, "event": "sign_in_key.done", "subject": "severino-hq-sign-probe@web.service",
                 "delivery_id": "job-4036-1797085701000000000"},
                {**probed, "event": "manager_key.done", "subject": "severino-hq-sign-probe@controller.service",
                 "delivery_id": "job-4037-1797085701000000000"},
            ]})  # fmt: skip
        jobs.run()

        self.assertIn("example-renewed-kid", self.sign_in_card())
        schedule_automatic_operations("example-controller")
        queued = OperationRequest.objects.get()
        self.assertEqual((queued.resource.key, queued.action), (API_RECORD, OperationRequest.Action.RECONCILE))

    def test_a_sign_in_the_signer_refuses_shows_its_command_on_the_page(self):
        sign_in_key.read()
        self.signer.refuse("this host's TPM no longer loads HQ's web key", "sudo hq-host sign --renew web")
        with self.assertRaises(sign_in_key.SignerError):
            sign_in_key.assertion()

        self.assertIn("sudo hq-host sign --renew web", self.sign_in_card())
