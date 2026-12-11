"""What a held request is about, and how a handler declares the baseline a
person compares it to and the words its card reads.

The declarations alone, apart from ``approvals``, which measures a request and
decides it, so a handler, a policy and a card read them without loading the
gate.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from hq.platform.core.digests import digest

if TYPE_CHECKING:
    from hq.domains.control_plane.models import ApprovalRequest

DECLARATIONS = "infrastructure"


@dataclass(frozen=True, slots=True)
class ApprovalSubject:
    """What a held request is about, and what it would be measured against."""

    kind: str
    resource_key: str
    baseline: dict[str, Any]


def fingerprint(capability: str, target: Any, payload: dict[str, Any], baseline: dict[str, Any]) -> str:
    """One digest over the requested call and the state it was read against.

    Both halves matter and for different reasons. The call is what would run, so
    a second request differing by one character is a different decision. The
    baseline is what a person compared it to, so a declaration that moves while
    the request waits makes the comparison they were shown untrue, and an
    approval of an untrue comparison is not an approval of anything.
    """

    return digest(
        {
            "capability": capability,
            "target": "" if target is None else str(target),
            "payload": payload,
            "baseline": baseline,
        }
    )


# Where ``measured_by`` puts a handler's own reading of what it acts on, and
# what a person deciding it is shown of that reading.
_MEASURED = "measured"
_SHOWN = "shown"
_SAID = "said"
_ENDS = "ends"


def measured_by[Handler: Callable[..., Any]](
    subject: Callable[[Any, Any], ApprovalSubject | None],
    *,
    shown: Callable[[ApprovalRequest], Any] | None = None,
    said: Callable[[ApprovalRequest], str] | None = None,
    ends: Callable[[ApprovalRequest], str] | None = None,
) -> Callable[[Handler], Handler]:
    """Declare what a held call of a handler is about, read from its validated
    command and its target, for a command that decides more than its target
    and payload say: a run's hosts resolve through HQ's facts, and a policy
    amendment's document through the declared policy, which move while it waits.

    ``shown`` reads a held call back as the comparison its card shows
    (``approval_review.ChangePreview``), from the baseline ``subject`` measured,
    and ``said`` as what it wants done, the words after "wants to" that say
    the whole change (``approval_review.asked``). ``ends`` says what waiting
    elsewhere would move what it is measured against, and so end it
    ("the waiting playbook changes are adopted"), or "" when nothing waits.
    """

    def declare(handler: Handler) -> Handler:
        setattr(handler, _MEASURED, subject)
        if shown is not None:
            setattr(handler, _SHOWN, shown)
        if said is not None:
            setattr(handler, _SAID, said)
        if ends is not None:
            setattr(handler, _ENDS, ends)
        return handler

    return declare


def subject_by(spec) -> Callable[[Any, Any], ApprovalSubject | None] | None:
    """The handler's own reading of what a held call is about, when it declares one."""

    return getattr(spec.handler, _MEASURED, None)


def shown_by(spec) -> Callable[[ApprovalRequest], Any] | None:
    """The handler's own reading of a held call for its card, when it declares one."""

    return vars(spec.handler).get(_SHOWN) if hasattr(spec.handler, "__dict__") else None


def said_by(spec) -> Callable[[ApprovalRequest], str] | None:
    """The handler's own words for what a held call wants done, when it declares them."""

    return vars(spec.handler).get(_SAID) if hasattr(spec.handler, "__dict__") else None


def ends_by(spec) -> Callable[[ApprovalRequest], str] | None:
    """The handler's own words for what waiting elsewhere would end a held call, when it declares them."""

    return vars(spec.handler).get(_ENDS) if hasattr(spec.handler, "__dict__") else None


# Where ``held_back_by`` puts a handler's reading of what stands in a call's way now.
_IN_WAY = "in_way"


@dataclass(frozen=True, slots=True)
class InWay:
    """What stands in the way of running a call now: the refusal its handler
    would raise, and what a held request's card says in Approve's place
    (``waits``), linked to it (``href``)."""

    refusal: Exception
    waits: str
    href: str


def held_back_by[Handler: Callable[..., Any]](
    in_way: Callable[[Any], InWay | None],
) -> Callable[[Handler], Handler]:
    """Declare what would refuse a call of a handler now for something else
    under way (another run on its machines), read from its validated command,
    so an agent's ask is refused as the handler would refuse it, and a request
    held before that began offers no Approve until it ends."""

    def declare(handler: Handler) -> Handler:
        setattr(handler, _IN_WAY, in_way)
        return handler

    return declare


def in_way_of(spec, command: Any) -> InWay | None:
    """What stands in the way of running ``command`` through ``spec`` now, when its handler declares it."""

    read = vars(spec.handler).get(_IN_WAY) if hasattr(spec.handler, "__dict__") else None
    return read(command) if read is not None else None


# Where ``waits_for_a_person`` puts a handler's test of a call too wide for a standing rule.
_WAITS = "waits"
# The key of a measured baseline that holds the comparison a person decides
# on, as ``{"before": ..., "after": ...}`` (``approval_review.preview``).
COMPARED = "compared"
# The key of a measured baseline that holds what the change reaches that a
# person should weigh before approving it, each a sentence the card warns with
# (``approval_review.review``).
WARNINGS = "warnings"


def waits_for_a_person[Handler: Callable[..., Any]](
    always: Callable[[Any], bool],
) -> Callable[[Handler], Handler]:
    """Declare that an agent's call of a handler waits for a person unless
    its own rule allows it, and that a call ``always`` holds true of waits
    whatever rule it has: a change wider than any standing consent covers."""

    def declare(handler: Handler) -> Handler:
        setattr(handler, _WAITS, always)
        return handler

    return declare


def every_call(_command: Any) -> bool:
    """``waits_for_a_person``'s test for a handler whose every call from an agent waits."""

    return True


def no_rule_allows(spec) -> bool:
    """Whether every call of ``spec`` an agent asks waits for a person, so no agent rule may allow it."""

    return waits(spec) is every_call


def waits(spec) -> Callable[[Any], bool] | None:
    """The handler's test of a call no rule may let past a person, when it waits for one by default."""

    # Read from the handler's own attributes, so a stand-in that answers every
    # name (a mock) declares nothing.
    return vars(spec.handler).get(_WAITS) if hasattr(spec.handler, "__dict__") else None
