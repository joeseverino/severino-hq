"""What a controller's pass reads, and when each part of it is next read.

Each thing a pass reads has a row that says when, which ``reading_due`` holds
and moves. This says which rows there are, how often each is read, and what
each event of a pass does to them: it begins and takes what is due
(``begin``), its report is stored (``rows_reported``, ``probed``), or a read is
asked for (``asked``), which is also what an outside service's event does. A
kind has a row for itself. Only what is read apart from the rest of its kind
has one of its own: each repository, each connection that logs in to a
machine, and each repository or branch a dependency run was asked for. Each
step of a pass that is not a kind (``SweepStep``) is a row by its name. An ask
of a whole connection, or of every one, is a row too, which no pass takes: it
stands until each reading it asked for is in.
"""

from collections.abc import Collection, Iterable, Mapping
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, NotRequired, TypedDict, cast

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from pydantic import Field

from hq.domains.control_plane.bridge_names import ResourceKind
from hq.domains.control_plane.models import ProviderConnection
from hq.domains.control_plane.observations import read_together
from hq.platform.application.json_schemas import MESSAGE, POINTER
from hq.platform.core.attribution import queued_in
lazy from hq.domains.control_plane.connection_kinds import LOGS_IN, connection_kinds
lazy from hq.domains.control_plane.observations.cloudflare import WORKER_KIND
lazy from hq.domains.control_plane.observations.github import DEPENDENCY_RUN_KIND, FULL_READ_EVERY, REPOSITORY_KIND
lazy from hq.domains.control_plane.observations.glance import GLANCE_EVERY, PANEL_KINDS
lazy from hq.domains.control_plane.provider_adapters.calendar import CalendarFeedsPlan
lazy from hq.domains.control_plane.providers import PROVIDERS, STORED_KINDS
lazy from hq.domains.control_plane.reading_parts import WHOLE

from . import cadence, reading_due
from .answer_clock import reached
from .cadence import own_clock
from .moments import moment
from .read_requests import ASKED_OF, asked_reads, forced_kinds
from .reading_due import Clock, Reach, Row, of, own, taken_by
from .ui import counted, ended
lazy from . import release_snapshots
lazy from .dependency_updates import (
    DependencyUpdatesPlan,
    covered,
    oldest_started,
    plan as dependency_updates,
    waiting as dependency_waits,
)
lazy from .facts import kinds_tried
lazy from .github_profile import GitHubProfilePlan, plan as github_profiles
lazy from .github_repositories import GitHubRepositoriesPlan, plan as github_repositories
lazy from .inbound_events import covers, events_worker
lazy from .inventory import begin_pass
lazy from .plugins import composition
lazy from .section_declarations import load


class SweepStep(StrEnum):
    """What a pass does beside reading kinds: probe the connections, and read
    the analytics their plan asks for."""

    CONNECTIONS = "connections"
    ANALYTICS = "analytics"


def why_due() -> str:
    """Why a pass that begins now has something to read, "" where it has not."""

    return _why(reading_due.due(reach(), timezone.now()))


def _why(rows: Collection[Row]) -> str:
    clocked = sum(row.asked_at is None or not reached(row.asked_at) for row in rows)
    reads = asked_reads() if clocked < len(rows) else ()
    count = clocked if reads else len(rows)
    said = [f"{counted(count, 'read is', 'reads are')} due"] if count else []
    if reads:
        said.append(f"A refresh was asked for {', '.join(read.label for read in reads)}")
    return " ".join(map(ended, said))


def begin(controller_id: str) -> SweepVerdict:
    """A controller's pass begins: it takes what is due, which it reads. Each
    step it runs is over as it begins, so one that fails is tried again with
    the next sweep, never on every pass."""

    with transaction.atomic():
        began, reads = timezone.now(), reach()
        begin_pass(controller_id, began)
        # Before the take, which moves what the plan names as due.
        plan = _plan() if reading_due.due(reads, began) else None
        rows = reading_due.take_pass(reads, began)
        taken = {row.kind for row in rows}
        if DEPENDENCY_RUN_KIND in taken:
            reading_due.give_back(of(DEPENDENCY_RUN_KIND, dependency_waits()), began)
        steps = [step for step in SweepStep if step in taken]
        settle_steps(began, steps)
    asked = [row for row in rows if row.asked_at]
    named = [row.subject for row in asked if row.kind == REPOSITORY_KIND and row.subject]
    verdict: SweepVerdict = {
        "ok": True,
        "due": bool(rows),
        "reason": _why(rows) or NOTHING_DUE,
        "read": {
            "kinds": _kinds(rows),
            "asked": _kinds(asked),
            "subjects": {REPOSITORY_KIND: sorted(named)} if named else {},
        },
        "steps": steps,
        "carry": _carried(controller_id, rows) if SweepStep.CONNECTIONS in taken else [],
    }
    if plan is not None:
        verdict["plan"] = plan
    return verdict


