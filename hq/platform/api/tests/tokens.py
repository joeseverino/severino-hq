"""Access tokens as the identity provider signs them, and its published key, for a test of a token's door."""

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from django.utils import timezone
from jwt.algorithms import RSAAlgorithm

from hq.platform.application import tokens
from hq.platform.core.example_estate.names import SIGN_IN

ISSUER = f"https://{SIGN_IN}"
RESOURCE = "https://hq.example.test/api"
KID = "example-key"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token(client: str = "example-automation", *, key: rsa.RSAPrivateKey = _KEY, **overrides: Any) -> str:
    """An access token ``client`` holds as itself; a person's delegated grant names them as ``sub``."""

    if "client_id" in overrides:
        raise TypeError("Name the client as _token's first argument, which names its sub too.")
    now = timezone.now()
    claims = {
        "iss": ISSUER,
        "aud": RESOURCE,
        "sub": f"client-{client}",
        "client_id": client,
        "scope": "example.write",
        "iat": now,
        "exp": now + timedelta(minutes=5),
    }
    claims.update(overrides)
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": KID, "typ": "at+jwt"})


def verified(token: str) -> dict[str, Any]:
    """The claims ``tokens.verify`` reads of ``token``, signed as this provider signs: RS256."""

    return tokens.verify(token, lambda _issued: ("RS256",))


def _held(key: rsa.RSAPrivateKey) -> dict[str, jwt.PyJWK]:
    jwk = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    return {KID: jwt.PyJWK({**jwk, "kid": KID, "use": "sig", "alg": "RS256"})}


def _serving(key: rsa.RSAPrivateKey = _KEY) -> Any:
    """The identity provider's published key, held as the key thread holds it."""

    return patch.object(tokens.KEYS, "held", _held(key))


def granted(client: str, *machine: str) -> None:
    """HQ's grant of ``client`` as itself, pressed by an operator, for a test whose sweep declared HQ's API."""

    from hq.platform.application.agent_access import SET_AGENT_GRANT
    from hq.platform.application.capabilities import run_capability
    from hq.platform.application.security import web_principal
    from hq.platform.core.testing import operator

    answer = run_capability(
        SET_AGENT_GRANT,
        {"machine": list(machine)},
        principal=web_principal(operator()),
        target=client,
        idempotency_key=f"example-grant-{client}",
    ).answer
    if not answer.get("ok"):
        raise AssertionError(answer)
