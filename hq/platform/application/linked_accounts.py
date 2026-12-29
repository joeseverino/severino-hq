"""Accounts elsewhere that a person's sign-in says are theirs.

The identity provider carries them as claims (``github: <login>``). HQ keeps the
latest one per provider against the user, so work that runs with no session
behind it (a sweep of what they star) knows whose account to read.
"""

import hashlib
import logging
import re
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from django.db import IntegrityError, transaction
from django.utils import timezone
lazy from django.contrib.auth import get_user_model
lazy from django.contrib.auth.models import User

from hq.platform.core.columns import longest
from hq.platform.core.models import LinkedAccount
lazy from hq.domains.control_plane.observations.github import PROFILE_KIND
lazy from hq.domains.control_plane.provider_adapters.github import ACCOUNT_KIND, CODE_SLOT
lazy from hq.domains.control_plane.sealed_secret import sealed_slots
lazy from hq.platform.core.audit import say_on_delete, say_on_save

from .projection import projected
lazy from .sweep_verdict import asked

# The claim that carries the tailnet login a person's provider signs as theirs.
TAILNET_CLAIM = "tailscale_principal"
# How a tailnet login is a person, as each page says it.
EXACT = "exact principal"
SIGNED = "SSO-signed principal link"

if TYPE_CHECKING:
    from hq.domains.control_plane.models import ManagedResource, OperationRequest
    from hq.domains.control_plane.provider_adapters.github import AccountInput, GitHubGrantKept

logger = logging.getLogger("severino.auth")

# GitHub's own rule for a login: letters, digits and single hyphens, neither
# first nor last, at most 39 characters.
_GITHUB_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")


def claimed_github_login(payload: Mapping[str, Any]) -> str:
    """The ``github`` claim, when it is a login GitHub could have issued; else ""."""

    value = payload.get(LinkedAccount.Provider.GITHUB)
    if not isinstance(value, str):
        return ""
    value = value.strip()
    return value if _GITHUB_LOGIN.match(value) else ""


def claimed_tailnet_login(payload: Mapping[str, Any]) -> str:
    """The ``tailscale_principal`` claim, when it is one login that fits; else ""."""

    value = payload.get(TAILNET_CLAIM)
    if not isinstance(value, str):
        return ""
    value = value.strip()
    return value if len(value) <= longest(LinkedAccount, "login") else ""


def tailnet_agreement(owner: str, *, names: Iterable[str], signed: str) -> str:
    """How the tailnet login ``owner`` is the person ``names`` and ``signed``
    describe: ``EXACT`` when it is one of their names, ``SIGNED`` when their
    provider signed it as theirs, "" when neither.

    The one rule for whether a device's tailnet owner and a sign-in are one
    person, for a browser's session and an agent's token alike. Equal without
    case, or not at all: a similar name never counts.
    """

    login = owner.strip().casefold()
    if not login:
        return ""
    if login in {name.strip().casefold() for name in names if name.strip()}:
        return EXACT
    return SIGNED if login == signed.strip().casefold() else ""


def tailnet_agreement_of(owner: str, user, signed: str) -> str:
    """``tailnet_agreement`` for ``user``, whose provider last signed ``signed`` as their tailnet login."""

    return tailnet_agreement(owner, names=(user.get_username(), user.email), signed=signed)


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
    _record(user, LinkedAccount.Provider.TAILNET, claimed_tailnet_login(payload))


def _record(user, provider: LinkedAccount.Provider, login: str) -> None:
    with transaction.atomic():
        found = LinkedAccount.objects.select_for_update().filter(user=user, provider=provider).first()
        if found is not None and found.login == login:
            return
        if not login:
            if found is not None:
                say_on_delete(found, f"Your HQ account is no longer linked to {found.named}")
                found.delete()
            return
        account = found or LinkedAccount(user=user, provider=provider)
        account.login = login
        account.updated_at = timezone.now()
        say_on_save(account, f"Your HQ account is linked to {account.named}")
        try:
            with transaction.atomic():
                account.save()
                if provider == LinkedAccount.Provider.GITHUB:
                    # The link is what is recorded: the read is HQ's own.
                    asked((PROFILE_KIND,), account.updated_at)
        except IntegrityError:
            # Another person's sign-in already names it, and one account is one person's.
            logger.warning(
                "A sign-in claims a %s account another person holds; it is not recorded.",
                provider,
                extra={"event": "auth.linked_account.taken"},
            )