def _plan() -> SweepPlan:
    """What a pass that begins now reads by, each optional section's part under its own key."""

    plan = {
        "opted_in": covered(),
        "github_profiles": github_profiles(),
        "github_repositories": github_repositories(),
        "dependency_updates": dependency_updates(),
        **{key: load(answer)() for descriptor in composition().sections for key, answer in descriptor.planned},
    }
    return cast(SweepPlan, plan)


NOTHING_DUE = "Nothing is due."


def _kinds(rows: Iterable[Row]) -> list[str]:
    """The kinds a pass that took ``rows`` reads for them."""

    return sorted(read_together({row.kind for row in rows} - set(SweepStep)))


def _carried(controller_id: str, taken: Iterable[Row]) -> list[str]:
    """The connections that log in to a machine which a pass that took
    ``taken`` reports as last found: a host counts each login."""

    due = {row.subject for row in taken if row.kind == SweepStep.CONNECTIONS}
    logs_in = ProviderConnection.objects.filter(
        controller_id=controller_id, provider__in=LOGS_IN, probed=True, unreported_at=None
    )
    return sorted(set(logs_in.values_list("connection_ref", flat=True)) - due)


def ask_for_release() -> None:
    """Ask for what a release makes due with nobody asking, from the moment
    it does: what its snapshot is taken from (``release_snapshots.settles_at``),
    and the events Worker its run deployed (``EventsWorker.read_due``)."""

    for at, kinds in (
        (release_snapshots.settles_at(), release_snapshots.READS),
        (events_worker().read_due, (WORKER_KIND,)),
    ):
        if at is not None:
            reading_due.owe(own(kinds), at)


@MESSAGE
class SweepRead(TypedDict):
    """What a pass reads of the kinds."""

    kinds: list[ResourceKind]
    """The kinds the pass reads, and none beside them."""
    asked: list[ResourceKind]
    """Those of ``kinds`` an event or a person asked for, which are read and reported before the rest."""
    subjects: dict[str, list[Annotated[str, Field(max_length=255)]]]
    """What of a kind was asked for by itself, as its provider names it, such as a repository: read whether or not
    it moved.
    """


@MESSAGE
class SweepPlan(TypedDict):
    """What a pass reads by, as HQ held it when the pass began."""

    opted_in: list[str]
    """Each repository a project opts in to dependency updates, as owner/name."""
    github_profiles: GitHubProfilePlan
    github_repositories: GitHubRepositoriesPlan
    dependency_updates: DependencyUpdatesPlan
    calendar_feeds: CalendarFeedsPlan


@MESSAGE
class SweepVerdict(TypedDict):
    ok: bool
    carry: list[str]
    read: SweepRead
    steps: list[SweepStep]
    """What the pass does beside reading kinds."""
    due: bool
    reason: str
    plan: NotRequired[Annotated[SweepPlan, POINTER]]
    """What the pass reads by; absent where nothing is due."""


# ----- The next read of each thing a pass reads, as stored rows -----


def clocks() -> dict[str, Clock]:
    """How often each kind a sweep reads, and each step, is read: on every
    sweep, or on its declaration's clock, which waits for a sweep while nobody
    uses HQ."""

    quick, slow = cadence.quickest_sweep_interval(), cadence.slowest_sweep_interval()
    found = dict.fromkeys(_steps(), Clock(slow, quick)) | {kind: Clock(slow, quick) for kind in _swept()}
    return found | {kind: Clock(max(every, slow), every) for kind in _swept() if (every := own_clock(kind))}


def _steps() -> tuple[SweepStep, ...]:
    """The steps a pass may do: the analytics only while a connection is carried for them."""

    carried = {observer.subject_resource for kind in connection_kinds().values() for observer in kind.observes}
    return tuple(step for step in SweepStep if step != SweepStep.ANALYTICS or step in carried)


def _swept() -> tuple[str, ...]:
    return tuple(kind for kind in STORED_KINDS if cadence.swept(kind))


def subject_clocks() -> dict[str, Clock]:
    """How often what has a row of its own is read, where that is not how
    often its kind is: beside what a sweep reads, what the dashboard's opening
    asks for, by panel, and what its reconcile reads again, by record."""

    slow, login = cadence.slowest_sweep_interval(), cadence.ssh_probe_interval()
    return {
        REPOSITORY_KIND: Clock(slow, FULL_READ_EVERY),
        SweepStep.CONNECTIONS: Clock(max(login, slow), login),
        **dict.fromkeys(PANEL_KINDS, Clock(GLANCE_EVERY)),
        **{kind: Clock(every) for kind, every in rechecked().items()},
    }


