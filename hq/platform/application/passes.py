"""What the keeper's passes cost (``core.ahead``), counted as each runs and held
in this process's memory alone: the last hour, minute by minute, so what it
holds never grows with how long HQ runs."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from threading import Lock, local
from time import monotonic, thread_time

KEPT = timedelta(hours=1)


@dataclass(slots=True)
class Derived:
    """One derivation over some passes: how often it was derived, how often its
    answer came out as the one kept before, and the seconds of CPU it took,
    less what the derivations it asked took."""

    times: int = 0
    same: int = 0
    cpu: float = 0.0


@dataclass(slots=True)
class Tally:
    """Some passes: how many, the seconds of CPU they took, and each derivation they ran, by name."""

    passes: int = 0
    cpu: float = 0.0
    answers: dict[str, Derived] = field(default_factory=dict)

    def add(self, other: Tally) -> None:
        self.passes += other.passes
        self.cpu += other.cpu
        for name, each in other.answers.items():
            held = self.answers.setdefault(name, Derived())
            held.times, held.same, held.cpu = held.times + each.times, held.same + each.same, held.cpu + each.cpu


class _Running(local):
    """The pass on this thread, none on any other: its tally, and the CPU of
    what each derivation under way asked."""

    tally: Tally | None = None
    asked: list[float]


class Passes:
    """The passes of this process, counted since ``since`` on the monotonic clock."""

    def __init__(self, since: float | None = None) -> None:
        self._since = monotonic() if since is None else since
        self._minutes: dict[int, Tally] = {}
        self._lock = Lock()
        self._running = _Running()

    @contextmanager
    def counted(self) -> Iterator[None]:
        """The block is one pass."""

        self._running.tally = tally = Tally(passes=1)
        self._running.asked = [0.0]
        began = thread_time()
        try:
            yield
        finally:
            self._running.tally = None
            tally.cpu = thread_time() - began
            self.keep(tally)

    @contextmanager
    def deriving(self, name: str) -> Iterator[Derived]:
        """The block derives ``name`` and says whether it came out the ``same``; counted where a pass runs it."""

        one, running = Derived(times=1), self._running
        if running.tally is None:
            yield one
            return
        running.asked.append(0.0)
        began = thread_time()
        try:
            yield one
        finally:
            took = thread_time() - began
            one.cpu = took - running.asked.pop()
            running.asked[-1] += took
            running.tally.add(Tally(answers={name: one}))

    def keep(self, tally: Tally) -> None:
        with self._lock:
            self._minutes.setdefault(self._drop_old(), Tally()).add(tally)

    def last_hour(self) -> tuple[Tally, timedelta]:
        """What the passes of the last hour cost, and how much of it this process has run for."""

        found = Tally()
        with self._lock:
            self._drop_old()
            for each in self._minutes.values():
                found.add(each)
        return found, min(KEPT, timedelta(seconds=monotonic() - self._since))

    def _drop_old(self) -> int:
        """Forget each minute past the last hour; the one it is now."""

        now = int(monotonic() // 60)
        for minute in [each for each in self._minutes if each <= now - KEPT // timedelta(minutes=1)]:
            del self._minutes[minute]
        return now


PASSES = Passes()
