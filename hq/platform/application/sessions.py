"""Ending the HQ sessions a person holds: every one, or those of one identity provider session."""

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Literal, TypedDict

from django.conf import settings
from django.contrib.auth import SESSION_KEY
from django.db import transaction
from django.utils import timezone
lazy from django.contrib.auth import get_user_model
lazy from django.contrib.sessions.models import Session

from hq.platform.core.audit import record_event
from hq.platform.core.models import AuditLog

from .command_fields import Describe
from .linked_accounts import SIGN_IN, sign_in_subject
from .ui import counted
lazy from . import tokens
lazy from .capabilities import run_capability
lazy from .refusal_codes import Door, answered_by
lazy from .refusal_status import refusal_of
lazy from .security import Principal

# The capability the identity provider's back-channel logout runs.
SIGN_OUT = "session.sign_out"
# The identity provider's session (the ID token's `sid`) an HQ session was signed in from.
PROVIDER_SESSION_KEY = "oidc_sid"


@dataclass(frozen=True, slots=True)
class SignOutCommand:
    subject: Annotated[str, Describe("Pocket ID's subject for the account it signed out.")]
    sid: Annotated[str, Describe("Pocket ID's session it ended; blank for every session.")] = ""


class SessionsEnded(TypedDict):
    """The sessions ended for the account the identity provider signed out."""

    ok: Literal[True]
    sessions: Annotated[int, Describe("How many sessions the call ended.")]


def sign_out(command: SignOutCommand) -> SessionsEnded:
    """Sign the person the identity provider signed out, by its subject, out of their live sessions.

    With a provider ``sid``, only those signed in from it end, and any that
    kept none. A subject no sign-in names has no session here, so nothing is
    done. A session row is keyed by nothing else, so each is read for whose it
    is. The account is untouched, so a break-glass password still works.
    """

    key = sign_in_subject(settings.OIDC_ISSUER, command.subject.strip())
    users = get_user_model()._default_manager
    user = users.filter(linked_accounts__provider=SIGN_IN, linked_accounts__login=key).first()
    if user is None:
        return {"ok": True, "sessions": 0}
    sid = command.sid
    with transaction.atomic():
        theirs = [
            session.session_key
            for session in Session.objects.filter(expire_date__gt=timezone.now()).iterator()
            if str((data := session.get_decoded()).get(SESSION_KEY, "")) == str(user.pk)
            and (not sid or data.get(PROVIDER_SESSION_KEY, "") in {"", sid})
        ]
        Session.objects.filter(session_key__in=theirs).delete()
        record_event(
            action=AuditLog.Action.LOGOUT,
            obj=user,
            type_label="User",
            message=f"{user} signed out of {counted(len(theirs), 'session')}: the identity provider signed them out",
            metadata={"sessions": len(theirs)},
            user=user,
            required=True,
        )
    return {"ok": True, "sessions": len(theirs)}


logger = logging.getLogger("severino.auth")

LOGOUT_TOKEN_TYPES = frozenset({"logout+jwt"})
LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"


class Ended(StrEnum):
    """What HQ made of a logout token, wherever it arrived."""

    # The sessions it names are ended, or were by the same token before.
    ENDED = "ended"
    # The token's fault: not a logout token of HQ's client, or a jti spent on another subject.
    REFUSED = "refused"
    # HQ's: the provider sends it again.
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Logout:
    ended: Ended
    # The person it names, once the token is verified; "" for one refused unread.
    subject: str = ""


def end_sessions(token: str, *, principal: Principal) -> Logout:
    """End the HQ sessions a back-channel logout ``token`` names, once it
    verifies: the one way a logout is acted on, whether the provider posted
    it here or through the events Worker on HQ's host.

    ``principal`` is the door's that carried the token, so the sign-out is
    written as the provider's act through it: HQ's logout endpoint, or the
    controller, whose binding is in force on the bridge.
    """

    try:
        claims = tokens.decode(
            token,
            tokens.signing_key(token),
            algorithms=(settings.OIDC_RP_SIGN_ALGO,),
            audience=settings.OIDC_RP_CLIENT_ID,
            types=LOGOUT_TOKEN_TYPES,
        )
    except tokens.TokenError:
        return Logout(Ended.REFUSED)
    subject = claims.get("sub")
    events = claims.get("events")
    # What a logout token holds that decode does not ask of every token
    # (section 2.6): its event, no nonce, so an ID token is never one, and a subject.
    if not isinstance(events, dict) or LOGOUT_EVENT not in events or "nonce" in claims:
        logger.warning("Rejected a logout token that is not one.", extra={"event": "auth.logout.rejected"})
        return Logout(Ended.REFUSED)
    if not isinstance(subject, str) or not subject.strip():
        logger.warning("Rejected a logout token naming nobody.", extra={"event": "auth.logout.rejected"})
        return Logout(Ended.REFUSED)
    jti = claims.get("jti")
    # Required by section 2.4, and the retry key that makes a redelivered token act once.
    if not isinstance(jti, str) or not jti:
        logger.warning("Rejected a logout token with no jti.", extra={"event": "auth.logout.rejected"})
        return Logout(Ended.REFUSED, subject.strip())
    ran = run_capability(
        SIGN_OUT,
        {"subject": subject.strip(), "sid": str(claims.get("sid") or "")},
        principal=principal,
        idempotency_key=jti,
    )
    if ran.answer.get("ok"):
        return Logout(Ended.ENDED, subject.strip())
    code = refusal_of(ran.answer).code
    logger.warning("A logout token was not acted on: %s.", code, extra={"event": "auth.logout.rejected"})
    # A jti that is no retry key, or one already spent on another subject, is the
    # token's fault; anything else is HQ's, which the provider retries.
    return Logout(Ended.REFUSED if code in answered_by(Door.RETRY_KEY) else Ended.FAILED, subject.strip())
