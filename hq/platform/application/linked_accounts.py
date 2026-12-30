"""Accounts elsewhere that are a person's, one per provider.

A tailnet login is a claim of their sign-in, kept as the last one said it. A
GitHub account is one GitHub proved is theirs (``github_account``), kept with
the grant that lets HQ act there as them.
"""

import hashlib
import logging
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from django.db import IntegrityError, transaction
from django.utils import timezone
lazy from django.contrib.auth import get_user_model
lazy from django.contrib.auth.models import User

from hq.platform.core.columns import longest
from hq.platform.core.models import AuditLog, LinkedAccount
lazy from hq.domains.control_plane.observations.github import PROFILE_KIND, InstallationRecord
lazy from hq.domains.control_plane.provider_adapters.github_account import (
    ACCOUNT_KIND,
    CODE_SLOT,
    GitHubAuthor,
    GitHubMadeAs,
)
lazy from hq.domains.control_plane.sealed_secret import sealed_slots
lazy from hq.platform.core.audit import audited_labels, say_on_delete, say_on_save

from .projection import projected
lazy from .facts import last_held
lazy from .labels import dotted, say
lazy from .quoted import Quoted
lazy from .resource_operations import acting_for
lazy from .roles import holds_now
lazy from .security import Capability, consenter, is_interactive, person_of
lazy from .sweep_verdict import asked
lazy from .tables import Fact, Said

# The claim that carries the tailnet login a person's provider signs as theirs.
TAILNET_CLAIM = "tailscale_principal"
# How a tailnet login is a person, as each page says it.
EXACT = "exact principal"
SIGNED = "SSO-signed principal link"

if TYPE_CHECKING:
    from hq.domains.control_plane.models import ManagedResource, OperationRequest
    from hq.domains.control_plane.provider_adapters.github_account import AccountInput, GitHubAsApp, GitHubGrantKept

    from .security import Principal

logger = logging.getLogger("severino.auth")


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
        except IntegrityError:
            # Another person's sign-in already names it, and one account is one person's.
            logger.warning(
                "A sign-in claims a %s account another person holds; it is not recorded.",
                provider,
                extra={"event": "auth.linked_account.taken"},
            )


def linked_login(user, provider: LinkedAccount.Provider) -> str:
    """The login of the account a user has at ``provider``, or ""."""

    found = LinkedAccount.objects.filter(user=user, provider=provider).values_list("login", flat=True).first()
    return found or ""


def github_account_of(person: int) -> LinkedAccount | None:
    return LinkedAccount.objects.filter(user=person, provider=LinkedAccount.Provider.GITHUB).first()


def github_person(account_id: str) -> User | None:
    """The person GitHub proved the account numbered ``account_id`` is; None for nobody's, or no number."""

    held = LinkedAccount.objects.filter(provider=LinkedAccount.Provider.GITHUB, account_id=account_id)
    linked = held.exclude(account_id="").select_related("user").first()
    return linked.user if linked is not None else None


def decided_by(acting: Principal) -> User | None:
    """The person whose own decision ``acting`` runs by (``consenter``); None for an agent's or HQ's own."""

    decided = consenter(acting)
    # An agent has a person too (``person_of``), whose decision its own is not.
    return person_of(decided) if is_interactive(decided) else None


def author(acting: Principal) -> GitHubAuthor | None:
    """Whom a change to git that ``acting`` asks for is merged on GitHub as: the
    one rule. The person whose own decision it runs by (``decided_by``), with
    the grant they gave HQ or why it may not be used, as where they operate HQ
    no longer; None for an agent's or HQ's own, which is the App's."""

    if (person := decided_by(acting)) is None:
        return None
    linked = github_account_of(person.pk)
    withheld: GitHubAsApp | None = None
    if not holds_now(person, Capability.MANAGE_INFRASTRUCTURE):
        withheld = "no_role"
    elif linked is None:
        withheld = "not_connected"
    elif not linked.grant:
        withheld = "ended"
    return GitHubAuthor(
        person=person.pk,
        login=linked.login if linked else "",
        grant=linked.grant if linked and withheld is None else None,
        withheld=withheld,
    )


def would_be(acting: Principal) -> GitHubMadeAs:
    """Whom a change ``acting`` decides now would be merged as, until the controller finds otherwise."""

    found = author(acting)
    if found is None:
        return GitHubMadeAs(login="", because=None)
    return GitHubMadeAs(login=found["login"] if found["grant"] else "", because=found["withheld"])


_BECAUSE: Final[Mapping[str, str]] = {
    "no_role": "Not an operator in HQ now",
    "not_connected": "No GitHub account connected",
    "ended": "Access ended on GitHub",
    "no_access": "Can't write to the repository",
    "no_secret": "HQ's GitHub App has no working client secret",
}


