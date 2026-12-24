"""The key HQ's browser sign-in proves its client with at the identity
provider's token endpoint: RFC 7523 ``private_key_jwt``, so no client secret
exists (docs/Security.md#sign-in-key).

What holds the key is the host's choice, handed to HQ as
``SEVERINO_CLIENT_KEY`` and read by ``holder``. Where it is the host's TPM,
the host's signer mints each assertion whole (``hq-host sign``) and HQ never
holds the key. Where it is a file, the web process makes the key the first
time it needs it and keeps it in its own state, beside the database, readable
by its account alone. An operator registers the public half once
(``manage.py sign_in_key``).
"""

import base64
import hashlib
import json
import os
import secrets
import socket
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from jwt.algorithms import ECAlgorithm

from hq.platform.application.process_caches import kept
from hq.platform.application.site import site_url

ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
# Long enough for one exchange; the provider allows its own skew. The
# signer and the controller read it from the bridge contract
# (ClientAssertionSeconds).
LIFETIME_SECONDS = 60
# The signer loads the key and signs once; a sign-in waits no longer than this.
SIGNER_TIMEOUT_SECONDS = 10
# The federated credential's switch that has the provider spend each
# assertion once, in its form's words.
REPLAY_PROTECTION = "On"
# What HostTPM.standing answers before the process has read the signer.
NOT_READ = "HQ has not read the host's TPM signer since it started."
# The JOSE algorithm each curve signs with (RFC 7518 section 3.4), read from
# the key itself.
_ALGORITHMS = {"P-256": "ES256", "P-384": "ES384", "P-521": "ES512"}


@dataclass(frozen=True, slots=True)
class KeyFile:
    """A key file in HQ's own state, on P-521: the strongest curve both
    PyJWT and the provider's verifier sign and check (PyJWT signs no ML-DSA)."""

    held_by = "A key file beside HQ's database"

    def standing(self) -> Standing:
        path = Path(settings.OIDC_RP_CLIENT_KEY_PATH)
        if not path.exists():
            return Standing(held_by=self.held_by)
        jwk = _public_jwk(_held(path))
        return Standing(held_by=self.held_by, key_id=jwk["kid"], public_key=json.dumps(jwk))

    # A file is read where it lies, each time.
    read = standing

    def registration(self) -> dict[str, str]:
        return {
            "Issuer": issuer(),
            "Subject": settings.OIDC_RP_CLIENT_ID,
            "Audience": settings.OIDC_ISSUER,
            "Public key": json.dumps(_public_jwk(_held(Path(settings.OIDC_RP_CLIENT_KEY_PATH)))),
            "Held by": self.held_by,
            "Replay protection": REPLAY_PROTECTION,
        }

    def assertion(self) -> str:
        key = _held(Path(settings.OIDC_RP_CLIENT_KEY_PATH))
        public = _public_jwk(key)
        now = int(timezone.now().timestamp())
        claims = {
            "iss": issuer(),
            "sub": settings.OIDC_RP_CLIENT_ID,
            "aud": settings.OIDC_ISSUER,
            "iat": now,
            "exp": now + LIFETIME_SECONDS,
            "jti": secrets.token_urlsafe(24),
        }
        return jwt.encode(claims, key, algorithm=public["alg"], headers={"kid": public["kid"]})


@dataclass(frozen=True, slots=True)
class HostTPM:
    """The host's TPM, through the signer's socket for HQ's sign-in."""

    held_by = "This host's TPM"
    socket: str

    def standing(self) -> Standing:
        # The signer loads the key in the TPM before it answers, a wait no
        # page makes: only ``read`` asks it, and each sign-in corrects what it
        # kept (``assertion``).
        return _read(self) if _read.holds(self) else Standing(held_by=self.held_by, unusable=NOT_READ)

    def read(self) -> Standing:
        _read.hold(read := _asked(self), self)
        return read

    def registration(self) -> dict[str, str]:
        answer = _ask(self, "registration")
        _signed_for(answer.get("issuer"), answer.get("subject"), answer.get("audience"))
        return {
            "Issuer": str(answer["issuer"]),
            "Subject": str(answer["subject"]),
            "Audience": str(answer["audience"]),
            "Public key": json.dumps(answer["key"]),
            "Held by": str(answer["held_by"]),
            "Replay protection": REPLAY_PROTECTION,
        }

    def assertion(self) -> str:
        try:
            minted = str(_ask(self, "assertion").get("assertion") or "")
            try:
                claims = jwt.decode(minted, options={"verify_signature": False})
            except jwt.PyJWTError as exc:
                raise SignerError("The host's TPM signer answered with no assertion.") from exc
            _signed_for(claims.get("iss"), claims.get("sub"), claims.get("aud"))
        except SignerError as exc:
            _read.hold(Standing(held_by=self.held_by, unusable=str(exc), command=exc.command), self)
            raise
        # The key it signed with, which a renewal since the start changed.
        signed_with = str(jwt.get_unverified_header(minted).get("kid") or "")
        if _read.holds(self) and ((read := _read(self)).unusable or read.key_id != signed_with):
            _read.hold(Standing(held_by=read.held_by, key_id=signed_with), self)
        return minted


class SignerError(Exception):
    """The host's signer gave no assertion, with why and the command on the
    host that fixes it, when one does."""

    def __init__(self, message: str, command: str = "") -> None:
        super().__init__(message)
        self.command = command


