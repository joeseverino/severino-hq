"""Pocket ID / OIDC authentication integration."""

import logging
import time
from datetime import datetime, timedelta
from typing import Any, override

import requests
from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, SESSION_KEY, get_user_model, load_backend, logout
from django.contrib.sessions.backends.base import UpdateError
from django.core.exceptions import PermissionDenied, SuspiciousOperation
from mozilla_django_oidc.auth import OIDCAuthenticationBackend
lazy from django.http import HttpResponse
lazy from django.urls import Resolver404, resolve
lazy from django.utils import timezone

lazy from hq.platform.application import roles, tokens
lazy from hq.platform.application.avatars import SESSION_KEY as PICTURE_SESSION_KEY, remember_avatar
lazy from hq.platform.application.linked_accounts import (
    bind_sign_in,
    record_claimed_accounts,
    sign_in_subject,
    signed_in_as,
    verified_email,
)
lazy from hq.platform.application.sessions import PROVIDER_SESSION_KEY
lazy from hq.platform.core import outbound_allowed, sign_in_key, speculation
lazy from hq.platform.core.attribution import signing_in
lazy from hq.platform.core.audit import record_event
lazy from hq.platform.core.models import AuditLog, LinkedAccount, SessionGrant

from .write_bounds import NOTHING, Bound, writes

logger = logging.getLogger("severino.auth")


# Why the last sign-in did not finish, for the page it lands on.
SSO_FAILURE_SESSION_KEY = "oidc_failure"
# What the sign-in page says when the host's signer gives no assertion: the
# page is anyone's, so why is the audit row's and the log's alone.
SIGNER_REFUSED = "HQ could not sign its sign-in. An operator can read why in HQ's audit log."
# When this session's person signed in.
SIGNED_IN_SESSION_KEY = "signed_in_at"

# A stranger who starts a handshake, or answers one HQ did not start, gets a
# session row; a refused sign-in's audit row needs the provider's own answer.
HANDSHAKE = Bound(
    "sign-in handshake",
    "one session row a handshake, deleted each day once it has expired",
)


def sso_only() -> bool:
    """Whether no password backend is installed."""

    backends = tuple(settings.AUTHENTICATION_BACKENDS)
    return bool(backends) and not any(name.endswith("ModelBackend") for name in backends)


def _refuse(request, reason: str, detail: str = "") -> None:
    """Audit a refused sign-in and keep its reason for the page it lands on.

    Every refusal comes through here, since the login page reads a sign-in
    with no reason as one the person cancelled. ``detail`` is what only an
    operator reads, in the audit row: the page is anyone's.
    """

    record_event(action=AuditLog.Action.DENIED, type_label="Sign-in", message=detail or reason)
    request.session[SSO_FAILURE_SESSION_KEY] = reason


