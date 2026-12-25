"""Whether the controller should sweep now, and what the pass does.

The cadence (``cadence``) says how often each kind is read; this is the one
answer the controller asks for before each pass, built from what HQ holds and
the reads somebody asked for (``read_requests``). A step of the pass that is
not a kind (``SweepStep``) is held on the sweep's clock as an every-sweep kind
is, so a pass that reads only some kinds still runs each step that is due, and
no step waits on a pass that reads everything.

What a pass reads also has rows that say when each thing is next read, which
``reading_due`` holds and moves. This says which rows there are, how often each
is read, and what each event of a pass does to them: it begins (``begun``), its
report is stored (``rows_reported``, ``probed``), or a read is asked for
(``asked``), which is also what an outside service's event does. A kind has a
row for itself. Only what is read apart from the rest of its kind has one of
its own: each repository, each connection that logs in to a machine, and each
repository or branch a dependency run was asked for. Each step is a row by its
name. The rows are compared with the verdict and decide nothing yet.
"""

from collections.abc import Collection, Iterable, Mapping
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, NotRequired, TypedDict, cast

from django.db import transaction
from django.utils import timezone
from pydantic import Field

from hq.domains.control_plane.bridge_names import ResourceKind
from hq.domains.control_plane.models import ProviderConnection
from hq.domains.control_plane.observations import OBSERVATIONS, read_together
from hq.platform.application.json_schemas import MESSAGE
lazy from hq.domains.control_plane.connection_kinds import LOGS_IN
lazy from hq.domains.control_plane.observations.cloudflare import WORKER_KIND
lazy from hq.domains.control_plane.observations.github import DEPENDENCY_RUN_KIND, FULL_READ_EVERY, REPOSITORY_KIND
lazy from hq.domains.control_plane.providers import STORED_KINDS
lazy from hq.domains.control_plane.reading_parts import WHOLE

from . import cadence, reading_due, readings
from .answer_clock import reached
from .freshness import RETRY_AFTER
from .moments import Span, moment
from .projection import projected
from .read_requests import ForcedRead, ReadMoments, forced_kinds, forced_reads, unanswered
from .reading_due import Clock, Reach, of, own, taken_by
from .ui import counted, ended
lazy from . import release_snapshots
lazy from .dependency_updates import oldest_started
lazy from .facts import kinds_tried
lazy from .freshness import unswept
lazy from .inbound_events import covers, events_worker
lazy from .inventory import begin_pass, pass_began, read_at

if TYPE_CHECKING:
    from django.db.models import Q


class SweepStep(StrEnum):
    """What a pass does beside reading kinds: probe the connections, and read
    the analytics their plan asks for."""

    CONNECTIONS = "connections"
    ANALYTICS = "analytics"


# Each step's key among HQ's own readings, held when a pass is told to run it.
_TRIED = "sweep-step."
# Each kind on a clock of its own, held when a pass that was told to read it
# in full reports it read: its clock counts from when that pass began, since
# a read only in part leaves the rest as it was, and a read that failed
# read nothing.
_WHOLE = "sweep-whole."
# Each kind a pass had nothing newer of, held as of when that pass began: it
# answers an ask, and moves no reading's own moment.
_UNCHANGED = "sweep-unchanged."


