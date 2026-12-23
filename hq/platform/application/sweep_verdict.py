"""Whether the controller should sweep now, and what the pass does.

The cadence (``cadence``) says how often each kind is read; this is the one
answer the controller asks for before each pass, built from what HQ holds and
the reads somebody asked for (``read_requests``). A step of the pass that is
not a kind (``SweepStep``) is held on the sweep's clock as an every-sweep kind
is, so a pass that reads only some kinds still runs each step that is due, and
no step waits on a pass that reads everything.
"""

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, NotRequired, TypedDict, cast

from django.utils import timezone
from pydantic import Field

from hq.domains.control_plane.bridge_names import ResourceKind
from hq.domains.control_plane.observations import read_together
from hq.platform.application.json_schemas import MESSAGE
lazy from hq.domains.control_plane.observations.cloudflare import WORKER_KIND
lazy from hq.domains.control_plane.providers import STORED_KINDS

from . import cadence, readings
from .answer_clock import reached
from .moments import Span
from .projection import projected
from .read_requests import ForcedRead, forced_kinds, forced_reads, unanswered
from .ui import counted, ended
lazy from . import release_snapshots
lazy from .facts import kinds_tried
lazy from .freshness import unswept
lazy from .inbound_events import covers, events_worker
lazy from .inventory import begin_pass, pass_began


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
    return (*forced_reads(), *unanswered(due)) if due else forced_reads()


def begin(controller_id: str) -> dict[str, object]:
    """A controller's pass begins: the verdict it follows, each step it is
    told to run held as tried now, as a kind's read is, so a step that fails
    is tried again at the next interval rather than on every pass."""

    verdict = sweep_due(controller_id)
    begin_pass(controller_id, whole=_read_whole(cast(SweepRead, verdict["read"])) if verdict["due"] else [])
    if verdict["due"]:
        for step in cast(list[SweepStep], verdict["steps"]):
            readings.record(_TRIED + step, {})
    return verdict


def reported(payload: Mapping[str, Mapping[str, object]], controller_id: str) -> None:
    """Note each kind on a clock of its own that ``controller_id``'s pass was
    told to read in full and reported read, as read in full when the pass began."""

    began = pass_began(controller_id)
    if began is None:
        return
    for kind in began.value.get("whole", ()):
        report = payload.get(kind) or {}
        if report.get("ok") and not report.get("carried"):
            readings.record(_WHOLE + kind, {}, observed_at=began.observed_at)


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


@projected
def _noted() -> dict[str, datetime]:
    """When each step was last tried and each kind on its own clock last read
    in full, by its key: one read for every one of them asked about."""

    return readings.observed(_TRIED, _WHOLE)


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
