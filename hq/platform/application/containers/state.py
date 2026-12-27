"""How a container stands, as Docker last reported it: whether it runs, and
what its own health check says.

Two facts with one owner each, so a page that asks whether a container is up
and one that asks whether it is well never read the same word two ways.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import override

from ..tone import Tone, Toned
lazy from ..ui import measured

# Docker's status ends with its health check's verdict: "Up 11 hours (healthy)".
_CHECK = re.compile(r"\s*\((healthy|unhealthy|health: [^)]*)\)\s*$")


class ContainerState(Toned):
    """A container's state, in the words of the Engine API's ``State.Status``.
    Only a running container is up. One that is stopped or was never started
    may be so on purpose, so it is no fault of its own."""

    RUNNING = "running", Tone.GOOD
    CREATED = "created", Tone.NEUTRAL
    PAUSED = "paused", Tone.SERIOUS
    RESTARTING = "restarting", Tone.SERIOUS
    REMOVING = "removing", Tone.SERIOUS
    EXITED = "exited", Tone.NEUTRAL
    DEAD = "dead", Tone.SERIOUS
    # A record that names no state Docker has.
    UNKNOWN = "unknown", Tone.SERIOUS
    # One its connection has not answered for since it was read
    # (``Running.as_last_read``): what it does now is unknown, and no fault of its own.
    NOT_READ = "not read", Tone.NEUTRAL

    @classmethod
    def read(cls, word: str) -> ContainerState:
        """The state a record's word names, or unknown."""

        return cls(word) if word in cls else cls.UNKNOWN

    @property
    @override
    def label(self) -> str:
        """Its state as a person says it: Docker's own word, but for a stop."""

        return {"exited": "stopped", "created": "not started"}.get(self, self.value)

    @property
    def running(self) -> bool:
        return self is ContainerState.RUNNING

    @property
    def behind_a_name(self) -> Tone:
        """Its tone where a name leads to it: there, one that does not run is down."""

        return self.tone if self.running or self is ContainerState.NOT_READ else Tone.SERIOUS


@dataclass(frozen=True, slots=True)
class ContainerCount:
    """How many containers the sweep found and how many of them run: the one
    count a machine, the estate and the dashboard say."""

    running: int
    total: int
    # Those known only as last read (``ContainerState.NOT_READ``), neither
    # running nor stopped as far as HQ knows.
    unread: int = 0

    @classmethod
    def of(cls, states: Iterable[ContainerState]) -> ContainerCount:
        found = list(states)
        return cls(
            running=sum(1 for state in found if state.running),
            total=len(found),
            unread=sum(1 for state in found if state is ContainerState.NOT_READ),
        )

    @property
    def read(self) -> bool:
        """Whether how many run is known, of any of them or of none there."""

        return self.unread < self.total or not self.total

    @property
    def stopped(self) -> int:
        return self.total - self.running - self.unread

    @property
    def said(self) -> str:
        """The count as every page says it."""

        read = f"{self.running} of {measured(self.total - self.unread, 'running')}"
        unread = measured(self.unread, "not read")
        return read if not self.unread else unread if not self.read else f"{read}, {unread}"


class HealthCheck(Toned):
    """What a container's own health check last said, in Docker's word for it
    (``State.Health.Status``): passing is good, anything else is to be looked at."""

    HEALTHY = "healthy", Tone.GOOD
    UNHEALTHY = "unhealthy", Tone.ATTENTION
    STARTING = "starting", Tone.ATTENTION

    @classmethod
    def of(cls, status: str) -> HealthCheck | None:
        """The verdict Docker's status ends with, or None for a container with no check."""

        found = _CHECK.search(status)
        word = found.group(1).removeprefix("health: ") if found else ""
        return cls(word) if word in cls else None

    @property
    def said(self) -> str:
        """The verdict as a sentence's words: ``health check passing``."""

        return _SAID[self]


_SAID = {
    HealthCheck.HEALTHY: "health check passing",
    HealthCheck.UNHEALTHY: "health check failing",
    HealthCheck.STARTING: "health check starting",
}


def uptime_of(status: str) -> str:
    """Docker's status without its health check: ``Up 11 hours``. A status
    with none is itself, so a moment it quotes stays one (``moments.Reworded``)."""

    found = _CHECK.search(status)
    return status[: found.start()] if found else status
