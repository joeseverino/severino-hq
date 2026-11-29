"""Which GitHub repositories the controller may carry, and which are due a full read.

The controller asks GitHub once a sweep whether each covered repository
changed (``controller/providers/github_probe.go``), and reads in full only one
whose answer moved from the fingerprint HQ holds, or whose full read HQ's clock
or an alert's event makes due. HQ owns that state: the fingerprint rides in each record, and the
clock is ``observations.github.FULL_READ_EVERY``. A repository read in full
spends only on what moved since: the plan sends each failure HQ holds by its
job's id, and each open pull request's head, checks and code scanning counts,
but for one a code scanning alert's event told of since, which a read takes
afresh.
"""

import hashlib
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from django.utils import timezone

from hq.domains.control_plane.models import ProviderInventory
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.observations.github import (
    CODE_SCANNING_ALERT_EVENT,
    FULL_READ_EVERY,
    PROVIDER,
    PULL_REQUEST_KIND,
    REPOSITORY_KIND,
    WORKFLOW_RUN_KIND,
)

lazy from .inbound_events import told_of
lazy from .moments import moment

# The refs GitHub analyzes a pull request on.
_PULL_REF = re.compile(r"refs/pull/(\d+)/(?:merge|head)")


def _phase(repository: str, period: int) -> int:
    """Where in each clock period, in seconds, a repository falls due: the
    same every sweep, so the covered repositories come due across different
    sweeps rather than all in one."""

    return int.from_bytes(hashlib.sha256(repository.encode()).digest()[:8]) % period


def due(repository: str, read_at: datetime | None, now: datetime, every: timedelta = FULL_READ_EVERY) -> bool:
    """Whether a repository read in full at ``read_at`` is due again: once its
    own point in the clock period has passed since then, or never read."""

    if read_at is None:
        return True
    period = int(every.total_seconds())
    phase = _phase(repository, period)
    return (int(now.timestamp()) - phase) // period != (int(read_at.timestamp()) - phase) // period


def _records(kind: str) -> dict[str, list[dict[str, Any]]]:
    """The records HQ holds of one kind, by repository."""

    snapshot = ProviderInventory.objects.filter(kind=kind).values_list("records", flat=True).first()
    found: dict[str, list[dict[str, Any]]] = {}
    for record in snapshot or ():
        found.setdefault(str(record.get("repository", "") or ""), []).append(record)
    return found


def _failures(*holders: Any) -> list[dict[str, Any]]:
    """Each failure a job's id names in these failures maps, once."""

    found: dict[int, dict[str, Any]] = {}
    for failures in holders:
        for failure in (failures or {}).values():
            if job := int(failure.get("job", 0) or 0):
                found[job] = failure
    return list(found.values())


def _rescanned(read_at: Mapping[str, datetime | None]) -> dict[str, set[int] | None]:
    """Each repository's pull requests a code scanning alert's event told of
    since its read, by number; None where one named no pull request's ref,
    which leaves none of its held alerts standing."""

    found: dict[str, set[int] | None] = {}
    for subject, refs in told_of(PROVIDER, CODE_SCANNING_ALERT_EVENT, read_at).items():
        pulls = [_PULL_REF.fullmatch(ref) for ref in refs]
        found[subject] = None if None in pulls else {int(pull[1]) for pull in pulls if pull}
    return found


def plan(now: datetime | None = None) -> dict[str, Any]:
    """Each repository HQ holds a record of, with its fingerprint, whether
    its full read is due, each failure it holds by its job's id, and each open
    pull request whose code scanning was read, with the head and checks that
    read saw, read longest ago first, the order the controller reads due ones
    in.

    A held record the reading's schema refuses was stored under an older
    contract, so it is due at once: carried, it would stand as current.
    """

    now = now or timezone.now()
    reading = OBSERVATIONS[REPOSITORY_KIND]
    runs, pulls = _records(WORKFLOW_RUN_KIND), _records(PULL_REQUEST_KIND)
    # One App connection reads each repository, so one record holds it.
    repositories = {name: records[0] for name, records in _records(REPOSITORY_KIND).items() if name}
    rescanned = _rescanned({name: moment(record.get("read_at")) for name, record in repositories.items()})
    held = []
    for name, record in repositories.items():
        read_at = moment(record.get("read_at"))
        open_pulls = pulls.get(name, [])
        told = rescanned.get(name, set())
        held.append(
            {
                "repository": name,
                "fingerprint": str(record.get("fingerprint", "") or ""),
                "due": due(name, read_at, now) or bool(reading.clean([record])[1]),
                "failures": _failures(
                    (record.get("checks") or {}).get("failures"),
                    *(run.get("failures") for run in runs.get(name, [])),
                    *((pull.get("checks") or {}).get("failures") for pull in open_pulls),
                ),
                "pulls": [
                    {
                        "number": pull["number"],
                        "head": pull.get("head", ""),
                        "check_runs": pull.get("check_runs", []),
                        "code_scanning": pull["alerts"]["code_scanning"],
                    }
                    for pull in open_pulls
                    if "code_scanning" in (pull.get("alerts") or {}) and told is not None and pull["number"] not in told
                ],
                "read_at": read_at or datetime.min.replace(tzinfo=now.tzinfo),
            }
        )
    held.sort(key=lambda entry: entry.pop("read_at"))
    return {"held": held}
