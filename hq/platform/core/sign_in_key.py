"""The key HQ's browser sign-in proves its client with at the identity
provider's token endpoint: RFC 7523 ``private_key_jwt``, so no client secret
exists (docs/Security.md#sign-in-key).

The web process makes the key the first time it needs it and keeps it in its
own state, beside the database, readable by its account alone. An operator
registers the public half once (``manage.py sign_in_key``).
"""

import base64
import hashlib
import json
import os
import secrets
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
    HQ's sign-in client, in its form's own words."""

    return {
        "Issuer": issuer(),
        "Subject": settings.OIDC_RP_CLIENT_ID,
        "Audience": settings.OIDC_ISSUER,
        "Public key": json.dumps(public_jwk()),
    }


def assertion() -> str:
    """A one-use assertion that HQ's client is itself, for the provider's token endpoint alone.

    HQ is its issuer and the client its subject; the audience is the
    provider's issuer identifier, which RFC 7523bis names as the one
    unambiguous value.
    """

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
