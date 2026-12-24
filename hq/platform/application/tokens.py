"""Who a token HQ did not issue names: an agent's or a device's, and a browser's sign-in.

Pocket ID mints and HQ only verifies, so there is no credential here to leak.
Every door a token reaches reads it here, so no door depends on another.
"""

import logging
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Self

import jwt
from django.conf import settings
from jwt import PyJWK, PyJWKClient

lazy from hq.domains.control_plane.provider_adapters.pocket_id import DEVICE_SCOPE

from . import roles
from .command_fields import REGISTERED
from .linked_accounts import sign_in_subject
from .record_errors import HostRefusal
from .refusal_codes import Code
from .security import (
    AuthorizationError,
    Principal,
    agent_principal,
    device_principal,
    is_agent,
)

# The scopes a sign-in asks Pocket ID for about the person and the session
# (its `standardScopes`), which a delegated token carries beside HQ's own
# permissions. They say who signed in, never what HQ allows, so none of them
# is ever a permission here.
IDENTITY_SCOPES = frozenset({"openid", "profile", "email", "groups", "offline_access"})

# The header `typ` of each kind of token HQ verifies, compared without case, so a token
# the provider signs for one use is refused at the other. An RFC 9068 access token names
# its media type or the short form; Pocket ID's ID token carries fosite's default, `JWT`,
# and says what it is in its `type` claim (`oidc.get_payload_data`).
ACCESS_TOKEN_TYPES = frozenset({"at+jwt", "application/at+jwt"})
ID_TOKEN_TYPES = frozenset({"jwt"})


logger = logging.getLogger("severino.api")


class TokenError(HostRefusal):
    """A presented token is absent, malformed, expired, or not addressed to HQ."""

    code = Code.INVALID_TOKEN


class KeyNotHeld(TokenError):
    """No key HQ holds signed it, which a read of the key set may settle."""


# Seconds between reads of the identity provider's key set, and the least
# time between two reads, which a token naming an unknown key may ask for early.
REFRESH_EVERY = 3600.0
REFRESH_AT_MOST_EVERY = 60.0
# How long the first read that left no key held is waited out before the next,
# in seconds: twice as long after each, up to ``REFRESH_AT_MOST_EVERY``.
RETRIES_AFTER = 1.0
# How long stopping waits for a read in flight, in seconds.
STOPS_WITHIN = 5.0


class SigningKeys:
    """The identity provider's signing keys, held in the process by key id.

    A request never fetches them (``hq.platform.core.outbound``): they are read
    when the application starts and again every ``REFRESH_EVERY`` on a thread
    of their own (``keeping_keys``), sooner while none is held, and a token
    naming a key not held asks that thread to read again instead of waiting for it.
    """

    def __init__(self) -> None:
        self.held: dict[str, PyJWK] = {}
        self.wanted = threading.Event()
        # When the last read began, as a POSIX time.
        self.read_at = 0.0

    def load(self) -> None:
        """Read the key set now. Never while serving a request."""

        self.read_at = time.time()
        client = PyJWKClient(settings.OIDC_OP_JWKS_ENDPOINT, cache_jwk_set=False, timeout=settings.OIDC_TIMEOUT)
        self.held = {key.key_id: key for key in client.get_signing_keys() if key.key_id}

    def read_since(self, changed: float) -> None:
        """Ask for a read when the provider changed the key it signs with after the last one began.

        Pocket ID publishes a key only once something signs with it, so the
        key a change brings is read when admission first learns of the change,
        ahead of the first token signed with it.
        """

        if changed > self.read_at:
            self.wanted.set()

    def find(self, kid: str) -> PyJWK:
        """The held key ``kid`` names, or ``TokenError`` and a read asked for."""

        key = self.held.get(kid)
        if key is not None:
            return key
        self.wanted.set()
        if self.held:
            logger.warning(
                "No loaded signing key has the token's key id; the key set will be read again.",
                extra={"event": "api.keys.unknown"},
            )
        else:
            logger.warning(
                "The identity provider's signing keys are not loaded, so no token can be verified yet.",
                extra={"event": "api.keys.not_loaded"},
            )
        raise KeyNotHeld("The access token was not accepted.")


KEYS = SigningKeys()


