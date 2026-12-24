"""How a bearer token is let through an agent door, the same on /mcp/ and the machine API.

Each door parses its own transport; what it asks is answered here, once. The
questions are apart because the doors ask them at different moments.
"""

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass, replace

from . import agent_access, agent_devices, agent_limits
from .agent_limits import StreamSlot
from .agent_registry import observe, observe_ungranted
from .denials import record_denial, record_limited, settle
from .projection import shared_until_written
from .record_errors import Refused
from .refusal_codes import Code
from .refusal_status import wants_scope
from .security import AuthorizationError, Capability, Principal, agent_subject
from .tokens import KEYS, TokenError, Ungranted, token_principal, verify
from .ui import ended


@dataclass(frozen=True, slots=True)
class Stopped:
    """A good token whose call is stopped before any brake is read: who it is,
    and its refusal, for calling faster than its rate or from nowhere the
    tailnet could place it."""

    principal: Principal
    refusal: Refused
    # What the thing that refused said, which its audit row keeps as well.
    detail: str = ""


MISSING = Refused("An access token is required.", code=TokenError.code)

# What an MCP request carries from its door to each tool call in it.
_carried: ContextVar[Stopped | None] = ContextVar("hq_agent_stopped", default=None)


@shared_until_written()
def admit(bearer: str, *, interface: str, source: str) -> Principal | Stopped | Refused:
    """The principal ``bearer`` names on ``interface``, or why there is none: a
    good token that grants nothing HQ can use is refused naming the least
    ``scope`` that gets in, a 403 rather than a 401.

    A refused token is recorded against ``source``. An admitted one spends its
    rate before any write, so a flood costs no write past its refusal. A call
    the tailnet could not place is stopped here, where the two doors meet, so
    neither can let it through as the client alone. The person its token
    names is read once for what they hold and what is recorded of the agent.
    """

    if not bearer:
        unadmitted = MISSING
    else:
        try:
            api = agent_access.declared_api()
            if (switched := api.switched) is not None:
                KEYS.read_since(switched)
            principal = api.held(token_principal(verify(bearer, api.signed_with), interface))
        except TokenError as exc:
            unadmitted = exc.refused
        except Ungranted as exc:
            # Verified, so it is its agent's refusal, recorded as theirs.
            observe_ungranted(exc.principal, source=source)
            return _granting_nothing(exc)
        except AuthorizationError as exc:
            unadmitted = _granting_nothing(exc)
        else:
            return admitted(principal, source=source)
    record_denial(interface=interface, reason=unadmitted.code, source=source, authenticated=False)
    return unadmitted


def _granting_nothing(refusal: AuthorizationError) -> Refused:
    """``refusal`` of a good token in RFC 6750's word for one that grants too little, on both doors."""

    return Refused(refusal.reason, code=Code.INSUFFICIENT_SCOPE, details=wants_scope(Capability.READ))


def admitted(principal: Principal, *, source: str) -> Principal | Stopped:
    """``principal``, whose token verified, let through from ``source`` as
    ``admit`` lets one through: within its rate, placed and observed.

    Apart from ``admit`` for a development server's agent door (``hq_call
    --agent``), whose principal comes from its command line in place of a
    token, so every step after the token is the one production takes.
    """

    limited = agent_limits.limits().take(agent_subject(principal))
    if limited is not None:
        return Stopped(principal, limited)
    settle(principal.actor)
    placed = agent_devices.place(source)
    principal = replace(principal, device=placed.node_id)
    observe(principal, placed.device)
    if placed.refused is not None:
        detail = ended(f"tailscaled said: {placed.detail}") if placed.detail else ""
        return Stopped(principal, agent_access.unplaced(placed.refused, detail), detail)
    return principal


@contextlib.contextmanager
def carrying(admitted: Principal | Stopped) -> Iterator[Principal]:
    """The caller ``admitted`` names, with the refusal that stopped it carried for the block to ``refused``."""

    if not isinstance(admitted, Stopped):
        yield admitted
        return
    with _carried.set(admitted):
        yield admitted.principal


def refused(caller: Principal | Stopped, *, source: str = "") -> Refused | None:
    """The refusal that applies to ``caller`` now, recorded by its name; None lets it act.

    Asked only after authentication, so only a valid caller learns of it. What
    stopped the call at admission comes first, from ``caller`` or the request
    carrying it: a rate refusal is counted rather than written each time, and
    an unplaced call is recorded against the address it came from, which is
    all HQ knows of where it was.
    """

    stopped = caller if isinstance(caller, Stopped) else _carried.get()
    principal = caller.principal if isinstance(caller, Stopped) else caller
    applies = stopped.refusal if stopped is not None else agent_access.refusal(principal)
    if applies is None:
        return None
    if applies.code.waits:
        _count(principal, applies, source)
    else:
        record_denial(
            interface=principal.interface,
            reason=applies.code,
            actor=principal.actor,
            source=source,
            detail=stopped.detail if stopped is not None else "",
            device=principal.device,
        )
    return applies


@contextlib.contextmanager
def at_once(principal: Principal, *, source: str = "") -> Iterator[Refused | None]:
    """One of ``principal``'s calls at once, held for the block; the block is given the
    refusal instead when the agent, or every agent together, has all of them in flight."""

    held = agent_limits.limits().occupy(agent_subject(principal))
    if isinstance(held, Refused):
        _count(principal, held, source)
        yield held
        return
    with held:
        yield None


def stream_opened(principal: Principal, *, source: str = "", watching: tuple[str, ...] = ()) -> StreamSlot | Refused:
    """One of ``principal``'s listen streams, watching the resources
    ``watching`` names, held until the slot is given back, or the refusal,
    recorded, when the agent has all of them open."""

    held = agent_limits.limits().listen(agent_subject(principal), watching)
    if isinstance(held, Refused):
        _count(principal, held, source)
    return held


def spend(principal: Principal, *, source: str = "") -> Refused | None:
    """One of ``principal``'s calls spent on work HQ does for it outside a
    request (a watched resource read again), or the refusal, counted as a
    call's is, when it is past its rate."""

    limited = agent_limits.limits().take(agent_subject(principal))
    if limited is not None:
        _count(principal, limited, source)
    return limited


def _count(principal: Principal, limited: Refused, source: str) -> None:
    """``limited`` counted against ``principal``, as the Agents page reads its refusals for asking too much."""

    record_limited(
        interface=principal.interface,
        reason=limited.code,
        actor=principal.actor,
        source=source,
        device=principal.device,
    )


def challenge(*params: tuple[str, str]) -> str:
    """A ``WWW-Authenticate: Bearer`` value of ``params``, as either door writes one."""

    return "Bearer " + ", ".join(f'{name}="{_quoted(value)}"' for name, value in params)


def _quoted(value: str) -> str:
    """``value`` as the inside of an HTTP quoted-string (RFC 9110 section 5.6.4)."""

    return value.replace("\\", "\\\\").replace('"', '\\"')
