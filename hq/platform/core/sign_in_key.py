"""The key HQ's browser sign-in proves its client with at the identity
provider's token endpoint: RFC 7523 ``private_key_jwt``, so no client secret
exists (docs/Security.md#sign-in-key).

Where the host's configuration names a signer, the host's TPM holds the key
and mints each assertion whole (``hq-host sign``), and HQ never holds it.
Elsewhere the web process makes the key the first time it needs it and keeps
it in its own state, beside the database, readable by its account alone. An
operator registers the public half once (``manage.py sign_in_key``).
"""

import base64
import hashlib
import json
import os
import secrets
import socket
from contextlib import suppress
from pathlib import Path
from typing import cast

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.conf import settings
from django.utils import timezone
from jwt.algorithms import ECAlgorithm

from hq.platform.application.site import site_url

# P-521, the strongest curve both PyJWT and the provider's verifier sign and
# check; PyJWT signs no ML-DSA (docs/Security.md#sign-in-key).
ALGORITHM = "ES512"
ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
# Long enough for one exchange; the provider allows its own skew.
LIFETIME_SECONDS = 60
# What holds the key where the host names no signer.
HELD_IN_FILE = "A key file beside HQ's database"
# Making a key in a TPM takes seconds; a sign-in waits no longer than this.
SIGNER_TIMEOUT_SECONDS = 30


class SignerError(Exception):
    """The host's signer gave no assertion, with what to do about it."""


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


def _key() -> ec.EllipticCurvePrivateKey:
    return _held(Path(settings.OIDC_RP_CLIENT_KEY_PATH))


def _ask(request: str) -> dict[str, object]:
    """The host signer's answer to ``request``, or why there is none.

    The answer names the issuer, subject and audience it signs for, from the
    host's configuration, so one that is not HQ's own is refused here with
    both values rather than by the provider with neither.
    """

    path = settings.SEVERINO_SIGNER_SOCKET
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(SIGNER_TIMEOUT_SECONDS)
            conn.connect(path)
            conn.sendall(f"{request}\n".encode())
            received = b"".join(iter(lambda: conn.recv(65536), b""))
    except OSError as exc:
        raise SignerError(
            f"HQ could not reach the host's TPM signer at {path} ({exc.strerror or exc}). "
            "On the host, run `systemctl status severino-hq-sign.socket`."
        ) from exc
    try:
        answer = json.loads(received)
    except ValueError as exc:
        raise SignerError("The host's TPM signer answered with no assertion.") from exc
    if refused := answer.get("refused"):
        raise SignerError(f"The host's TPM signer refused: {refused}.")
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


def public_jwk() -> dict[str, str]:
    """The public half as a JWK, named by its RFC 7638 thumbprint."""

    jwk = ECAlgorithm.to_jwk(_key().public_key(), as_dict=True)
    members = json.dumps({name: jwk[name] for name in ("crv", "kty", "x", "y")}, separators=(",", ":"))
    thumbprint = base64.urlsafe_b64encode(hashlib.sha256(members.encode()).digest()).rstrip(b"=").decode()
    return {**jwk, "kid": thumbprint, "use": "sig", "alg": ALGORITHM}


def issuer() -> str:
    """HQ's own address, the issuer every client assertion HQ signs names, its
    sign-in's here and its Pocket ID manager's in the controller.

    Pocket ID trusts an assertion's issuer by its URL, and the subject names
    the client, so the issuer is HQ itself.
    """

    return site_url("")


def registration() -> dict[str, str]:
    """What an operator types into the provider's federated credential for
    HQ's sign-in client, in its form's own words, and what holds the key."""

    if settings.SEVERINO_SIGNER_SOCKET:
        answer = _ask("registration")
        _signed_for(answer.get("issuer"), answer.get("subject"), answer.get("audience"))
        return {
            "Issuer": str(answer["issuer"]),
            "Subject": str(answer["subject"]),
            "Audience": str(answer["audience"]),
            "Public key": json.dumps(answer["key"]),
            "Held by": str(answer["held_by"]),
        }
    return {
        "Issuer": issuer(),
        "Subject": settings.OIDC_RP_CLIENT_ID,
        "Audience": settings.OIDC_ISSUER,
        "Public key": json.dumps(public_jwk()),
        "Held by": HELD_IN_FILE,
    }


def assertion() -> str:
    """A one-use assertion that HQ's client is itself, for the provider's token endpoint alone.

    HQ is its issuer and the client its subject; the audience is the
    provider's issuer identifier, which RFC 7523bis names as the one
    unambiguous value. Where the host names a signer, it mints the assertion
    and the key never reaches HQ; a signer that cannot is a refused sign-in.
    """

    if settings.SEVERINO_SIGNER_SOCKET:
        minted = str(_ask("assertion").get("assertion") or "")
        try:
            claims = jwt.decode(minted, options={"verify_signature": False})
        except jwt.PyJWTError as exc:
            raise SignerError("The host's TPM signer answered with no assertion.") from exc
        _signed_for(claims.get("iss"), claims.get("sub"), claims.get("aud"))
        return minted
    now = int(timezone.now().timestamp())
    claims = {
        "iss": issuer(),
        "sub": settings.OIDC_RP_CLIENT_ID,
        "aud": settings.OIDC_ISSUER,
        "iat": now,
        "exp": now + LIFETIME_SECONDS,
        "jti": secrets.token_urlsafe(24),
    }
    return jwt.encode(claims, _key(), algorithm=ALGORITHM, headers={"kid": public_jwk()["kid"]})