def sweep_due(controller_id: str = "") -> dict[str, object]:
    """Whether the controller should sweep now, and why.

    The oldest sweep decides, unless a pending ``ReadRequest`` makes it due
    whatever the cadence says. The reason rides along because a controller
    that stopped sweeping and one told not to look are the same from outside,
    and only one of them is a fault.
    """

    forced = _forced()
    interval = cadence.sweep_interval()
    held = _held()
    oldest = oldest_sweep(held)
    verdict: dict[str, object] = {
        "ok": True,
        "interval_seconds": int(interval.total_seconds()),
        # Connections the sweep reports as they last were rather than probes.
        "carry": _carry(controller_id, forced),
        "steps": list(SweepStep),
    }
    reads: dict[str, object] = {"every_kind": True, "kinds": [], "subjects": {}}
    if oldest is None:
        return {**verdict, "read": _probing(reads, held, forced), "due": True, "reason": ended(unswept().words)}
    steps = set(SweepStep)
    age = timezone.now() - oldest
    unread = _unread(held)
    due = age >= interval or bool(unread)
    reason = (
        f"The oldest reading is {Span(age)} old and everything is read "
        f"every {Span(interval)}: {'due' if due else 'not due'}."
    )
    if unread:
        reason += f" {counted(len(unread), 'kind has', 'kinds have')} never been read."
    if not due and forced:
        reason += ended(f" A refresh was asked for {', '.join(read.label for read in forced)}")
        # Due only because somebody asked: SSH is left as it was last found,
        # working or not, unless it is what they asked for.
        verdict["carry"] = _carry(controller_id, forced, failing=True)
        if not _asks_everything(forced):
            reads, steps = _some(_asked_kinds(forced), forced, whole=set()), set()
    elif due and (lagging := _lagging(held, forced, interval)) is not None:
        # Only some kinds are due, as one an operation acted on mid-sweep is.
        whole = read_together((lagging - steps) | set(unread))
        reads = _some(whole | _asked_kinds(forced), forced, whole=whole)
        steps &= lagging
    if any(read.connection_ref for read in forced):
        # A connection asked for is probed whatever else the pass does.
        steps.add(SweepStep.CONNECTIONS)
    return {
        **verdict,
        "read": _probing(reads, held, forced),
        "steps": [step for step in SweepStep if step in steps],
        "due": due or bool(forced),
        "reason": reason,
        "age_seconds": int(age.total_seconds()),
    }


def _forced() -> tuple[ForcedRead, ...]:
    """The reads asked for and not yet answered, with what a release's
    snapshot is taken from as though asked for once it settles
    (``release_snapshots.settles_at``), and the events Worker once the
    release's run that deploys it ended (``EventsWorker.read_due``)."""

    return (*forced_reads(), *owed_by_release())


def owed_by_release() -> tuple[ForcedRead, ...]:
    """The reads a release makes due with nobody asking."""

    derived = (
        (release_snapshots.settles_at(), release_snapshots.READS),
        (events_worker().read_due, (WORKER_KIND,)),
    )
    due = [
        ForcedRead("", kind, at, forced_kinds("", kind))
        for at, kinds in derived
        if at and reached(at)
        for kind in kinds
    ]
    return unanswered(due)


def begin(controller_id: str) -> dict[str, object]:
    """A controller's pass begins: the verdict it follows, each step it is
    told to run held as tried now, as a kind's read is, so a step that fails
    is tried again at the next interval rather than on every pass."""

    verdict = sweep_due(controller_id)
    began = timezone.now()
    steps = cast(list[SweepStep], verdict["steps"]) if verdict["due"] else []
    with transaction.atomic():
        begin_pass(controller_id, began, whole=_read_whole(cast(SweepRead, verdict["read"])) if verdict["due"] else [])
        for step in steps:
            readings.record(_TRIED + step, {}, observed_at=began)
        reading_due.TOLD.send_robust(None, asked="sweep-due", verdict=verdict, controller_id=controller_id)
        if verdict["due"]:
            begun(began, steps)
    return verdict


def reported(payload: Mapping[str, Mapping[str, object]], controller_id: str) -> None:
    """Note, as of when ``controller_id``'s pass began, each kind it had
    nothing newer of, but one it left unread, and each on a clock of its own it
    was told to read in full and reported read; then end the rows of the asks
    that answers, by the moments a read request is judged by."""

    pass_, at = pass_began(controller_id), read_at(controller_id)
    whole = pass_.value.get("whole", ()) if pass_ else ()
    for kind, report in payload.items():
        if report.get("carried"):
            if not report.get("left_unread"):
                readings.record(_UNCHANGED + kind, {}, observed_at=at)
        elif report["ok"] and kind in whole:
            readings.record(_WHOLE + kind, {}, observed_at=at)
    if answered := ReadMoments.now().read.get(DEPENDENCY_RUN_KIND):
        reading_due.answered(DEPENDENCY_RUN_KIND, answered)


def _read_whole(read: SweepRead) -> list[str]:
    """The kinds on a clock of their own that a pass reading ``read`` reads in full."""

    kinds = STORED_KINDS if read["every_kind"] else read["kinds"]
    return [
        kind
        for kind in kinds
        if kind not in read["subjects"] and cadence.swept(kind) and cadence.own_clock(kind) is not None
    ]