def holder() -> KeyFile | HostTPM:
    """What holds the key, as the host chose it: ``file``, or ``tpm:`` and
    the signer's socket. Anything else, an empty value among it, is refused,
    so an answer that is missing is never taken for a file."""

    chosen = settings.SEVERINO_CLIENT_KEY
    if chosen == "file":
        return KeyFile()
    socket_path = chosen.removeprefix("tpm:")
    if chosen.startswith("tpm:") and socket_path.startswith("/"):
        return HostTPM(socket_path)
    raise ImproperlyConfigured(
        f"SEVERINO_CLIENT_KEY is {chosen!r}: it is `file`, or `tpm:` and the signer's socket, as hq-host run-web sets it."
    )


def _held(path: Path) -> ec.EllipticCurvePrivateKey:
    """The key at ``path``, made there first when there is none.

    Written whole under another name and linked into place, so two processes
    starting at once keep the one that landed first. Read at each use, so a
    key replaced on disk is the one the next sign-in signs with.
    """

    if not path.exists():
        made = ec.generate_private_key(ec.SECP521R1())
        pem = made.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        staged = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
        descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(pem)
                file.flush()
                os.fsync(file.fileno())
            with suppress(FileExistsError):
                os.link(staged, path)
        finally:
            staged.unlink()
    return cast(ec.EllipticCurvePrivateKey, serialization.load_pem_private_key(path.read_bytes(), password=None))


def _public_jwk(key: ec.EllipticCurvePrivateKey) -> dict[str, str]:
    """The key's public half as a JWK, named by its RFC 7638 thumbprint, with
    the algorithm its curve signs with."""

    jwk = ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
    members = json.dumps({name: jwk[name] for name in ("crv", "kty", "x", "y")}, separators=(",", ":"))
    thumbprint = base64.urlsafe_b64encode(hashlib.sha256(members.encode()).digest(), padded=False).decode()
    return {**jwk, "kid": thumbprint, "use": "sig", "alg": _ALGORITHMS[jwk["crv"]]}


def _asked(tpm: HostTPM) -> Standing:
    """What the signer says holds the key, or why it cannot use it."""

    try:
        registered = tpm.registration()
    except SignerError as exc:
        return Standing(held_by=tpm.held_by, unusable=str(exc), command=exc.command)
    public_key = registered["Public key"]
    return Standing(held_by=registered["Held by"], key_id=json.loads(public_key)["kid"], public_key=public_key)


# The signer's answer as this process read it (``read``).
_read = kept(_asked)


def _ask(tpm: HostTPM, request: str) -> dict[str, object]:
    """The host signer's answer to ``request``, or why there is none.

    The answer names the issuer, subject and audience it signs for, from the
    host's configuration, so one that is not HQ's own is refused here with
    both values rather than by the provider with neither.
    """

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(SIGNER_TIMEOUT_SECONDS)
            conn.connect(tpm.socket)
            conn.sendall(f"{request}\n".encode())
            received = b"".join(iter(lambda: conn.recv(65536), b""))
    except OSError as exc:
        raise SignerError(
            f"HQ could not reach the host's TPM signer at {tpm.socket} ({exc.strerror or exc}).",
            "systemctl status severino-hq-sign-web.socket",
        ) from exc
    try:
        answer = json.loads(received)
    except ValueError as exc:
        raise SignerError(
            "The host's TPM signer answered with no assertion.", "journalctl -u 'severino-hq-sign-web@*'"
        ) from exc
    if refused := answer.get("refused"):
        raise SignerError(f"The host's TPM signer refused: {refused}.", str(answer.get("command") or ""))
    return answer


def _signed_for(*signed_as: object) -> None:
    """Refuses a signer whose issuer, subject or audience is not HQ's own."""

    owned = (issuer(), settings.OIDC_RP_CLIENT_ID, settings.OIDC_ISSUER)
    for name, signed, own in zip(("issuer", "subject", "audience"), signed_as, owned, strict=True):
        if signed != own:
            raise SignerError(
                f"The host's TPM signer signs with {name} {signed}, and HQ's is {own}. "
                "Set signer in /etc/severino-hq/host.json to HQ's."
            )


def issuer() -> str:
    """HQ's own address, the issuer every client assertion HQ signs names, its
    sign-in's here and its Pocket ID manager's in the controller.

    Pocket ID trusts an assertion's issuer by its URL, and the subject names
    the client, so the issuer is HQ itself.
    """

    return site_url("")


@dataclass(frozen=True, slots=True)
class Standing:
    """The sign-in key as an operator's page shows it: what holds it, its id
    and public half (a JWK, as the provider's form takes it), and, where the
    host's signer cannot use it, why and the command on the host that fixes
    it."""

    held_by: str
    key_id: str = ""
    public_key: str = ""
    unusable: str = ""
    command: str = ""


def standing() -> Standing:
    """What holds the sign-in key and whether it signs, as this process last
    read it, without making one or leaving the process."""

    return holder().standing()


def read() -> Standing:
    """``standing``, read again and kept for the process: the host's signer
    loads the key in the TPM before it answers, so the web reads it outside
    any request, as it starts (``asgi.lifespan``) and once the host proves a
    key it provisioned or renewed (``host_work``)."""

    return holder().read()


def registration() -> dict[str, str]:
    """What an operator types into the provider's federated credential for
    HQ's sign-in client, in its form's own words, and what holds the key.

    The signer loads the key in the TPM before it answers, so a key it no
    longer loads is a ``SignerError`` naming the command that renews it.
    """

    return holder().registration()


def assertion() -> str:
    """A one-use assertion that HQ's client is itself, for the provider's token endpoint alone.

    HQ is its issuer and the client its subject; the audience is the
    provider's issuer identifier, which RFC 7523bis names as the one
    unambiguous value. Where the host's TPM holds the key, its signer mints
    the assertion and the key never reaches HQ; a signer that cannot is a
    refused sign-in.
    """

    return holder().assertion()
