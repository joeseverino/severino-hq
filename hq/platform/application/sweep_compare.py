"""What the stored rows would have a pass read, beside what the sweep's rules do.

The rules (``sweep_verdict``) decide what a pass reads. The rows
(``reading_due``) are moved by the same events, and each time the rules are
asked, the journal says where the two answers part: one line with the counts,
then one for each kind or subject only one of them would read, with why the
rules hold as they do and the row's moments. Nothing is read from a provider
for it, and nothing it finds, a failure included, changes what a pass reads.
"""

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, cast

from django.db import transaction
from django.utils import timezone

from hq.domains.control_plane.models import ProviderConnection
from hq.domains.control_plane.observations import read_together
lazy from hq.domains.calendars import feeds
lazy from hq.domains.control_plane.connection_kinds import LOGS_IN
lazy from hq.domains.control_plane.observations.calendar import FEED_KIND
lazy from hq.domains.control_plane.observations.github import (
    DEPENDENCY_RUN_KIND,
    PROFILE_KIND,
    REPOSITORY_KIND,
    RepositoryRecord,
)

from . import reading_due, sweep_verdict
from .projection import iso, projection_scope
from .reading_due import LEASE, Reach, Row
lazy from . import cadence, dependency_updates, github_profile, github_repositories
lazy from .facts import kinds_tried, last_held, stored_snapshots
lazy from .inbound_events import covers
lazy from .read_requests import forced_reads, read_request_lifetime
lazy from .sweep_verdict import SweepStep, owed_by_release

logger = logging.getLogger("severino.sweep")

type Key = tuple[str, str]


class Why(StrEnum):
    """Why the two may differ. Every member but the last is by design."""

    # The rules leave what the allowance stopped to the next whole read, and the rows to the next pass.
    LEFT_OVER = "left_over"
    # A read that failed is tried again within the hour, whoever is watching, or when its provider said to.
    FAILED = "failed_retry"
    # An ask stands until it is answered, and the rules forget it.
    LATE_ASK = "late_ask"
    # The interval of what keeps a clock of its own runs from its own last read.
    OWN_CLOCK = "own_clock"
    # A pass took it moments ago and has not reported, or died.
    UNDER_WAY = "under_way"
    # A release makes it due with nobody asking, which no row holds.
    RELEASE = "release"
    UNEXPLAINED = "unexplained"


@dataclass(frozen=True, slots=True)
class _Rules:
    """What the rules have a pass read, and by which rule."""

    reads: Mapping[Key, str]
    # What a pass-due answer cannot say: it is asked for no one controller.
    unsaid: frozenset[str]
    reason: str


def compared(asked: str, verdict: Mapping[str, Any], controller_id: str = "", **_sent: object) -> None:
    """Write where the rows and ``verdict`` part, as the pass that asked for it begins or is considered."""

    with transaction.atomic(), projection_scope():
        _compared(asked, verdict, controller_id)


def _compared(asked: str, verdict: Mapping[str, Any], controller_id: str) -> None:
    now, reach = timezone.now(), sweep_verdict.reach()
    rows = {(row.kind, row.subject): row for row in reading_due.standing(reach, now)}
    rules = _rules(verdict, controller_id)
    due = _due(rows.values(), rules)
    parted = sorted(due ^ rules.reads.keys())
    said = [_difference(key, rows, rules, now, reach) for key in parted]
    _write(
        asked,
        {
            "used": cadence.recently_used(),
            "rules": len(rules.reads),
            "rows": len(due),
            "both": len(due & rules.reads.keys()),
            "differ": len(said),
            "unexplained": sum(each["why"] == Why.UNEXPLAINED for each in said),
            "next": iso(reach.next()),
        },
    )
    for each in said:
        _write("difference", each)


def _write(event: str, fields: dict[str, Any]) -> None:
    logger.info("sweep.%s", event, extra={"event": f"sweep.{event}", "sweep": fields})


def _due(rows: Iterable[Row], rules: _Rules) -> set[Key]:
    """What a pass by the rows reads: each kind one of whose rows is due, with
    the kinds read beside it, and each subject that is read apart."""

    due = [row for row in rows if row.due and not (row.subject and row.kind in rules.unsaid)]
    kinds = read_together(row.kind for row in due)
    apart = {REPOSITORY_KIND, SweepStep.CONNECTIONS}
    return {(kind, "") for kind in kinds} | {
        (row.kind, row.subject) for row in due if row.subject and row.kind in apart
    }