def linked_login(user, provider: LinkedAccount.Provider) -> str:
    """The login a user's sign-in last claimed for ``provider``, or ""."""

    found = LinkedAccount.objects.filter(user=user, provider=provider).values_list("login", flat=True).first()
    return found or ""


def github_account_of(person: int) -> LinkedAccount | None:
    return LinkedAccount.objects.filter(user=person, provider=LinkedAccount.Provider.GITHUB).first()


def handed(resource: ManagedResource) -> AccountInput:
    """What the controller connects or ends ``resource``'s person's account from."""

    linked = github_account_of(resource.spec["person"]) if resource.spec["wants"] == "disconnect" else None
    return {"code": sealed_slots(resource.key).get(CODE_SLOT), "grant": (linked.grant if linked else "") or None}


@transaction.atomic
def keep_grant(kept: GitHubGrantKept) -> str:
    """Keep a grant the controller made in place of the one it was made from,
    or that GitHub ended that one; why not, in a sentence, where HQ does not."""

    person, grant, account = kept["person"], kept["now"] or "", kept["account"]
    held = LinkedAccount.objects.select_for_update().filter(user=person, provider=LinkedAccount.Provider.GITHUB)
    linked = held.first()
    if linked is not None and grant and linked.grant == grant:
        # Handed over again, the answer to the first lost.
        return ""
    if (linked.grant if linked else "") != (kept["was"] or ""):
        return "Another grant took this one's place."
    if account is None:
        if linked is None:
            return "The person's GitHub account is not connected."
        if grant:
            # One in place of another is upkeep, which no audit row says.
            held.update(grant=grant)
            return ""
        linked.grant = ""
        say_on_save(linked, f"GitHub ended HQ's access to {linked.named}")
        linked.save()
        return ""
    number = str(account["id"])
    taken = LinkedAccount.objects.filter(provider=LinkedAccount.Provider.GITHUB, account_id=number)
    if taken.exclude(user=person).exists():
        return "That GitHub account is connected to another person in HQ."
    linked = linked or LinkedAccount(user_id=person, provider=LinkedAccount.Provider.GITHUB)
    linked.login, linked.account_id, linked.grant, linked.updated_at = account["login"], number, grant, timezone.now()
    say_on_save(linked, f"Connected {linked.named}")
    linked.save()
    asked((PROFILE_KIND,), linked.updated_at)
    return ""


def account_ended(operation: OperationRequest) -> None:
    """Forget a person's account as the controller's work to disconnect it
    ends, whatever GitHub answered: HQ holds nothing of it from here."""

    resource = operation.resource
    if resource is None or resource.kind != ACCOUNT_KIND or resource.spec["wants"] != "disconnect":
        return
    if (linked := github_account_of(resource.spec["person"])) is not None:
        say_on_delete(linked, f"Disconnected {linked.named}")
        linked.delete()


def sign_in_subject(issuer: str, subject: str) -> str:
    """The key a sign-in binds a user to: this issuer's name for this person."""

    return hashlib.sha256(f"{issuer}\0{subject}".encode()).hexdigest()


@projected
def signed_in_as(key: str) -> User | None:
    """The person whose sign-in key is ``key`` with their role, or None for none or nobody HQ knows.

    An answer reads them once: admission, the audit and a role each ask.
    """

    if not key:
        return None
    people = get_user_model()._default_manager.select_related("person_role")
    return people.filter(linked_accounts__provider=LinkedAccount.Provider.SIGN_IN, linked_accounts__login=key).first()


def bind_sign_in(user, key: str) -> None:
    """Hold ``user`` to the subject that signed in as them, from now on."""

    if user.pk is not None and key:
        _record(user, LinkedAccount.Provider.SIGN_IN, key)
