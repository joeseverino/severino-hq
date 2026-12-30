"""Values HQ keeps of its own, each with when it was true: when a worker or a
channel last arrived, and what HQ last noted of itself.

A reading of a service outside HQ is an observation kind's, in the inventory
(``inventory.keep``), never a value here.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import reduce
from operator import or_
from typing import Any

from django.db.models import Q, QuerySet
from django.utils import timezone

lazy from hq.platform.core.models import UpstreamReading

from .answer_clock import FRAME, reached
from .projection import read_once

# Every heartbeat's key ends so, and when each was noted is held the same way.
_HEARTBEAT = "-heartbeat"
_HEARD = "readings.heard"
# How each server's sites answered as it last loaded them, by the server's name after it.
SITES_ANSWERED = "sites-answered:"


def stored(key: str) -> UpstreamReading | None:
    return UpstreamReading.objects.filter(key=key).first()


def observed(*prefixes: str) -> dict[str, datetime]:
    """When each reading whose key starts with one of ``prefixes`` was true, by its key."""

    named = reduce(or_, (Q(key__startswith=prefix) for prefix in prefixes))
    return dict(UpstreamReading.objects.filter(named).values_list("key", "observed_at"))


def kept(prefix: str) -> QuerySet[UpstreamReading]:
    """Each reading whose key starts with ``prefix``."""

    return UpstreamReading.objects.filter(key__startswith=prefix).order_by("key")


def record(key: str, value: Any, *, observed_at: datetime | None = None) -> None:
    """Store a value. ``observed_at`` is when it was true, if not now."""
    UpstreamReading.objects.update_or_create(
        key=key, defaults={"value": value, "observed_at": observed_at or timezone.now()}
    )
    read_once(_HEARD, dict).clear()


def heartbeat(name: str) -> str:
    """The reading that holds when ``name`` last arrived."""

    return f"{name}{_HEARTBEAT}"


def note(name: str, *, every: timedelta, holds: dict[str, Any] | None = None) -> bool:
    """Record that ``name`` arrived now, at most once per ``every``, as
    an age is worded no finer, or at once where it now ``holds`` something
    else; None keeps what it holds. Whether it was recorded."""

    reading = stored(heartbeat(name))
    before = {} if reading is None else reading.value
    if holds is None:
        holds = before
    if reading is not None and holds == before and timezone.now() - reading.observed_at < every:
        return False
    record(heartbeat(name), holds)
    return True


@dataclass(frozen=True, slots=True)
class Heard:
    """When a worker or channel last arrived, and whether that is overdue
    (``cadence.silent_after``)."""

    name: str
    # None in a derived answer keyed on every heartbeat (``derived_inputs.judgment``)
    # until it is overdue: before then it moves with every arrival, and only
    # whether it arrived lately keys that answer.
    at: datetime | None
    overdue: bool

    def withheld(self) -> Heard:
        return self if self.overdue else replace(self, at=None)


def judged(silent_after: Callable[[str], timedelta]) -> tuple[Heard, ...]:
    """Every heartbeat, by name, each judged overdue or not now by how long
    after its arrival ``silent_after`` says it is due."""

    rows = UpstreamReading.objects.filter(key__endswith=_HEARTBEAT).values_list("key", "observed_at")
    return tuple(
        Heard(name, at, reached(at + silent_after(name)))
        for name, at in sorted((key.removesuffix(_HEARTBEAT), at) for key, at in rows)
    )


# The derivation of every heartbeat's judgment (``derived_inputs.judgment``).
HEARD = "infrastructure.heard"


def withheld() -> bool:
    """Whether the derivation in progress is keyed on every heartbeat's
    judgment (``HEARD``), not on their rows, and so reads no moment until it
    is overdue. One that learns what it reads is keyed so too."""

    frame = FRAME.get()
    return frame is not None and (frame.learns or HEARD in frame.answers)


def heard_once(judge: Callable[[bool], tuple[Heard, ...]]) -> dict[str, Heard]:
    """Every heartbeat by name as ``judge`` judges it for the derivation in
    progress (``withheld``), read once a projection, so each worker or channel
    that reports adds no query."""

    found = read_once(_HEARD, dict)
    if (mode := withheld()) not in found:
        found[mode] = {each.name: each for each in judge(mode)}
    return found[mode]
