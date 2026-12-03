"""What a held request is about, and the baseline a person compares it to.

Shared by holding a call and approving it, whose fingerprints must match, and
by a page drawing a held request, which asks whether it still measures as it
did when it was asked (``moved``), so no page offers an approval the press
would settle stale.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hq.domains.control_plane.models import ApprovalRequest, ManagedResource
from hq.platform.core.digests import digest
lazy from hq.domains.control_plane.providers import observed_spec

from .contracts import Effect
from .record_errors import RecordNotFound
from .security import internal_principal
lazy from . import resources
lazy from .command_targets import item_name
lazy from .integration_specs import capability_fields
lazy from .resource_refusals import UnsupportedResourceOperation
lazy from .resources import InvalidResourceInput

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


def baseline_of(resource: ManagedResource) -> dict[str, Any]:
    """The declaration as it stands, in the three terms a change moves, and the
    live record as the spec it reproduces, which an apply is compared against.

    The generation is in here deliberately. Two declarations can carry the same
    spec with different histories, and an approval of "apply what is declared"
    is an approval of the revision that was declared when it was asked for. The
    live record is its spec alone: every sweep rewrites the rest of what it read.
    """

    return {
        "spec": resource.spec,
        "enabled": resource.enabled,
        "generation": resource.generation,
        "observed": observed_spec(resource) or {},
    }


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
    elsewhere would move what it is measured against, and so end it once
    done ("adopting the waiting playbooks"), or "" when nothing waits.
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


def shown_by(spec) -> Callable[[ApprovalRequest], Any] | None:
    """The handler's own reading of a held call for its card, when it declares one."""

    return vars(spec.handler).get(_SHOWN) if hasattr(spec.handler, "__dict__") else None


def said_by(spec) -> Callable[[ApprovalRequest], str] | None:
    """The handler's own words for what a held call wants done, when it declares them."""

    return vars(spec.handler).get(_SAID) if hasattr(spec.handler, "__dict__") else None


def ends_by(spec) -> Callable[[ApprovalRequest], str] | None:
    """The handler's own words for what waiting elsewhere would end a held call, when it declares them."""

    return vars(spec.handler).get(_ENDS) if hasattr(spec.handler, "__dict__") else None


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


def approval_subject(spec, command: Any, target: Any) -> ApprovalSubject | None:
    """What a held call is about, and its baseline. Shared by hold and approve,
    whose fingerprints must match. None for a read or a missing target.
    """

    # Reads never wait for anybody: an effect added later is held unless it says it changes nothing.
    if not spec.effect.changes:
        return None
    if (measured := getattr(spec.handler, _MEASURED, None)) is not None:
        return measured(command, target)
    if spec.subject_resource == DECLARATIONS:
        return _declaration_subject(command, target)
    return _record_subject(spec, target)


def moved(held: ApprovalRequest, spec, command: Any) -> bool:
    """Whether what ``held`` acts on no longer measures as it did when it was
    asked, so approving it would apply something other than its card shows:
    the press settles it stale (``approvals._apply``), and no page offers its
    approval (``approvals.refusals``)."""

    target = held.target or None
    current = approval_subject(spec, command, target)
    baseline = current.baseline if current is not None else {}
    return fingerprint(held.capability, target, held.payload, baseline) != held.content_fingerprint


def _declaration_subject(command: Any, target: Any) -> ApprovalSubject | None:
    if target is not None:
        resource = ManagedResource.objects.filter(key=str(target)).first()
        if resource is None:
            return None
        return ApprovalSubject(resource.kind, resource.key, baseline_of(resource))
    # No target means a declaration being brought into existence, and the kind
    # it will have is in the command.
    return ApprovalSubject(str(getattr(command, "kind", "")), str(getattr(command, "key", "")), {})


def _record_subject(spec, target: Any) -> ApprovalSubject | None:
    """A record's baseline is its canonical read, taken internally: it is shown
    to the person deciding, never returned to the caller.
    """

    kind = spec.subject_resource or spec.name
    if target is None or not spec.subject_resource:
        return ApprovalSubject(kind, "" if target is None else str(target), {})
    try:
        baseline = resources.get_resource(
            spec.subject_resource,
            target,
            principal=internal_principal("approval-baseline"),
            strict=False,
        )
    except RecordNotFound:
        return None
    except UnsupportedResourceOperation, InvalidResourceInput:
        # No canonical read: still holdable, but staleness cannot be detected.
        baseline = {}
    if baseline and spec.effect is not Effect.DESTRUCTIVE:
        # A change shows the fields it sends, as they are now, and the record's
        # name; the rest of a read (a last push, open pulls) moves with sweeps.
        read = baseline.get("resource", baseline)
        sent = {key: baseline[key] for key in capability_fields(spec) if key in baseline}
        baseline = {"name": item_name(read) if isinstance(read, dict) else "", **sent}
    return ApprovalSubject(kind, str(target), baseline)