def merger(made_as: GitHubMadeAs | None, *, label: str = "Merged by") -> Fact:
    """Who merges a change on GitHub, as each page says it: the person by their
    login, else HQ's App by its own name there and why; nothing for none."""

    said: Said = None
    if made_as is not None and made_as["login"]:
        said = Quoted(f"@{made_as['login']}")
    elif made_as is not None:
        app = next((record.app for _read, record in last_held(InstallationRecord) if record.app), "")
        said = dotted(
            say(t"{Quoted(app)} app") if app else "HQ's GitHub App",
            _BECAUSE.get(made_as["because"] or ""),
        )
    return Fact(label, said)


def handed(resource: ManagedResource) -> AccountInput:
    """What the controller connects or ends ``resource``'s person's account from."""

    linked = github_account_of(resource.spec["person"]) if resource.spec["wants"] == "disconnect" else None
    return {"code": sealed_slots(resource.key).get(CODE_SLOT), "grant": (linked.grant if linked else "") or None}


def _is_for(operation: OperationRequest, kept: GitHubGrantKept) -> bool:
    """Whether ``operation`` is work a grant of ``kept``'s person is handed to:
    their own connect or disconnect, or a change merged as them. A new account
    comes of a connect alone."""

    resource = operation.resource
    if resource is not None and resource.kind == ACCOUNT_KIND:
        connects = resource.spec["wants"] == "connect"
        return kept["person"] == resource.spec["person"] and (connects or kept["account"] is None)
    whose = author(acting_for(operation))
    return whose is not None and kept["person"] == whose["person"] and kept["account"] is None


@transaction.atomic
def keep_grant(operation: OperationRequest, kept: GitHubGrantKept) -> str:
    """Keep a grant the controller made in ``operation`` in place of the one it was made from,
    or that GitHub ended that one; why not, in a sentence, where HQ does not."""

    if not _is_for(operation, kept):
        return "HQ kept nothing: this work is not for that person's GitHub account."
    person, grant, account = kept["person"], kept["now"] or "", kept["account"]
    held = LinkedAccount.objects.select_for_update().filter(user=person, provider=LinkedAccount.Provider.GITHUB)
    linked = held.first()
    if linked is not None and grant and linked.grant == grant:
        # Handed over again, the answer to the first lost.
        return ""
    if (linked.grant if linked else "") != (kept["was"] or ""):
        return "Your GitHub account changed in HQ while this ran. Try again."
    if account is None:
        if linked is None:
            return "The person's GitHub account is not connected."
        if grant:
            # One in place of another is upkeep, which no audit row says.
            held.update(grant=grant)
            return ""
        _end_grant(linked)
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


def _end_grant(linked: LinkedAccount) -> None:
    linked.grant = ""
    say_on_save(linked, f"HQ's access to {linked.named} ended on GitHub")
    linked.save()


@transaction.atomic
def access_revoked(account_id: str, at: datetime) -> None:
    """End the grant of the GitHub account numbered ``account_id``, whose
    person revoked it there ``at``, but for one connected again since."""

    held = LinkedAccount.objects.select_for_update().filter(
        provider=LinkedAccount.Provider.GITHUB, account_id=account_id, updated_at__lt=at
    )
    if (linked := held.exclude(grant="").first()) is not None:
        _end_grant(linked)


def account_ended(operation: OperationRequest) -> None:
    """Forget a person's account as the controller's work to disconnect it
    ends, whatever GitHub answered: HQ holds nothing of it from here."""

    resource = operation.resource
    if resource is None or resource.kind != ACCOUNT_KIND or resource.spec["wants"] != "disconnect":
        return
    if (linked := github_account_of(resource.spec["person"])) is not None:
        forget(linked)


def forget(linked: LinkedAccount) -> None:
    say_on_delete(linked, f"Disconnected {linked.named}")
    linked.delete()


def forgotten_since(person: int, at: datetime) -> bool:
    """Whether ``person`` had HQ forget their GitHub account themselves after ``at``, as its audit event says."""

    gone = AuditLog.objects.filter(object_type=audited_labels()[LinkedAccount], action=AuditLog.Action.DELETED)
    named = str(LinkedAccount(user_id=person, provider=LinkedAccount.Provider.GITHUB))
    return gone.filter(user=person, object_repr=named, created_at__gt=at).exists()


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


def sign_ins() -> dict[str, User]:
    """Each person who may sign in and holds a role, with it, by their sign-in key."""

    links = LinkedAccount.objects.filter(
        provider=LinkedAccount.Provider.SIGN_IN, user__is_active=True, user__person_role__isnull=False
    )
    return {link.login: link.user for link in links.select_related("user__person_role")}


def bind_sign_in(user, key: str) -> None:
    """Hold ``user`` to the subject that signed in as them, from now on."""

    if user.pk is not None and key:
        _record(user, LinkedAccount.Provider.SIGN_IN, key)