def _clock_due(kind: str) -> bool:
    """Whether ``kind``, on a clock of its own, is due by it: its clock has
    run out since a pass last read it in full, or none ever did."""

    clock = cadence.own_clock(kind)
    whole = _noted().get(_WHOLE + kind)
    return clock is not None and (whole is None or reached(whole + clock))


def step_tried(step: SweepStep) -> datetime | None:
    """When a pass was last told to run ``step``, or None for never."""

    return _noted().get(_TRIED + step)


def kinds_unchanged() -> dict[str, datetime]:
    """When a pass last had nothing newer of each kind than HQ holds."""

    return {key.removeprefix(_UNCHANGED): at for key, at in _noted().items() if key.startswith(_UNCHANGED)}


@projected
def _noted() -> dict[str, datetime]:
    """When each step was last tried, each kind on its own clock last read in
    full, and each last unchanged, by its key: one read for every one of them
    asked about."""

    return readings.observed(_TRIED, _WHOLE, _UNCHANGED)


def _held() -> list[tuple[str, datetime]]:
    """When each kind HQ holds and each step was last tried; a step never
    tried counts from the oldest part, so it joins the next pass due."""

    tried = [*kinds_tried().items()]
    tried += [(step, at) for step in SweepStep if (at := step_tried(step))]
    first = oldest_sweep(tried)
    return [*tried, *((step, first) for step in SweepStep if first and step not in dict(tried))]


def _unread(held: list[tuple[str, datetime]]) -> list[str]:
    """Every kind every sweep reads that HQ holds no reading of, each due
    now: a controller reports each kind it reads, unconnected or not, so a
    kind stays unread only until a pass reads it."""

    stored = {name for name, _at in held}
    return sorted(kind for kind in STORED_KINDS if kind not in stored and cadence.every_sweep(kind))


def _on_sweep(name: str) -> bool:
    """Whether every sweep runs ``name``: a step, or a kind on no slower clock of its own."""

    return isinstance(name, SweepStep) or cadence.every_sweep(name)


def oldest_sweep(held: Iterable[tuple[str, datetime]] | None = None) -> datetime | None:
    """Of what every sweep does, when the part it tried longest ago was tried,
    from ``held`` (each kind and step, and when it was tried) or what HQ holds.

    A kind HQ reads itself (a public registry) is stored beside these and is
    not the sweep's to refresh: counted here, its age would make every run a
    sweep. Tried, not read: a provider that is down has been tried, and is
    tried again at the next interval rather than on every run.
    """

    return min((at for name, at in (_held() if held is None else held) if _on_sweep(name)), default=None)


def _lagging(held: list[tuple[str, datetime]], forced: tuple[ForcedRead, ...], interval: timedelta) -> set[str] | None:
    """The kinds and steps a pass due on the cadence runs when only some of
    the sweep is due, as a kind a sweep carried while an operation acted on it
    is, so no provider is read again for what it was just read for; None, for
    the whole sweep.

    One due within half an interval joins the pass, so passes stay few; a
    kind due on its own clock joins it too.
    """

    if _asks_everything(forced):
        return None
    every = [(name, read_at) for name, read_at in held if _on_sweep(name)]
    near = {name for name, read_at in every if reached(read_at + interval / 2)}
    if len(near) == len(every):
        return None
    return near | {kind for kind, _read_at in held if cadence.swept(kind) and _clock_due(kind)}


def _probing(reads: dict[str, object], held: list[tuple[str, datetime]], forced: tuple[ForcedRead, ...]) -> object:
    """``reads``, with each kind events keep current that is neither due on
    its own clock nor asked for read only in part: for nothing asked, so its
    provider reads what its change probe says moved, as an informer relists,
    and a delivery that never arrived is read at the next pass. A
    controller's kind with a clock of its declaration's is carried by its
    own plan."""

    if _asks_everything(forced):
        return reads
    asked = _asked_kinds(forced)
    probed: dict[str, list[str]] = {
        kind: [] for kind, _read_at in held if kind not in asked and covers(kind) and not _clock_due(kind)
    }
    return reads | {"subjects": probed | cast(dict[str, list[str]], reads["subjects"])}


