"""The runner's consent, for a test that calls a declaration writer directly.

A writer takes a ``capabilities.Consented``, which only the runner makes, so a
test reaches one as an approved run holds it (``consented``), or through
the runner itself, as a command of its own (``another_command_writing``).
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from hq.domains.control_plane.models import ApprovalRequest

from ..approvals import APPROVE
from ..capabilities import Consent, Consented, _seal, execute_capability
from ..contracts import Effect
from ..integration_specs import CapabilitySpec
from ..integration_testing import commands_registered
from ..security import Capability, Principal
from .writers import keyed


@dataclass(frozen=True, slots=True)
class _Nothing:
    """A command that takes nothing."""


def consented(principal: Principal) -> Consented:
    """The consent an approved run hands a writer for ``principal``."""

    return _seal(Consent(principal, approved=True))


# A person signed in to the browser, who may do everything.
_OPERATOR = Principal("example-operator", "web", frozenset(Capability))


def pressed(
    name: str, target: str | int | None = None, /, *, principal: Principal = _OPERATOR, **payload: Any
) -> dict[str, Any]:
    """What the command ``name`` answers ``principal``, who presses it."""

    return execute_capability(name, keyed(payload), principal=principal, target=target)


def decided(held: ApprovalRequest) -> str:
    """The state a person's approval leaves it in, kept though the press that
    settled it was refused inside its retry key's transaction."""

    pressed(APPROVE, approval_id=str(held.pk))
    held.refresh_from_db()
    return held.state


# The name of the command ``another_command_writing`` registers.
ANOTHER_COMMAND = "example.things.tidy"


@contextmanager
def another_command_writing(write: Callable[[Consented], object]) -> Iterator[str]:
    """A change command about something other than declarations, whose handler
    calls ``write`` with the consent the runner gives it; yields its name.

    It never says it acts on a declaration, so the default hold does not
    judge it: whatever it writes is held to the consent alone.
    """

    def handler(_command: _Nothing, *, consented: Consented) -> dict[str, Any]:
        write(consented)
        return {"ok": True}

    spec = CapabilitySpec(
        ANOTHER_COMMAND,
        "Tidy example things.",
        Effect.REMOTE_WRITE,
        Capability.MANAGE_INFRASTRUCTURE,
        _Nothing,
        handler,
        subject_resource="example.things",
    )
    with commands_registered(spec):
        yield spec.name
