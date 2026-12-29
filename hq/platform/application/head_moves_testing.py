"""Who moved the playbooks' branch, as GitHub's activity list says it, for a test."""

from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.platform.core.models import LinkedAccount

from .automation_runs import resource_key
from .inventory_testing import store
from .resource_operations import enqueue
from .run_evidence import CHECK

# The GitHub account a test's person connected, by the number GitHub gives it.
ACCOUNT = "583231"


def github_account_of(person: Any) -> LinkedAccount:
    """``person``'s own GitHub account, as they connected it."""

    provider = LinkedAccount.Provider.GITHUB
    return LinkedAccount.objects.create(user=person, provider=provider, login="example-person", account_id=ACCOUNT)


def move(before: str, after: str, *, how: str = "pr_merge", account: str = ACCOUNT) -> dict[str, str]:
    """One move of the branch, a merge by the person's own account unless it says otherwise."""

    login = {ACCOUNT: "example-person", "": ""}.get(account, "example-app[bot]")
    return {"before": before, "after": after, "how": how, "account": account, "login": login}


def branch_read(
    repository: str, head: str, moves: list[dict[str, str]] | None, *, url: str = "", **stored: Any
) -> None:
    """``repository`` read with its default branch at ``head`` and each of ``moves`` there, newest first."""

    record = {
        "repository": repository,
        "connection_ref": "github",
        "default_branch": "main",
        "moves": moves,
        "url": url,
    }
    store(REPOSITORY_KIND, {**record, "head": {"sha": head}, "read_at": timezone.now().isoformat()}, **stored)


def ran_at(
    operation: str, commit: str, *, hosts: Iterable[str] = (), check: bool = False, **said: Any
) -> OperationRequest:
    """A run of the playbook ``operation`` that a worker began at ``commit`` an hour ago, and that passed unless ``said``."""

    at = timezone.now() - timedelta(hours=1)
    record = ManagedResource.objects.get(key=resource_key(operation))
    asked = {
        "generation": record.generation,
        "operation": operation,
        "revision": commit,
        "parameters": {"revision": commit},
        "hosts": list(hosts),
        **({CHECK: True} if check else {}),
    }
    ran = {"state": OperationRequest.State.SUCCEEDED, "claimed_at": at, "completed_at": at, **said}
    asker = {"requested_actor": "example", "requested_interface": "web"}
    run, _ = enqueue(
        OperationRequest.Action.RUN,
        lambda: (record, {"input": asked, **asker, **ran}),
        once=f"example-ran-{commit}-{' '.join(hosts)}",
        filed=False,
    )
    return run