def _carry(controller_id: str, forced: tuple[ForcedRead, ...], *, failing: bool = False) -> list[str]:
    """The connections a controller's sweep reports as last found: none
    without a controller, and never one somebody asked to read."""

    if not controller_id:
        return []
    asked = {read.connection_ref for read in forced if read.connection_ref}
    return [ref for ref in cadence.carried_connections(controller_id, failing=failing) if ref not in asked]


def _asks_everything(forced: tuple[ForcedRead, ...]) -> bool:
    """Whether one of the asked-for reads asked for every kind."""

    return any(read.kinds is None for read in forced)


def _asked_kinds(forced: tuple[ForcedRead, ...]) -> set[str]:
    """Every kind the asked-for reads force, none of which asked for every kind."""

    return {kind for read in forced for kind in read.kinds or ()}


def _some(kinds: set[str], forced: tuple[ForcedRead, ...], *, whole: set[str]) -> dict[str, object]:
    """A pass that reads only ``kinds``: each read in full that is ``whole``
    (due on the sweep's clock), and each other only for what of it every read
    that forces it asked for, as its provider names it (a repository)."""

    subjects: dict[str, list[str]] = {}
    for kind in sorted(kinds - whole):
        asked = [read.subject for read in forced if kind in (read.kinds or ())]
        if asked and all(asked):
            subjects[kind] = sorted(set(asked))
    return {"every_kind": False, "kinds": sorted(kinds), "subjects": subjects}


@MESSAGE
class SweepRead(TypedDict):
    """What a pass reads of the kinds."""

    every_kind: bool
    """The pass reads every kind it has a reader for; when false, it reads kinds."""
    kinds: list[ResourceKind]
    """The kinds a pass that does not read every kind reads, and none beside them."""
    subjects: dict[str, list[Annotated[str, Field(max_length=255)]]]
    """Each kind the pass reads only in part, with what of it was asked for as its provider names it, such as a
    repository; a kind not named is read in full.
    """


@MESSAGE
class SweepVerdict(TypedDict):
    ok: bool
    interval_seconds: int
    carry: list[str]
    read: SweepRead
    steps: list[SweepStep]
    """What the pass does beside reading kinds."""
    due: bool
    reason: str
    age_seconds: NotRequired[int]
    """Absent before anything has been swept."""


# ----- The next read of each thing a pass reads, as stored rows -----


def _own_clock(kind: str) -> timedelta | None:
    """How often a kind slower than the sweep declares it is read."""

    return OBSERVATIONS[kind].every if kind in OBSERVATIONS else None


def clocks() -> dict[str, Clock]:
    """How often each kind a sweep reads, and each step, is read: on every
    sweep, or on its declaration's clock, which waits for a sweep while nobody
    uses HQ."""

    quick, slow = cadence.quickest_sweep_interval(), cadence.slowest_sweep_interval()
    found = dict.fromkeys(SweepStep, Clock(slow, quick)) | {kind: Clock(slow, quick) for kind in _swept()}
    return found | {kind: Clock(max(every, slow), every) for kind in _swept() if (every := _own_clock(kind))}


def _swept() -> tuple[str, ...]:
    return tuple(kind for kind in STORED_KINDS if cadence.swept(kind))


def subject_clocks() -> dict[str, Clock]:
    """How often what has a row of its own is read, where that is not how often its kind is."""

    slow, login = cadence.slowest_sweep_interval(), cadence.ssh_probe_interval()
    return {REPOSITORY_KIND: Clock(slow, FULL_READ_EVERY), SweepStep.CONNECTIONS: Clock(max(login, slow), login)}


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
        joining=frozenset(kind for kind in swept if not _own_clock(kind)),
        slack=cadence.sweep_interval() / 2,
    )


def begun(began: datetime, steps: Iterable[str]) -> None:
    """A pass that ``began`` then takes what is due. Each of ``steps`` it is
    told to run is over as it begins, so one that fails is tried again with
    the next sweep, never on every pass."""

    reading_due.take_pass(reach(), began)
    settle_steps(began, steps)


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
    for kind, report in payload.items():
        if kind not in every:
            continue
        if _failed(kind, report):
            ends.setdefault(reading_due.again(began, every[kind], RETRY_AFTER, _named(report)), []).append(kind)
        elif not report.get("carried"):
            ends.setdefault(_next(kind, began, began, every[kind]), []).append(kind)
        elif _own_clock(kind):
            # Its plan had nothing to read yet: due an interval after its last read.
            after = _next(kind, kinds_tried().get(kind, began), began, every[kind])
            reading_due.settle(own((kind,)) & taken_by(began), began, *after)
    for (due_at, soon_at), kinds in ends.items():
        reading_due.settle(own(kinds), began, due_at, soon_at)
    if (repositories := payload.get(REPOSITORY_KIND)) and repositories["ok"] and not repositories.get("carried"):
        _repositories(repositories, began)