def rechecked() -> dict[str, timedelta]:
    """The kinds only a reconcile reads again, and how often it does."""

    return {kind: provider.rechecked_every for kind, provider in PROVIDERS.items() if provider.rechecked_every}


def reach() -> Reach:
    """What a pass that begins now would read. The quicker moments count while
    HQ is used, but for what events keep current: of it only GitHub's
    question of which repositories moved is asked on every sweep."""

    kinds, probed = frozenset(clocks()), read_together((REPOSITORY_KIND,))
    kept = {kind for kind in kinds if covers(kind)}
    swept = kinds - (kept - probed)
    used = cadence.recently_used()
    return Reach(
        kinds,
        soon=swept if used else frozenset(),
        soon_subjects=frozenset({REPOSITORY_KIND, SweepStep.CONNECTIONS} - kept) if used else frozenset(),
        joining=frozenset(kind for kind in swept if not own_clock(kind)),
        slack=cadence.sweep_interval() / 2,
    )


def settle_steps(began: datetime, steps: Iterable[str]) -> None:
    """Each of ``steps`` ran, or was tried, in the pass that ``began`` then."""

    _settle(own(steps), began, clocks()[SweepStep.CONNECTIONS])


def _after(since: datetime, clock: Clock) -> tuple[datetime, datetime]:
    """When a row read at ``since`` is next due, by each of its moments."""

    return since + clock.every, since + (clock.soon or clock.every)


def _settle(rows: Q, began: datetime, clock: Clock) -> None:
    reading_due.settle(rows, began, *_after(began, clock))


def rows_reported(payload: Mapping[str, Mapping[str, Any]], began: datetime) -> None:
    """The report of the pass that ``began`` then is stored: each kind it
    read is due its interval after, and each it could not read is tried again."""

    every = clocks()
    ends: dict[tuple[datetime, datetime | None], list[str]] = {}
    failed: dict[tuple[Clock, datetime | None], list[str]] = {}
    for kind, report in payload.items():
        if kind not in every:
            continue
        if _failed(kind, report):
            failed.setdefault((every[kind], _named(report)), []).append(kind)
        elif not report.get("carried"):
            ends.setdefault(_next(kind, began, began, every[kind]), []).append(kind)
        elif own_clock(kind):
            # Its plan had nothing to read yet: due an interval after its last read.
            after = _next(kind, kinds_tried().get(kind, began), began, every[kind])
            reading_due.settle(own((kind,)) & taken_by(began), began, *after)
    for (due_at, soon_at), kinds in ends.items():
        reading_due.settle(own(kinds), began, due_at, soon_at)
    for (clock, named), kinds in failed.items():
        reading_due.failed(own(kinds), began, clock, named)
    if repositories := payload.get(REPOSITORY_KIND):
        _repositories(repositories, began)
    if (runs := payload.get(DEPENDENCY_RUN_KIND)) and not runs.get("left_unread"):
        reading_due.answered(DEPENDENCY_RUN_KIND, began)
    _answered()


def _answered() -> None:
    """An ask of a connection, or of every one, goes once each read it asked for has ended."""

    rows = reading_due.asked()
    for ask in rows:
        if ask.kind != ASKED_OF or ask.asked_at is None:
            continue
        wanted = {*_asked_of(ask.subject), SweepStep.CONNECTIONS}
        if not any(row.kind in wanted and row.owes(ask.asked_at) for row in rows):
            reading_due.forget(of(ASKED_OF, (ask.subject,)))


def _asked_of(connection: str) -> Collection[str]:
    """The kinds an ask of ``connection``, or, with none, of every one reads."""

    return (forced_kinds(connection, "") or ()) if connection else clocks()


def _whole_refusals(report: Mapping[str, Any]) -> dict[str, datetime | None]:
    """What a report was refused all of, by its scope, each with the moment its provider named."""

    refused = [part for part in report.get("refused_parts", ()) if part["part"] == WHOLE]
    return {part["scope"]: moment(part.get("retry_at")) for part in refused}


def _failed(kind: str, report: Mapping[str, Any]) -> bool:
    """Whether a report says its kind was tried and not read. A kind on its
    own clock keeps it over all it reads, so one part refused whole is tried
    again with the rest."""

    return not report["ok"] or bool(own_clock(kind) and _whole_refusals(report))


def _named(report: Mapping[str, Any]) -> datetime | None:
    """The latest moment a report's provider named for asking again."""

    named = (moment(report.get("retry_at")), *_whole_refusals(report).values())
    return max(filter(None, named), default=None)