class HQOIDCAuthenticationBackend(OIDCAuthenticationBackend):
    """Map approved Pocket ID users onto Django users."""

    # The claims get_userinfo read in this sign-in.
    _userinfo: dict[str, Any] | None = None
    # The role verify_claims resolved for this sign-in, which get_or_create_user writes.
    _role = ""

    @override
    def authenticate(self, request, **kwargs):
        """A provider that refuses the exchange, or a token HQ refuses, is a failed sign-in, not a crash.

        The library raises out of ``authenticate()`` when the token endpoint
        answers an error, which Django turns into a 500. And the failure URL
        is the login page, which with single sign-on only goes straight back to
        the provider, so it has to be told why it stopped (``sso_failed``).
        The library raises only once it has a request to read the code from.
        """

        detail = ""
        try:
            with outbound_allowed.allowed("oidc"):
                user = super().authenticate(request, **kwargs)
                if user is not None:
                    with signing_in(user.get_username()):
                        self._remember_picture(user)
                return user
        except requests.RequestException as exc:
            status = exc.response.status_code if exc.response is not None else None
            reason = (
                "Pocket ID refused HQ's sign-in key. Register the public key `manage.py sign_in_key` prints "
                "as the client's federated credential."
                if status in (400, 401)
                else "HQ could not reach Pocket ID to finish signing in."
            )
            logger.warning(reason, extra={"event": "auth.sso.exchange_failed", "status": status})
        except tokens.TokenError:
            reason = "HQ could not verify the sign-in Pocket ID sent. Sign in again."
        except sign_in_key.SignerError as exc:
            reason, detail = SIGNER_REFUSED, f"{exc} {exc.command}".strip()
            logger.warning(detail, extra={"event": "auth.sso.signer_failed"})
        _refuse(request, reason, detail)
        return None

    @staticmethod
    @override
    def get_settings(attr, *args):
        # The library's constructor reads a client secret, which HQ never holds.
        if attr == "OIDC_RP_CLIENT_SECRET":
            return None
        return OIDCAuthenticationBackend.get_settings(attr, *args)

    @override
    def get_token(self, payload):
        """The exchange of a code or a refresh token, the client proven by a
        signed assertion (RFC 7523) in place of a secret."""

        proven = {name: value for name, value in payload.items() if name != "client_secret"}
        proven |= {"client_assertion_type": sign_in_key.ASSERTION_TYPE, "client_assertion": sign_in_key.assertion()}
        granted = super().get_token(proven)
        # For the session it signs in (``keep_grant``), which no session or log ever holds.
        self.request.refresh_token = str(granted.get("refresh_token") or "")
        return granted

    def renew(self, request, grant: SessionGrant) -> bool:
        """Whether the provider, handed ``grant``'s refresh token, still says
        what it said at the sign-in of the session on ``request``: every check
        of a sign-in again, and that it speaks of the same person. Raises
        where the provider refused or did not answer."""

        self.request = request
        session, grants = request.session, SessionGrant.objects.filter(pk=grant.pk)
        granted = self.get_token(
            {
                "client_id": self.OIDC_RP_CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": grant.refresh_token,
            }
        )
        # Kept before anything else can fail: the one it was handed is spent.
        if request.refresh_token:
            grants.update(refresh_token=request.refresh_token)
        access_token, id_token = granted.get("access_token"), str(granted.get("id_token") or "")
        # A renewed ID token answers no nonce of the browser's (OpenID Connect Core 12.2).
        payload = self.get_payload_data(id_token, self.retrieve_matching_jwk(id_token))
        user = self.get_or_create_user(access_token, id_token, payload)
        if user is None or not user.is_active or str(user.pk) != session[SESSION_KEY]:
            raise SuspiciousOperation("The renewal named another person.")
        self.store_tokens(access_token, id_token)
        said = {name: session[name] for name in ("oidc_id_token", PROVIDER_SESSION_KEY, SIGNED_IN_SESSION_KEY)}
        # Read again, since another request may have written it, or a logout ended it, while the provider answered.
        request.session = session.__class__(session.session_key)
        if SESSION_KEY not in request.session:
            return False
        renew_at = _next_renewal()
        request.session.update({**said, "oidc_id_token_expiration": renew_at.timestamp()})
        request.session.save()
        grants.update(renew_at=renew_at, confirmed_at=timezone.now())
        request.user = self.get_user(user.pk)
        return True

    @override
    def retrieve_matching_jwk(self, token):
        """The key the machine API holds, so a sign-in never fetches the key set.

        A key not held is a refused sign-in, and a read of the key set asked
        for, so the person's next try finds it.
        """

        return tokens.signing_key(token)

    @override
    def get_payload_data(self, token, key):
        """The claims of an ID token for this client, checked as every token HQ is handed.

        The library decodes with `verify_aud: False` and no issuer; this is
        the machine API's one check, with HQ's client as the audience. OpenID
        Connect adds `azp` to its ID token validation, which PyJWT does not read.
        """

        client_id = settings.OIDC_RP_CLIENT_ID
        payload = tokens.decode(
            token, key, algorithms=(settings.OIDC_RP_SIGN_ALGO,), audience=client_id, types=tokens.ID_TOKEN_TYPES
        )
        if payload.get("type") != "id-token":
            logger.warning("Rejected a token that is not an ID token.", extra={"event": "api.token.rejected"})
            raise tokens.TokenError("The token is not an ID token.")
        audience = payload["aud"]
        if not isinstance(audience, str) and len(audience) > 1 and payload.get("azp") != client_id:
            logger.warning("Rejected an ID token authorized for another party.", extra={"event": "api.token.rejected"})
            raise tokens.TokenError("The ID token was authorized for another party.")
        return payload

    @override
    def get_userinfo(self, access_token, id_token, payload):
        """Kept for the rest of this sign-in: the picture claim is read from it."""

        self._userinfo = super().get_userinfo(access_token, id_token, payload)
        return self._userinfo

    @override
    def get_or_create_user(self, access_token, id_token, payload):
        user = super().get_or_create_user(access_token, id_token, payload)
        if user is None:
            return None
        with signing_in(user.get_username()):
            bind_sign_in(user, self._subject_key(payload))
            record_claimed_accounts(user, payload)
            if self._role:
                roles.assign(user, self._role)
        session = self.request.session
        session.setdefault(SIGNED_IN_SESSION_KEY, timezone.now().isoformat())
        # The provider's session, whose logout ends this one.
        session[PROVIDER_SESSION_KEY] = str(payload.get("sid") or "")
        # When they last used their passkey there, for a press that waits for it (``passkey.prove``).
        self.request.auth_time = payload.get("auth_time")
        return user

    def _remember_picture(self, user) -> None:
        """Keep the person's picture, and tell the session which one it is.

        Never a reason for a sign-in to fail: whatever goes wrong here, the
        person is still who the provider said, without a picture.
        """

        try:
            claims = self._userinfo or {}
            digest = remember_avatar(user, str(claims.get("picture") or "").strip(), issuer=settings.OIDC_ISSUER)
        except Exception:  # noqa: BLE001 - a picture must not stop a sign-in
            logger.warning("The picture could not be kept.", extra={"event": "auth.avatar.failed"})
            return
        if digest:
            self.request.session[PICTURE_SESSION_KEY] = digest
        else:
            self.request.session.pop(PICTURE_SESSION_KEY, None)

    @override
    def verify_claims(self, claims):
        preferred_username = claims.get("preferred_username", "").strip()
        email = claims.get("email", "").strip().lower()
        if (not preferred_username and not email) or not self._subject_key(claims):
            _refuse(self.request, "Pocket ID did not say who this account is, so HQ cannot sign it in.")
            return False

        if not settings.SEVERINO_OIDC_ROLE_GROUPS:
            reason = "Sign-in is closed until HQ's settings name the groups allowed in."
            _refuse(self.request, reason)
            raise PermissionDenied(reason)
        if (role := roles.resolved(claims)) is None:
            _refuse(self.request, "Pocket ID did not say which groups you are in, so HQ cannot sign you in.")
            return False
        self._role = role
        if not self._role:
            if (person := signed_in_as(self._subject_key(claims))) is not None:
                with signing_in(person.get_username()):
                    roles.assign(person, self._role)
            _refuse(self.request, "Your account isn't in a group with access. Ask an operator to add you.")
        return bool(self._role)

    @override
    def get_user(self, user_id):
        """The session's person, with their role, so a request reads it without a query of its own."""

        # get, as the library's own does: first() would order a lookup by key.
        try:
            return self.UserModel.objects.select_related("person_role").get(pk=user_id)
        except self.UserModel.DoesNotExist:
            return None

    @staticmethod
    def _subject_key(claims) -> str:
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.strip():
            return ""
        return sign_in_subject(settings.OIDC_ISSUER, subject.strip())

    @override
    def filter_users_by_claims(self, claims):
        """The user this subject signed in as before; else one not yet bound, by verified address.

        A name is something a person can change and an unverified address is
        one they typed, so neither finds an account. An address the provider
        verified introduces a subject to an account nobody has signed in to by
        subject yet; after that the subject alone decides, so renaming someone
        does not hand them another person's account.
        """

        key = self._subject_key(claims)
        if not key:
            return self.UserModel.objects.none()
        bound = self.UserModel.objects.filter(
            linked_accounts__provider=LinkedAccount.Provider.SIGN_IN, linked_accounts__login=key
        )
        if bound.exists():
            return bound
        email = verified_email(claims)
        if not email:
            return self.UserModel.objects.none()
        return self.UserModel.objects.exclude(linked_accounts__provider=LinkedAccount.Provider.SIGN_IN).filter(
            email__iexact=email
        )

    @override
    def create_user(self, claims):
        email = verified_email(claims)
        username = claims.get("preferred_username", "").strip() or email.split("@", 1)[0] or claims.get("sub", "")
        username = self._unique_username(username)

        user = self.UserModel.objects.create_user(
            username=username,
            email=email,
            first_name=claims.get("given_name", "")[:150],
            last_name=claims.get("family_name", "")[:150],
        )
        user.set_unusable_password()
        user.save(update_fields=["password"])
        return user

    @override
    def update_user(self, user, claims):
        changed = []
        mappings = {
            "email": verified_email(claims),
            "first_name": claims.get("given_name", "")[:150],
            "last_name": claims.get("family_name", "")[:150],
        }
        for field, value in mappings.items():
            if value and getattr(user, field) != value:
                setattr(user, field, value)
                changed.append(field)
        if changed:
            user.save(update_fields=changed)
        return user

    def _unique_username(self, base):
        base = (base or "oidc-user")[:140]
        User = get_user_model()
        candidate = base
        suffix = 2
        while User.objects.filter(username=candidate).exists():
            candidate = f"{base[:140]}-{suffix}"
            suffix += 1
        return candidate