def _whole_refusals(report: Mapping[str, Any]) -> dict[str, datetime | None]:
    """What a report was refused all of, by its scope, each with the moment its provider named."""

    refused = [part for part in report.get("refused_parts", ()) if part["part"] == WHOLE]
    return {part["scope"]: moment(part.get("retry_at")) for part in refused}


def _failed(kind: str, report: Mapping[str, Any]) -> bool:
    """Whether a report says its kind was tried and not read. A kind on its
    own clock keeps it over all it reads, so one part refused whole is tried
    again with the rest."""

    return not report["ok"] or bool(_own_clock(kind) and _whole_refusals(report))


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
    interval after, one refused is tried again, and one left unread for the
    allowance leads the next pass."""

    refused, clock = _whole_refusals(report), subject_clocks()[REPOSITORY_KIND]
    refused.pop("", None)
    named = {record["repository"]: not record.get("carried") for record in report["records"]}
    reading_due.sync(REPOSITORY_KIND, named.keys() | refused.keys())
    _settle(of(REPOSITORY_KIND, [name for name, read in named.items() if read]), began, clock)
    unread = {name for name in report.get("left_unread", ()) if not refused.get(name)}
    if unread:
        reading_due.leave(of(REPOSITORY_KIND, unread), began)
    for name in refused.keys() - unread:
        reading_due.settle(
            of(REPOSITORY_KIND, (name,)), began, *reading_due.again(began, clock, RETRY_AFTER, refused[name])
        )


def probed(payload: Iterable[Mapping[str, Any]], began: datetime) -> None:
    """The connections the pass that ``began`` then probed are stored. One
    that logs in to a machine and answered is left alone for its interval;
    one that did not is tried with each sweep, and no sooner while nobody
    uses HQ, since a host counts each login it refuses."""

    logs_in = ProviderConnection.objects.filter(provider__in=LOGS_IN, probed=True, unreported_at=None)
    refs = set(logs_in.values_list("connection_ref", flat=True))
    reading_due.sync(SweepStep.CONNECTIONS, refs)
    answers = {
        each["connection_ref"].strip(): each["ok"] for each in payload if each["probed"] and not each.get("carried")
    }
    for answered, clock in (
        (True, subject_clocks()[SweepStep.CONNECTIONS]),
        (False, clocks()[SweepStep.CONNECTIONS]),
    ):
        if tried := [ref for ref, ok in answers.items() if ref in refs and ok == answered]:
            _settle(of(SweepStep.CONNECTIONS, tried), began, clock)


def asked(
    kinds: Collection[str], at: datetime, *, connection: str = "", every: bool = False, subject: str = ""
) -> None:
    """Somebody asked at ``at`` for a read of ``kinds``, of what of them is
    named ``subject``, of all ``connection`` reads, or of ``every`` kind, or an
    outside service said it changed: a pass that begins from then reads it.
    A kind on its declaration's clock is asked for by its name alone, since
    its read is work of its own, such as a dependency run."""

    wanted = {each for kind in kinds for each in forced_kinds("", kind) or ()}
    if connection:
        reading_due.ask(SweepStep.CONNECTIONS, ("", connection), at)
    if not wanted:
        wanted = set(clocks()) if every else set(forced_kinds(connection, "") or ()) if connection else set()
    elif subject:
        if DEPENDENCY_RUN_KIND in wanted:
            reading_due.ask_once(DEPENDENCY_RUN_KIND, subject, at)
            wanted.remove(DEPENDENCY_RUN_KIND)
        # One HQ has not read yet is found by the question every sweep asks.
        if REPOSITORY_KIND in wanted and reading_due.ask(REPOSITORY_KIND, (subject,), at):
            wanted -= read_together((REPOSITORY_KIND,))
    wanted -= {kind for kind in wanted if _own_clock(kind)}.difference(kinds)
    if wanted:
        reading_due.ask_rows(own(wanted), at)