def _next(kind: str, read_at: datetime, began: datetime, clock: Clock) -> tuple[datetime, datetime]:
    """When ``kind``, last read at ``read_at``, is next due by each of its
    moments. Neither is one the pass that ``began`` has already answered, so
    what it could not move, such as a run that never started, waits an interval."""

    after = _after(counted_from(kind, read_at), clock)
    return after if min(after) > began else _after(began, clock)


def counted_from(kind: str, read_at: datetime) -> datetime:
    """When the interval of a kind read at ``read_at`` starts: a dependency
    run reads its outcome between runs, so its clock is its oldest run's."""

    return (kind == DEPENDENCY_RUN_KIND and oldest_started()) or read_at


def _repositories(report: Mapping[str, Any], began: datetime) -> None:
    """Each repository the report names has its row: one read is due an
    interval after, one refused is tried again, as each the pass took is where
    the whole report was, and one left unread for the allowance leads the next
    pass."""

    refused, clock = _whole_refusals(report), subject_clocks()[REPOSITORY_KIND]
    if not report["ok"]:
        reading_due.failed(Q(kind=REPOSITORY_KIND) & taken_by(began), began, clock, _named(report))
        return
    refused.pop("", None)
    named = {record["repository"]: not record.get("carried") for record in report["records"]}
    reading_due.sync(REPOSITORY_KIND, named.keys() | refused.keys())
    _settle(of(REPOSITORY_KIND, [name for name, read in named.items() if read]), began, clock)
    unread = {name for name in report.get("left_unread", ()) if not refused.get(name)}
    if unread:
        reading_due.leave(of(REPOSITORY_KIND, unread), began)
    for name in refused.keys() - unread:
        reading_due.failed(of(REPOSITORY_KIND, (name,)), began, clock, refused[name])


def probed(payload: Iterable[Mapping[str, Any]], began: datetime) -> None:
    """The connections the pass that ``began`` then probed are stored. One
    that logs in to a machine and answered is left alone for its
    interval, and any that did not is tried again as any read is."""

    logs_in = ProviderConnection.objects.filter(provider__in=LOGS_IN, probed=True, unreported_at=None)
    refs = set(logs_in.values_list("connection_ref", flat=True))
    answers = {
        each["connection_ref"].strip(): each["ok"] for each in payload if each["probed"] and not each.get("carried")
    }
    down = [ref for ref, ok in answers.items() if not ok]
    reading_due.sync(SweepStep.CONNECTIONS, refs.union(down))
    clock = subject_clocks()[SweepStep.CONNECTIONS]
    if well := [ref for ref, ok in answers.items() if ref in refs and ok]:
        _settle(of(SweepStep.CONNECTIONS, well), began, clock)
    if down:
        reading_due.failed(of(SweepStep.CONNECTIONS, down), began, clock)


def asked(
    kinds: Collection[str],
    at: datetime,
    *,
    connections: Collection[str] = (),
    every: bool = False,
    subject: str = "",
    told: bool = False,
) -> None:
    """Somebody asked at ``at`` for a read of ``kinds``, of what of them is
    named ``subject``, of all each of ``connections`` reads, or of ``every`` kind, or an
    outside service said it changed: a pass that begins from then reads it.
    A kind on its declaration's clock is asked for by its name alone, since
    its read is work of its own, such as a dependency run. What an event
    ``told`` of waits where its reads fail (``reading_due.ask_rows``)."""

    wanted = {each for kind in kinds for each in forced_kinds("", kind) or ()}
    chain = queued_in()
    if whole := connections or (("",) if every and not wanted else ()):
        for each in whole:
            reading_due.ask_once(ASKED_OF, each, at, chain)
        reading_due.ask(SweepStep.CONNECTIONS, ("", *whole), at, chain)
        wanted.update(*map(_asked_of, whole))
    elif subject:
        if DEPENDENCY_RUN_KIND in wanted:
            reading_due.ask_once(DEPENDENCY_RUN_KIND, subject, at, chain)
            wanted.remove(DEPENDENCY_RUN_KIND)
        # One HQ has not read yet is found by the question every sweep asks.
        if REPOSITORY_KIND in wanted and reading_due.ask(REPOSITORY_KIND, (subject,), at, chain, told=told):
            wanted -= read_together((REPOSITORY_KIND,))
    wanted -= {kind for kind in wanted if own_clock(kind)}.difference(kinds)
    if wanted:
        reading_due.ask_rows(own(wanted), at, chain, told=told)
    if records := rechecked().keys() & kinds:
        reading_due.ask_rows(Q(kind__in=records), at, chain, told=told)
