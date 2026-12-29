"""The roles a person holds in HQ, each a name and the capabilities it grants.

Declared once, for people and the agents acting for them: a person's browser
holds their role's capabilities, and a token a person signed in is bounded by
them (docs/Security.md#roles). The names are the ones the identity provider's
groups are mapped to (``SEVERINO_OIDC_ROLE_GROUPS``).
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.utils import timezone
lazy from django.conf import settings

lazy from hq.platform.core.audit import say_on_save
lazy from hq.platform.core.models import PersonRole

from .role_choices import Role
lazy from . import agent_registry
lazy from .linked_accounts import signed_in_as
lazy from .plugins import plugin_capabilities
lazy from .security import Capability, operator_capabilities


def grants(role: str) -> frozenset[Capability | str]:
    """Everything ``role`` holds; an unknown one holds nothing."""

    if role == Role.OPERATOR:
        return operator_capabilities()
    if role == Role.VIEWER:
        return viewer_capabilities()
    return frozenset()


def viewer_capabilities() -> frozenset[Capability | str]:
    """The read base: HQ's own reads and every extension's, sensitive docs among
    them, and what changes only the viewer's own view: showing stand-ins for
    what they read, their preferences (``SET_PREFERENCES``) and the account
    elsewhere they connect as their own (``CONNECT_ACCOUNT``)."""

    return frozenset(
        {
            Capability.READ,
            Capability.READ_SENSITIVE_DOCUMENTATION,
            Capability.CONNECT_ACCOUNT,
            Capability.SHOW_DEMO,
            Capability.SET_PREFERENCES,
            *plugin_capabilities("mcp_read"),
        }
    )


def highest(roles: Iterable[str]) -> str:
    """The highest of ``roles``, or "" for none."""

    ranked = list(Role.values)
    held = [ranked.index(role) for role in roles if role in ranked]
    return ranked[max(held)] if held else ""


def parse(entries: Iterable[str], *, setting: str) -> dict[str, str]:
    """``name=role`` entries as a map, refusing a role HQ does not have.

    Read at start, so a misspelled role stops HQ rather than refusing whoever
    it names at their sign-in.
    """

    mapped: dict[str, str] = {}
    for entry in entries:
        name, _, role = (part.strip() for part in entry.partition("="))
        if not name or role not in Role.values:
            raise RuntimeError(
                f"{setting} entries are name=role, each role one of {', '.join(Role.values)}: {entry!r}."
            )
        if name in mapped:
            raise RuntimeError(f"{setting} names {name!r} twice.")
        mapped[name] = role
    return mapped


def role_of(user) -> str:
    """The role ``user`` holds, or "" for none: no query when the request's user was loaded with it."""

    try:
        return user.person_role.role
    except ObjectDoesNotExist:
        return ""


def holds_now(user, authority: Capability | str) -> bool:
    """Whether ``user`` may still sign in and holds ``authority`` by the role they have now."""

    return user.is_active and authority in grants(role_of(user))


def resolved(claims: Mapping[str, Any]) -> str | None:
    """The highest role the person's groups are given, "" for none, or None
    where a `groups` claim that is missing or not a list leaves it untold.

    The one resolution, for a browser's sign-in and a token alike. A group
    HQ's settings do not name gives nothing. What is untold is refused and
    ends no role the person holds.
    """

    groups = claims.get("groups")
    named = settings.SEVERINO_OIDC_ROLE_GROUPS
    if not isinstance(groups, list):
        return None
    return highest(named[group] for group in groups if isinstance(group, str) and group in named)


@dataclass(frozen=True, slots=True)
class Resolution:
    """A person's role as a token's claims resolved it (``resolved``), and when the provider read them."""

    role: str
    at: datetime


def held_by(person_key: str, resolution: Resolution | None = None) -> str:
    """The role of the person whose sign-in key is ``person_key``, or "" for none or nobody HQ knows.

    Whichever is newer of ``resolution`` and the one HQ keeps, so a token
    the provider minted after a demotion holds the demotion, and one older
    than a later sign-in holds what that sign-in resolved.
    """

    person = signed_in_as(person_key)
    if person is None:
        return ""
    kept = getattr(person, "person_role", None)
    if resolution is not None and _newer(resolution.at, kept):
        return resolution.role
    return "" if kept is None else kept.role


def keep(user, resolution: Resolution) -> None:
    """Hold ``user`` to the role ``resolution`` gives when it is newer than the one HQ keeps, as a sign-in's is."""

    if _newer(resolution.at, getattr(user, "person_role", None)):
        assign(user, resolution.role, resolution.at)


def _newer(at: datetime, kept: PersonRole | None) -> bool:
    """Whether a role resolved ``at`` is newer than ``kept``, the one HQ keeps."""

    return kept is None or at > kept.resolved_at


def assign(user, role: str, at: datetime | None = None) -> None:
    """Hold ``user`` to ``role``, "" for none, as resolved ``at`` (now by default), unless HQ resolved theirs since.

    The one place a role is written, and its change audited. Everything held
    through a role is worked out from it at each call, so what a person's
    sessions, devices and agents hold ends with it.
    """

    if user.pk is None:
        return
    now = at or timezone.now()
    with transaction.atomic():
        held = PersonRole.objects.select_for_update().filter(user=user).first()
        if not _newer(now, held):
            return
        if held is not None and held.role == role:
            held.resolved_at = now
            held.save(update_fields=["resolved_at"])
            user.person_role = held
            return
        row = held or PersonRole(user=user)
        before = row.role
        row.role = role
        row.resolved_at = now
        now_is = f"is now {Role(role).label.lower()}" if role else "has no role in HQ now"
        say_on_save(row, f"{user} {now_is}" + (f", was {before}" if before else ""))
        row.save()
        # A token this person signed in holds what their role holds, so each
        # stream an agent of theirs holds open is told to list its tools again.
        agent_registry.persons_tools_changed(user)
    user.person_role = row


def has_operator() -> bool:
    """Whether anyone who may sign in holds HQ's operator role."""

    return PersonRole.objects.filter(role=Role.OPERATOR, user__is_active=True).exists()


def give_operator(user) -> None:
    """An operator row for an account the host's own shell made, without an audit row of its own.

    Creating a superuser is not audited either; its next sign-in resolves its role afresh.
    """

    row = PersonRole.objects.filter(user=user).first()
    if row is None:
        # Past the model's audit signal, which bulk_create does not send.
        (row,) = PersonRole.objects.bulk_create([PersonRole(user=user, role=Role.OPERATOR)])
    user.person_role = row