@contextmanager
def keeping_keys() -> Iterator[None]:
    """Keep ``KEYS`` current for as long as the web application runs.

    Kept whenever there is an issuer: a browser's sign-in reads them as well
    as the machine API.
    """

    if not settings.OIDC_ISSUER:
        yield
        return
    stopping = threading.Event()

    def run() -> None:
        retry = RETRIES_AFTER
        while True:
            try:
                KEYS.load()
            except Exception:  # the keys held stay; the next read tries again
                logger.exception("api.keys.load_failed")
            KEYS.wanted.clear()
            if not KEYS.held:
                # The provider may start after HQ, and every sign-in needs a key.
                if stopping.wait(retry):
                    return
                retry = min(retry * 2, REFRESH_AT_MOST_EVERY)
                continue
            if stopping.wait(REFRESH_AT_MOST_EVERY):
                return
            KEYS.wanted.wait(REFRESH_EVERY - REFRESH_AT_MOST_EVERY)
            if stopping.is_set():
                return

    thread = threading.Thread(target=run, name="hq-signing-keys", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stopping.set()
        KEYS.wanted.set()
        thread.join(STOPS_WITHIN)


def is_configured() -> bool:
    """False disables the surface fail-closed rather than trusting a default.

    Without a resource to check `aud` against, any token Pocket ID ever issued
    for any audience would verify here. An unset value must therefore mean
    "off", never "accept anything".
    """

    return bool(settings.SEVERINO_API_RESOURCE)


def verified_principal(token: str, signed_with: Callable[[float | None], Sequence[str]], interface: str) -> Principal:
    """Whom ``token`` names once verified (``token_principal``), and until when
    it stays so: its ``exp``, with the clock skew it is verified with."""

    claims = verify(token, signed_with)
    until = float(claims["exp"]) + settings.SEVERINO_API_LEEWAY_SECONDS
    return replace(token_principal(claims, interface), admitted_until=until)


def verify(token: str, signed_with: Callable[[float | None], Sequence[str]]) -> dict[str, Any]:
    """Return the claims of a valid access token, or raise.

    Signature alone is not enough and the check is not optional: a token minted
    for a *different* API resource on the same Pocket ID instance is correctly
    signed by the same key. `aud` is what stops it being accepted here.
    ``signed_with`` names the algorithm Pocket ID signed HQ's API's tokens with
    when a token says it was issued, which the signature then proves.
    """

    return decode(
        token,
        signing_key(token),
        algorithms=signed_with(_issued(token)),
        audience=settings.SEVERINO_API_RESOURCE,
        types=ACCESS_TOKEN_TYPES,
        leeway=settings.SEVERINO_API_LEEWAY_SECONDS,
    )


def _issued(token: str) -> float | None:
    """The ``iat`` a token claims, before anything proves it; None where it names none."""

    try:
        issued = jwt.decode(token, options={"verify_signature": False}).get("iat")
    except jwt.PyJWTError:
        return None
    return float(issued) if isinstance(issued, int | float) else None


def signing_key(token: str) -> PyJWK:
    """The held key ``token``'s header names, or ``TokenError``: never a read of the key set."""

    return KEYS.find(str(_header(token).get("kid") or ""))


def decode(
    token: str,
    key: PyJWK,
    *,
    algorithms: Sequence[str],
    audience: str,
    types: frozenset[str],
    leeway: float = 0,
) -> dict[str, Any]:
    """The claims of a token the issuer signed with ``key`` by one of ``algorithms`` for ``audience``, of a type in ``types``.

    The one check of every token HQ is handed, a browser's ID token and an
    agent's access token alike, so each is held to the same issuer and
    required claims. Pocket ID signs the two with their own algorithms: the
    sign-in client's, and HQ's API's. An empty audience, issuer or list of
    algorithms refuses every token.
    """

    issuer = settings.OIDC_ISSUER
    if not audience or not issuer or not algorithms:
        raise TokenError("The access token was not accepted.")
    try:
        # Anything else the provider signs (an ID token, a logout token) is
        # not the token asked for, whatever audience it names (RFC 9068
        # section 4, RFC 8725 section 3.11).
        kind = str(_header(token).get("typ") or "").lower()
        if kind not in types:
            raise jwt.InvalidTokenError(f"its type is {kind!r}")
        return jwt.decode(
            token,
            key,
            algorithms=list(algorithms),
            audience=audience,
            issuer=issuer,
            leeway=leeway,
            # Named rather than assumed. A token without `exp` never expires,
            # and PyJWT will happily accept one if nothing insists otherwise.
            # `iat` says when the provider read a person's groups (``_resolution``).
            options={"require": ["exp", "iat", "iss", "aud"]},
        )
    except jwt.PyJWTError as exc:
        raise _refused(exc) from exc


def _header(token: str) -> dict[str, Any]:
    try:
        return jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise _refused(exc) from exc


def _refused(exc: jwt.PyJWTError) -> TokenError:
    # The library's own message does not cross the boundary. It names the
    # signing key it looked for, the algorithms it would have accepted and
    # the audience it expected, which tells someone holding a rejected token
    # exactly what to change about the next one. The caller is told that the
    # token was not accepted; the reason is logged here, where it is useful
    # and unreachable.
    logger.warning("Rejected a token: %s", exc, extra={"event": "api.token.rejected"})
    return TokenError("The access token was not accepted.")


def granted(claims: dict[str, Any]) -> frozenset[str]:
    """The permissions the token's `scope` carries (RFC 9068's), in HQ's own vocabulary: never an identity scope."""

    raw = claims.get("scope")
    return frozenset(raw.split()) - IDENTITY_SCOPES if isinstance(raw, str) else frozenset()


class Ungranted(AuthorizationError):
    """A verified token that carries no HQ permission: its client is not
    granted. It still names its agent (``principal``, holding nothing), so the
    Agents page lists it with the press that grants it."""

    principal: Principal

    @classmethod
    def of(cls, principal: Principal) -> Self:
        refusal = cls.naming(
            "This token grants no HQ permissions. Grant its agent on HQ's Agents page, then sign it in again."
        )
        refusal.principal = principal
        return refusal


def token_principal(claims: dict[str, Any], interface: str) -> Principal:
    """The agent or the person's device a verified token names, on the surface it called through.

    A ``DEVICE_SCOPE`` token a registered client got through its person's
    sign-in is that person's device, never paused; every other is an agent,
    its grant never widened past its person's role. A token naming a person
    with no role is refused.
    """

    grant = granted(claims)
    device = DEVICE_SCOPE in grant
    permissions = grant - {DEVICE_SCOPE}
    # The client that presented the token, which Pocket ID's RFC 9068 access
    # tokens always name in client_id, on a delegated grant too (there `sub` is
    # the person who allowed the client). It lands in the audit log as the
    # actor, so an import can always be traced back to the credential that
    # caused it; `azp` and `sub` are read only from an issuer that omits it.
    #
    # Refused rather than defaulted: a shared placeholder actor would put two
    # unrelated credentials in one idempotency namespace. A verified action nobody can be attributed to
    # is worse than a rejected one.
    actor = claims.get("client_id") or claims.get("azp") or claims.get("sub")
    if not str(actor or "").strip():
        raise AuthorizationError(
            "This token names no client. HQ needs a `client_id`, `azp` or `sub` claim to record who acted."
        )
    actor = str(actor).strip()
    person_key = _person_key(claims, actor)
    if not permissions:
        raise Ungranted.of(Principal(actor, interface, frozenset(), person_key=person_key))
    resolution = _resolution(claims) if person_key else None
    if not device:
        return agent_principal(actor, interface, permissions, person_key=person_key, resolution=resolution)
    if not is_agent(interface):
        raise ValueError(f"{interface!r} is not an interface a token reaches HQ through.")
    _require_a_persons_client(claims, person_key)
    return device_principal(actor, permissions, grant, person_key=person_key, resolution=resolution)


def _resolution(claims: dict[str, Any]) -> roles.Resolution:
    """The role a person's token resolves from its groups, as the provider read them when it minted the token.

    Without the claim the token is not accepted, never held to the role HQ
    kept, since the client chooses whether to ask for it (docs/Security.md#roles).
    """

    issued = claims.get("iat")
    if not isinstance(claims.get("groups"), list) or not isinstance(issued, int | float):
        raise TokenError(
            "This token carries no `groups` claim, so HQ cannot tell its person's role. "
            "Sign the client in again, asking for the `groups` scope."
        )
    return roles.Resolution(roles.resolved(claims), datetime.fromtimestamp(issued, UTC))


def _person_key(claims: dict[str, Any], actor: str) -> str:
    """The sign-in key of the person who signed this token in, or "" for a client's own token.

    A client's own token is only one whose subject is Pocket ID's name for
    the client itself (``client-<client_id>``). A subject that names no
    person otherwise (none, or the actor it was read as) is refused, since
    a token with no person behind it is held to nothing rather than to its
    whole grant.
    """

    subject = str(claims.get("sub") or "").strip()
    if subject == f"client-{claims.get('client_id') or actor}":
        return ""
    if not subject or subject == actor:
        raise AuthorizationError(
            "This token names no person, and its subject is not its client's own "
            "(client-<client_id>), so HQ holds it to nothing."
        )
    return sign_in_subject(settings.OIDC_ISSUER, subject)


def _require_a_persons_client(claims: dict[str, Any], person_key: str) -> None:
    """Refuse a device standing whose token is not a registered client acting for a person.

    The scope is given per registered client, on a grant a person allowed; a
    token that carries it otherwise came through a grant meant for many
    clients or for none, which is a misconfiguration to fix, never a device.
    """

    client = str(claims.get("client_id") or "")
    if not REGISTERED.fullmatch(client):
        raise AuthorizationError.naming(
            f"This token carries {DEVICE_SCOPE!r} but names no registered client in `client_id`. "
            "Grant that scope only to your own device clients on the Pocket ID API resource."
        )
    if not person_key:
        raise AuthorizationError.naming(
            f"This token carries {DEVICE_SCOPE!r} without a signed-in account. Sign in on the device to get its token."
        )
