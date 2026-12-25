"""What a running container uses beside the limits it is run with, from its
runtime reading: the one answer the container page and the containers
resource give to what it costs."""

from dataclasses import dataclass
from datetime import datetime

from hq.domains.control_plane.observations.portainer import MEMORY_BASES, RuntimeRecord

# What a runtime record its sweep took no sample of says of its use.
NO_SAMPLE = {"usage_read_at": None, "memory_usage_basis": ""}


@dataclass(frozen=True, slots=True)
class Usage:
    # Bytes in use, and how they were counted (MEMORY_BASES' words).
    memory: int
    memory_basis: str
    # Bytes and CPUs it is limited to; zero is no limit.
    memory_limit: int
    cpu_limit: float
    # A share of one core since the sweep before; None until two sweeps
    # sampled one run of it.
    cpu_percent: float | None
    read_at: datetime | None

    @property
    def memory_of_limit(self) -> float | None:
        """Its memory as a percentage of its limit; None without one."""

        return round(self.memory / self.memory_limit * 100, 1) if self.memory_limit else None


def usage_of(runtime: RuntimeRecord | None) -> Usage | None:
    """What one runtime record says the container uses; None where its sweep
    took no sample (it was not running, or the controller predates it)."""

    if runtime is None:
        return None
    read_at, basis = runtime.usage_read_at, runtime.memory_usage_basis
    if read_at is None and not basis:
        return None
    return Usage(
        memory=runtime.memory_usage,
        memory_basis=MEMORY_BASES.get(basis, basis),
        memory_limit=runtime.memory_limit,
        cpu_limit=runtime.cpu_limit,
        cpu_percent=runtime.cpu_percent,
        read_at=read_at,
    )
