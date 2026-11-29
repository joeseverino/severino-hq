"""Whether the controller should sweep now, and which kinds the pass reads.

The cadence (``cadence``) says how often each kind is read; this is the one
answer the controller asks for before each pass, built from what HQ holds and
the reads somebody asked for (``read_requests``).
"""

from datetime import datetime, timedelta

from django.utils import timezone

from hq.domains.control_plane.models import ProviderInventory
from hq.domains.control_plane.observations.contract import read_together

from . import cadence
from .derivations import passed
from .moments import Span
from .read_requests import ForcedRead, forced_reads
from .ui import ended
lazy from .freshness import unswept
lazy from .inbound_events import covers


def sweep_due(controller_id: str = "") -> dict[str, object]:
    """Whether the controller should sweep now, and why.

    The oldest sweep decides, unless a pending ``ReadRequest`` makes it due
    whatever the cadence says. The reason rides along because a controller
    that stopped sweeping and one told not to look are the same from outside,
    and only one of them is a fault.
    """

    forced = forced_reads()
    interval = cadence.sweep_interval()
    held = list(ProviderInventory.objects.values_list("kind", "read_at"))
    oldest = cadence.oldest_sweep(held)
    verdict: dict[str, object] = {
        "ok": True,
        "interval_seconds": int(interval.total_seconds()),
        # Connections the sweep reports as they last were rather than probes.
        "carry": _carry(controller_id, forced),
        "forced": [read.as_dict() for read in forced],
        # When not empty, every kind the sweep reads: set when the cadence is
        # not due and every pending request names its kinds, or when only some
        # kinds are due, as one an operation acted on mid-sweep is.
        "only_kinds": [],
        "carry_kinds": _carry_kinds(held, forced),
    }
    if oldest is None:
        return {**verdict, "due": True, "reason": ended(unswept().words)}
    age = timezone.now() - oldest
    due = age >= interval
    reason = (
        f"The oldest reading is {Span(age)} old and everything is read "
        f"every {Span(interval)}: {'due' if due else 'not due'}."
    )
    if not due and forced:
        reason += ended(f" A refresh was asked for {', '.join(read.label for read in forced)}")
        # Due only because somebody asked: SSH is left as it was last found,
        # working or not, unless it is what they asked for.
        verdict["carry"] = _carry(controller_id, forced, failing=True)
        verdict["only_kinds"] = _asked_kinds(forced)
    elif due and (lagging := _lagging(held, forced, interval)):
        verdict["only_kinds"] = sorted(read_together(lagging) | set(_asked_kinds(forced)))
    return {
        **verdict,
        "due": due or bool(forced),
        "reason": reason,
        "age_seconds": int(age.total_seconds()),
    }


def _lagging(held: list[tuple[str, datetime]], forced: tuple[ForcedRead, ...], interval: timedelta) -> set[str]:
    """The kinds a pass due on the cadence reads when only some of the sweep
    is due, as a kind a sweep carried while an operation acted on it is, so
    no provider is read again for what it was just read for; none, for the
    whole sweep.

    A kind due within half an interval joins the pass, so the sweep never
    splits into passes that each miss what only a whole sweep reads (the
    connections, analytics); one due on its own clock joins it too.
    """

    if any(read.kinds is None for read in forced):
        return set()
    every = [(kind, read_at) for kind, read_at in held if cadence.every_sweep(kind)]
    near = {kind for kind, read_at in every if passed(read_at + interval / 2)}
    if len(near) == len(every):
        return set()
    return near | {
        kind
        for kind, read_at in held
        if cadence.swept(kind) and (clock := cadence.own_clock(kind)) is not None and passed(read_at + clock)
    }


def _carry_kinds(held: list[tuple[str, datetime]], forced: tuple[ForcedRead, ...]) -> list[str]:
    """The kinds events keep current that the sweep reports as they last
    were: neither due on their own clock nor asked for. A controller's kind
    with a clock of its declaration's is carried by its own plan."""

    if any(read.kinds is None for read in forced):
        return []
    asked = {kind for read in forced for kind in read.kinds or ()}
    return sorted(
        kind
        for kind, read_at in held
        if kind not in asked
        and covers(kind)
        and (every := cadence.own_clock(kind)) is not None
        and not passed(read_at + every)
    )


def _carry(controller_id: str, forced: tuple[ForcedRead, ...], *, failing: bool = False) -> list[str]:
    """The connections a controller's sweep reports as last found: none
    without a controller, and never one somebody asked to read."""

    if not controller_id:
        return []
    asked = {read.connection_ref for read in forced if read.connection_ref}
    return [ref for ref in cadence.carried_connections(controller_id, failing=failing) if ref not in asked]


def _asked_kinds(forced: tuple[ForcedRead, ...]) -> list[str]:
    """Every kind the asked-for reads force, or none to say every kind, when
    one of them asked for everything."""

    if any(read.kinds is None for read in forced):
        return []
    return sorted({kind for read in forced for kind in read.kinds or ()})