# How long after a request took a renewal another may try, where the provider
# did not answer it: inside the minute Pocket ID still takes a refresh token it
# has rotated (``refreshTokenGracePeriod``), so an answer lost on its way ends nothing.
RETRY_AFTER = timedelta(seconds=45)
# How long a session goes on while the provider cannot confirm it.
CONFIRMED_WITHIN = timedelta(hours=1)


def _next_renewal() -> datetime:
    return timezone.now() + timedelta(seconds=settings.OIDC_RENEW_ID_TOKEN_EXPIRY_SECONDS)


def keep_grant(request) -> None:
    """Keep what the session signed in on ``request`` renews with, in its own
    row; a sign-in granted no refresh token adds none, and a session a logout
    ended while the provider answered stays ended."""

    token = getattr(request, "refresh_token", "")
    if token and SESSION_KEY in request.session:
        # The row names the session's, so that is stored first.
        try:
            request.session.save()
        except UpdateError:
            return
        granted = {"refresh_token": token, "renew_at": _next_renewal(), "confirmed_at": timezone.now()}
        SessionGrant.objects.update_or_create(session_id=request.session.session_key, defaults=granted)


@writes(NOTHING)
class HQSessionRenewal:
    """Renews a signed-in session with the provider, in the request that finds it due.

    One request takes the renewal (a conditional update of the session's
    ``SessionGrant``) and is answered once it ends; any that arrive meanwhile
    are answered as usual, and a prefetch takes none. A session the provider
    refuses, or that holds nothing to renew with, ends here, so the request
    is answered as any signed-out one.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        named = request.session.get(BACKEND_SESSION_KEY)
        if named and named not in settings.AUTHENTICATION_BACKENDS:
            # Signed in through a backend this release does not have: Django reads it as nobody's.
            request.session.flush()
        elif named and request.session.get("oidc_id_token_expiration", 0) <= time.time() and _asks_a_session(request):
            backend = load_backend(named)
            if isinstance(backend, HQOIDCAuthenticationBackend):
                try:
                    speculation.refuse("it renews the session")
                except speculation.Speculative:
                    # Never sent: the refusal is recorded, and speculation answers it.
                    return HttpResponse(status=503)
                if not _stands(request, backend):
                    logout(request)
        return self.get_response(request)


def _asks_a_session(request) -> bool:
    """Whether the route needs one: a sign-in or a sign-out under way renews nothing."""

    try:
        return getattr(resolve(request.path_info).func, "login_required", True)
    except Resolver404:
        return False


def _stands(request, backend: HQOIDCAuthenticationBackend) -> bool:
    """Whether the session on ``request``, whose renewal is due, goes on."""

    grants = SessionGrant.objects.filter(session_id=request.session.session_key)
    grant, now = grants.first(), timezone.now()
    if grant is None:
        return False
    if grant.renew_at > now or not grants.filter(renew_at=grant.renew_at).update(renew_at=now + RETRY_AFTER):
        # Renewed since this request read its session, or being renewed by another.
        return True
    try:
        with outbound_allowed.allowed("oidc"):
            return backend.renew(request, grant)
    except requests.RequestException as exc:
        status = exc.response.status_code if exc.response is not None else None
        refused = status is not None and 400 <= status < 500 and status not in (408, 429)
    except tokens.KeyNotHeld, sign_in_key.SignerError:
        status, refused = None, False
    except tokens.TokenError, SuspiciousOperation, PermissionDenied:
        status, refused = None, True
    logger.warning(
        "Pocket ID refused to renew a session, which ends."
        if refused
        else "A session could not be renewed now, and is tried again.",
        extra={"event": "auth.session.not_renewed", "status": status},
    )
    return not refused and grant.confirmed_at > now - CONFIRMED_WITHIN
