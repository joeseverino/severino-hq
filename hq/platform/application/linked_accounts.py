"""Accounts elsewhere that a person's sign-in says are theirs.

The identity provider carries them as claims (``github: <login>``). HQ keeps the
latest one per provider against the user, so work that runs with no session
behind it (a sweep of what they star) knows whose account to read.
"""

import hashlib
import logging
import re
from collections.abc import Mapping
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone

from hq.platform.core.models import LinkedAccount
lazy from hq.platform.core.audit import say_on_delete, say_on_save

GITHUB = "github"
# The identity provider's own subject for the person: the one claim that names
# them and never changes. Kept as a digest of issuer and subject, which fits the
# column whatever length the provider's subjects are.
SIGN_IN = "oidc"

logger = logging.getLogger("severino.auth")

# GitHub's own rule for a login: letters, digits and single hyphens, neither
# first nor last, at most 39 characters.
_GITHUB_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")


def claimed_github_login(payload: Mapping[str, Any]) -> str:
    """The ``github`` claim, when it is a login GitHub could have issued; else ""."""

    value = payload.get(GITHUB)
    if not isinstance(value, str):
        return ""
    value = value.strip()
    return value if _GITHUB_LOGIN.match(value) else ""


def verified_email(claims: Mapping[str, Any]) -> str:
    """The address the provider stands behind, or "": an unverified one is the person's own say-so."""

    email = claims.get("email")
    if not isinstance(email, str) or claims.get("email_verified") is not True:
        return ""
    return email.strip().lower()


def record_claimed_accounts(user, payload: Mapping[str, Any]) -> None:
    """Keep what this sign-in claims, and forget what it no longer does."""

    if user.pk is None:
        return
    _record(user, GITHUB, claimed_github_login(payload))


def _record(user, provider: str, login: str) -> None:
    with transaction.atomic():
        found = LinkedAccount.objects.select_for_update().filter(user=user, provider=provider).first()
        if found is not None and found.login == login:
            return
        if not login:
            if found is not None:
                say_on_delete(found, f"Your sign-in is no longer linked to the {provider} account {found.login}")
                found.delete()
            return
        account = found or LinkedAccount(user=user, provider=provider)
        account.login = login
        account.updated_at = timezone.now()
        say_on_save(account, f"Your sign-in is linked to the {provider} account {login}")
        try:
            with transaction.atomic():
                account.save()
        except IntegrityError:
            # Another person's sign-in already names it, and one account is one person's.
            logger.warning(
                "A sign-in claims a %s account another person holds; it is not recorded.",
                provider,
                extra={"event": "auth.linked_account.taken"},
            )


def linked_login(user, provider: str) -> str:
    """The login a user's sign-in last claimed for ``provider``, or ""."""

    found = LinkedAccount.objects.filter(user=user, provider=provider).values_list("login", flat=True).first()
    return found or ""


def sign_in_subject(issuer: str, subject: str) -> str:
    """The key a sign-in binds a user to: this issuer's name for this person."""

    return hashlib.sha256(f"{issuer}\0{subject}".encode()).hexdigest()


def bind_sign_in(user, key: str) -> None:
    """Hold ``user`` to the subject that signed in as them, from now on."""

    if user.pk is not None and key:
        _record(user, SIGN_IN, key)