def _rules(verdict: Mapping[str, Any], controller_id: str) -> _Rules:
    unsaid = frozenset() if controller_id else frozenset({str(SweepStep.CONNECTIONS)})
    if not verdict["due"]:
        return _Rules({}, unsaid, str(verdict["reason"]))
    read = cast(dict[str, Any], verdict["read"])
    subjects: dict[str, list[str]] = read["subjects"]
    pending = forced_reads()
    asked = {kind for each in pending for kind in each.kinds or ()}
    # A pass deals with a kind asked for by name whatever its plan says.
    named = {each.kind for each in pending}
    released = {kind for each in owed_by_release() for kind in each.kinds or ()} - asked
    # Whether each kind whose plan says so is read when a pass asks.
    plans = {
        FEED_KIND: feeds.plan,
        PROFILE_KIND: github_profile.plan,
        DEPENDENCY_RUN_KIND: dependency_updates.plan,
    }
    found: dict[Key, str] = {}
    probed = read_together((REPOSITORY_KIND,))
    for kind in sweep_verdict.clocks() if read["every_kind"] else read["kinds"]:
        if kind in SweepStep or (kind in plans and kind not in named and not plans[kind]()["due"]):
            continue
        if subjects.get(kind) == [] and kind not in probed:
            # Kept current by events, and asked for nothing.
            continue
        found[kind, ""] = "asked" if kind in asked else "release" if kind in released else "sweep"
    if (REPOSITORY_KIND, "") in found:
        told = subjects.get(REPOSITORY_KIND)
        found |= {(REPOSITORY_KIND, name): "asked" for name in told or () if _held(name)}
        if told is None:
            now = timezone.now()
            found |= {
                (REPOSITORY_KIND, record.repository): "its hour's mark passed"
                for _snapshot, record in last_held(RepositoryRecord)
                if github_repositories.due(record.repository, record.read_at, now)
            }
    found |= {(str(step), ""): "sweep" for step in verdict["steps"]}
    if controller_id and SweepStep.CONNECTIONS in verdict["steps"]:
        logs_in = ProviderConnection.objects.filter(
            controller_id=controller_id, provider__in=LOGS_IN, probed=True, unreported_at=None
        ).values_list("connection_ref", flat=True)
        found |= {(str(SweepStep.CONNECTIONS), ref): "not carried" for ref in logs_in if ref not in verdict["carry"]}
    return _Rules(found, unsaid, str(verdict["reason"]))


def _held(name: str) -> bool:
    return any(record.repository == name for _snapshot, record in last_held(RepositoryRecord))


def _difference(key: Key, rows: Mapping[Key, Row], rules: _Rules, now: datetime, reach: Reach) -> dict[str, Any]:
    kind, subject = key
    row = rows.get(key)
    rule = rules.reads.get(key)
    return {
        "kind": kind,
        "subject": subject,
        "only": "rules" if rule else "rows",
        "why": _why(key, rows, rule, now, reach),
        "rule": rule or rules.reason,
        **(
            {}
            if row is None
            else {f"{at}_at": iso(getattr(row, f"{at}_at")) for at in ("due", "soon", "tried", "asked")}
        ),
    }


def _why(key: Key, rows: Mapping[Key, Row], rule: str | None, now: datetime, reach: Reach) -> Why:
    kind, subject = key
    # A kind is due by any row of it, so its own row may not be the one.
    group = read_together((kind,))
    mine = [row for row in rows.values() if row.kind in group and (not subject or (row.kind, row.subject) == key)]
    refused = any(not row.reachable for each in group for row in stored_snapshots().get(each, ()))
    if rule:
        if rule == "release":
            return Why.RELEASE
        if any(row.tried_at and row.tried_at + LEASE > now and row.due_at == row.tried_at + LEASE for row in mine):
            return Why.UNDER_WAY
        if refused and any(row.soon_at and row.soon_at > now for row in mine):
            return Why.FAILED
        return Why.OWN_CLOCK if mine and not any(_owed(row, now, reach) for row in mine) else Why.UNEXPLAINED
    due = [row for row in mine if row.due]
    if any(row.asked_at and row.asked_at + read_request_lifetime() <= now for row in due):
        return Why.LATE_ASK
    if any(row.tried_at and row.due_at and row.due_at <= row.tried_at + LEASE for row in due if not row.subject):
        return Why.LEFT_OVER if REPOSITORY_KIND in group else Why.UNDER_WAY
    if any(row.tried_at and row.due_at and _brought_forward(row) for row in due if row.subject):
        return Why.LEFT_OVER
    if refused:
        return Why.FAILED
    return Why.OWN_CLOCK if any(_owed(row, now, reach, LEASE) for row in due) else Why.UNEXPLAINED


def _owed(row: Row, now: datetime, reach: Reach, late: timedelta = timedelta(0)) -> bool:
    """Whether what ``row`` stands for has an interval of its own, and its last
    stored read, never the row, says that has passed. A read is stored up to
    ``late`` after its pass began, which its row counts from."""

    apart = sweep_verdict.subject_clocks()
    clock = apart.get(row.kind) if row.subject else sweep_verdict.clocks().get(row.kind)
    if clock is None or clock.soon is None or not (row.subject or covers(row.kind) or _slow(clock)):
        return False
    read = _read_at(row)
    counted = row.kind in (reach.soon_subjects if row.subject else reach.soon)
    return read is None or read + (clock.soon if counted else clock.every) <= now + late


def _brought_forward(row: Row) -> bool:
    """Whether a subject is due before its interval ran out: a pass left it unread, or took it and has not said."""

    clock = sweep_verdict.subject_clocks().get(row.kind)
    return bool(clock and row.tried_at and row.due_at and row.due_at < row.tried_at + clock.every)


def _slow(clock: reading_due.Clock) -> bool:
    return clock.soon != cadence.quickest_sweep_interval()


def _read_at(row: Row) -> datetime | None:
    """When what ``row`` stands for was last read, by what is stored of it."""

    if not row.subject:
        read = kinds_tried().get(row.kind)
        return read and sweep_verdict.counted_from(row.kind, read)
    if row.kind != REPOSITORY_KIND:
        return None
    return next(
        (record.read_at for _snapshot, record in last_held(RepositoryRecord) if record.repository == row.subject), None
    )
