"""Ending the HQ sessions a person holds: every one, or those of one identity provider session."""

from dataclasses import dataclass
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
