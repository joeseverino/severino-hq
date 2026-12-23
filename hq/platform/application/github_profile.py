"""Your GitHub profile, and what you watch there, as the controller last read it.

Whose profile is the login the signed-in person's sign-in claims, never one
typed into HQ. HQ reads nothing here: the controller reads GitHub's public API
(``controller/providers/github_profile.go``), under the GitHub App's allowance
where there is one and anonymously where not, on a clock of its own since
GitHub rations calls by the hour (its ``every``, ``observations.github``).
"""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, TypedDict

from pydantic import Field

from hq.domains.control_plane.observations.github import PROFILE_KIND as KIND, ProfileRecord
from hq.platform.application.json_schemas import MESSAGE
from hq.platform.core.models import LinkedAccount

from .answer_clock import reached
from .freshness import RETRY_AFTER, freshness
from .quoted import Quoted
lazy from .facts import loaded, stored_snapshot
lazy from .moments import moment
lazy from .read_requests import asked_at

if TYPE_CHECKING:
    from hq.domains.control_plane.provider_inventory import ProviderInventory


def _snapshot() -> ProviderInventory | None:
    return stored_snapshot(KIND)


def _record(snapshot: ProviderInventory | None, login: str) -> ProfileRecord | None:
    wanted = login.lower()
    return next((record for record in loaded(snapshot, ProfileRecord) if record.login.lower() == wanted), None)


def profile(login: str) -> dict[str, Any] | None:
    """The last profile read for ``login``, with when; None before the first."""

    if not login:
        return None
    snapshot = _snapshot()
    value = _record(snapshot, login)
    if snapshot is None or value is None:
        return None

    watched: list[dict[str, Any]] = [
        {
            **repo,
            # GitHub's words for it, as its owner wrote them.
            "description": Quoted(repo.get("description") or ""),
            "starred": moment(repo["starred_at"]) if repo.get("starred_at") else None,
            "release": (
                {**release, "published": moment(release.get("published_at", ""))}
                if (release := repo.get("release"))
                else None
            ),
            "advisories": [
                {
                    **item,
                    "summary": Quoted(item.get("summary") or ""),
                    "published": moment(item["published_at"]) if item.get("published_at") else None,
                }
                for item in repo.get("advisories") or ()
            ],
        }
        for repo in value.watched
    ]
    # The page lists the newest stars, so the newest leads whatever order a reading held.
    watched.sort(key=lambda repo: repo["starred"] or datetime.min.replace(tzinfo=UTC), reverse=True)
    return {
        **vars(value),
        "watched": watched,
        "since": value.created_at,
        "reading": freshness(KIND, snapshot.observed_at),
    }


def profiles() -> tuple[str, ...]:
    """The logins a profile is held for."""

    return tuple(record.login for record in loaded(_snapshot(), ProfileRecord))


def accounts() -> tuple[str, ...]:
    """Every GitHub account a sign-in names, once each."""

    return tuple(
        sorted(
            set(
                LinkedAccount.objects.filter(provider=LinkedAccount.Provider.GITHUB)
                .exclude(login="")
                .values_list("login", flat=True)
            )
        )
    )


def plan() -> dict[str, Any]:
    """Whose profile the controller reads, and whether to read now.

    Due when somebody asked, or when the reading is older than its clock allows
    or lacks an account and the last attempt is an allowance window old. A read
    that failed or was refused was an attempt, so it is not made again on every
    sweep. Otherwise the controller carries the kind and spends no call.
    """

    wanted = accounts()
    if not wanted:
        return {"accounts": [], "due": False}
    snapshot = _snapshot()
    if snapshot is None or asked_at(KIND) is not None:
        return {"accounts": list(wanted), "due": True}
    held = {login.lower() for login in profiles()}
    behind = freshness(KIND, snapshot.observed_at).due or any(login.lower() not in held for login in wanted)
    return {"accounts": list(wanted), "due": behind and reached(snapshot.read_at + RETRY_AFTER)}


@MESSAGE
class GitHubProfilePlan(TypedDict):
    """Whose public GitHub profile the controller reads, and whether to read now. The accounts are the ones an operator's
    sign-in names. The profile keeps a slower clock than the sweep, which HQ holds: due says the reading is old
    enough or an operator asked.
    """

    accounts: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,39}$")]]
    """GitHub logins."""
    due: bool
