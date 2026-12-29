"""Changes a credential may ask for but only a person may allow.

Authority answers "may this caller do it", never "does anybody want it done",
and anything that comes to hold a workstation's token (a compromised machine,
an agent following instructions it read somewhere) inherits its authority. So
for the kinds that matter most a person has to agree; what a held request may
and may not do is docs/Security.md#what-hq-enforces.
"""

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Annotated, Any, Final, cast, final

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from pydantic import ValidationError as PydanticValidationError
from pydantic_core import to_jsonable_python

from hq.domains.control_plane.models import (
    ApprovalRequest,
    ApprovalState,
    ManagedResource,
    OperationRequest,
    WorkflowInstance,
)
from hq.platform.core.attribution import own_operation
from hq.platform.core.demo_mode import stored_values
lazy from hq.domains.control_plane.providers import PROVIDERS, observed_spec
lazy from hq.platform.core.audit import bound_who, say_on_save

from . import askers
from .approval_subjects import DECLARATIONS, Change, fingerprint
from .checks import Need, Reading, broken, require
from .command_fields import Describe
from .command_target import Addressed, stored
from .contracts import Effect
from .held_answer import (
    HELD,
    ApprovalApplied,
    ApprovalRejected,
    HeldCall,
    all_waiting,
    serialize_approval,
    stands,
)
from .projection import read_once
from .record_errors import HostRefusal, PolicyError, RecordNotFound, Refused, worded
from .references import Kind, Reference
from .refusal_codes import Code
from .sealing import Sealed, sealer
from .security import (
    WEB_INTERFACE,
    AuthorizationError,
    Capability,
    Principal,
    decides_as,
    internal_principal,
    is_interactive,
)
from .titled import Titled
from .workflow_contracts import ActionLink
lazy from . import agent_access, capabilities, resources, roles
lazy from .action_links import Press, offer, with_lead
lazy from .approval_review import asked, ends
lazy from .automation_heads import settled
lazy from .automation_runs import APPLY as APPLY_PREVIEW
lazy from .capabilities import execute_approved, validate_command
lazy from .command_targets import item_name
lazy from .domains import disabled_with
lazy from .held_answer import ApprovalWithdrawn
lazy from .instance_rows import close_ended, newest
lazy from .instances import file_in, flow_of, one_flow, unoffered, workflow_of
lazy from .integration_specs import capability_fields
lazy from .labels import dotted, lower_first, say
lazy from .resource_refusals import UnsupportedResourceOperation
lazy from .resources import InvalidResourceInput
lazy from .role_choices import Role
lazy from .run_evidence import CHECK
lazy from .sequences import named
lazy from .ui import counted, ended
lazy from .work_runs import call_work

if TYPE_CHECKING:
    from .integration_specs import CapabilitySpec
    from .sequence_steps import Flow

# How many outstanding requests one actor may hold. A caller that has already
# asked for ten decisions and been answered none does not need an eleventh: it
# needs to stop. Without a ceiling, the cheapest way past this module is to fill
# the page it is read on.
MAX_PENDING_PER_ACTOR = 10

# Payload fields that turn a write into deleting whatever it does not name: an
# orphan prune removes every record the manifest leaves out, restricted ones
# included. Such a call is held like a destructive capability, whatever the
# capability's own effect says.
DELETING_FLAGS = ("prune_orphans",)


def is_destructive(spec, command: Any) -> bool:
    """Whether this call takes something away: by its effect, or by what it asks for."""

    if spec.effect is Effect.DESTRUCTIVE:
        return True
    return any(getattr(command, flag, False) is True for flag in DELETING_FLAGS)


AUDIT_LABEL = "Approval"


def audit_subject(held: ApprovalRequest) -> Reference:
    """What an approval's audit rows are about: the declaration it changes,
    else the thing of its own kind it acts on (a pull request, a project)."""

    declared = not held.resource_kind or held.resource_kind in PROVIDERS
    return Reference(Kind.RESOURCE if declared else held.resource_kind, held.resource_key)


class ApprovalError(PolicyError):
    """A decision could not be taken, and this says what a person should know."""


class Settled(HostRefusal):
    """A refusal that first marked the request lapsed or stale (``_settle``).

    A decision runs inside the runner's transaction, which a raise rolls back,
    mark and audit row with it, so the runner answers this one from inside it.
    """

    code = Code.PRECONDITION


class RefusedHold(ApprovalError):
    """A call that had to wait for a person and could not be made to.

    `reason` is written for the caller, so an adapter returns it rather than
    the exception's string form, under `code`.
    """

    code = Code.REFUSED_HOLD


class TooManyPendingApprovals(RefusedHold):
    """One actor is holding more outstanding requests than it may."""

    code = Code.TOO_MANY_PENDING_APPROVALS


class UnreadableSubject(RefusedHold):
    """A call a person must approve is about something HQ cannot show them.

    Refused rather than run: with no subject there is nothing to approve and no
    baseline to hold the approval to, and running it would turn "must wait for a
    person" into "runs whenever the read comes back empty".
    """

    code = Code.APPROVAL_SUBJECT_UNREADABLE


def _window() -> timedelta:
    hours = settings.SEVERINO_APPROVAL_WINDOW_HOURS
    return timedelta(hours=hours)


def hold_for_approval(
    spec,
    payload: dict[str, Any],
    command: Any,
    target: Any,
    *,
    principal: Principal,
    filed: Callable[[], Flow | None] = lambda: None,
    asked_under: Mapping[str, str] = frozendict(),
) -> HeldCall | None:
    """Hold this call for a person, or return nothing if it needs no holding.

    The one call site is the capability runner, immediately after authority and
    payload validation and before the handler. In that order on purpose: a
    caller that may not do this at all is told so, and a malformed request is
    still malformed, rather than either becoming a decision for somebody to read.
    What it is about is read from ``command``; ``payload`` is kept to replay.
    It is a step of the instance ``filed`` or its own change
    (``Change.flow``) answers as it is held, never later, and that is asked
    only of a new request: a repeat is the request already waiting, whose
    instance may offer no second one.
    """

    # Every non-interactive adapter runs a capability through the one runner,
    # so this check covers each one and a new adapter cannot bypass it. The
    # operator's own signed-in surfaces are the consent this waits for.
    if is_interactive(principal):
        return None
    if spec.target is not None:
        spec.target.record(target)  # a record HQ does not hold is refused as that, never held
    # A call its record or its change keeps from running is refused now, as
    # it would be when it runs, rather than held for an Approve that could not.
    named = capabilities.named_by(spec, command, target)
    if (unmet := capabilities.unmet(spec, named, principal, command)) is not None:
        raise HostRefusal(unmet)
    subject = change_asked(spec, command, target)
    if subject is None:
        raise UnreadableSubject(
            "This change needs approval, but HQ could not read what it would change. Check the target and ask again."
        )
    digest = fingerprint(spec.name, target, payload, subject.baseline)
    existing = _asked_already(spec.name, target, digest, principal)
    if existing is not None and not _lapsed(existing):
        # The same ask, again, from the same caller. Answered with the request
        # that is already waiting, so a caller that retries learns nothing new
        # and creates nothing new but the key its retry may come under.
        ApprovalRequest.objects.filter(pk=existing.pk).update(asked_under={**existing.asked_under, **asked_under})
        return _awaiting(existing, repeated=True)
    flow = one_flow(filed(), subject.flow)
    if (refused := unoffered(spec.name, named, principal)) is not None:
        raise HostRefusal(refused)
    outstanding = ApprovalRequest.objects.filter(
        requested_actor=principal.actor,
        requested_person_key=principal.person_key,
        state=ApprovalRequest.State.PENDING,
    ).count()
    if outstanding >= MAX_PENDING_PER_ACTOR:
        raise TooManyPendingApprovals(
            f"This caller already has {counted(outstanding, 'change')} waiting for "
            "approval. HQ takes no more from it until those are decided."
        )
    held = _request(spec.name, payload, target, subject, principal=principal, reason=getattr(command, "reason", ""))
    held.asked_under = dict(asked_under)
    with _asking(held, principal):
        try:
            with transaction.atomic():
                held.save(force_insert=True)
                file_in(held, flow)
        except IntegrityError:
            # The same caller's identical ask, written between the read above
            # and this one: answered as the repeat it is.
            existing = _asked_already(spec.name, target, digest, principal)
            if existing is None:
                raise
            return _awaiting(existing, repeated=True)
    return _awaiting(held, repeated=False)


def _request(
    capability: str, payload: dict[str, Any], target: Any, subject: Change, *, principal: Principal, reason: object
) -> ApprovalRequest:
    """What ``principal`` asks of a person, unsaved. The request alone: no
    declaration and no operation row, so there is nothing for the controller
    to claim and no filter has to exclude it."""

    return ApprovalRequest(
        capability=capability,
        target="" if target is None else str(target),
        payload=payload,
        resource_kind=subject.kind,
        resource_key=subject.key,
        baseline=subject.baseline,
        content_fingerprint=fingerprint(capability, target, payload, subject.baseline),
        **askers.kept(principal),
        reason=str(reason)[:300],
        expires_at=timezone.now() + _window(),
    )


@contextmanager
def _asking(held: ApprovalRequest, principal: Principal) -> Iterator[None]:
    with own_operation(held, operation=REQUEST, principal=principal):
        # The audit says it as the card does.
        say_on_save(held, str(asked(held, who=bound_who())))
        yield


def turn_down(work: OperationRequest, capability: str, subject: Change, reason: str, *, principal: Principal) -> None:
    """Reject what the finished ``work`` waits on a person to run:
    ``capability``, naming it. HQ asks that by offering the press alone, so
    its ask is stored only now, as the request it is, and its rejection is
    read, audited and refused as any other's. Each request that waits beside
    it, whoever asked, is answered with it."""

    asker = internal_principal("approvals")
    held = _request(capability, {"operation_id": str(work.pk)}, None, subject, principal=asker, reason="")
    held.instance = work.instance
    with _asking(held, asker):
        held.save(force_insert=True)
    waiting = [held]
    if work.instance is not None:
        # Whoever moves an instance HQ alone asked in is who it is listed for.
        WorkflowInstance.objects.filter(pk=work.instance.pk, asked_by="").update(asked_by=principal.actor)
        waiting = [*ApprovalRequest.objects.filter(instance=work.instance, state=ApprovalState.PENDING)]
    # One rejected leaves the rest superseded (``SequenceSpec.needs``), so none is asked again whether it waits.
    for each in waiting:
        _reject(each, reason, principal=principal)


def _asked_already(capability: str, target: Any, digest: str, principal: Principal) -> ApprovalRequest | None:
    """The pending request this caller already made for this exact change, if any.

    Keyed on the asker as well as the change: a hold is the asker's own, so a
    second caller asking the same thing gets its own request, read and
    approved as itself, never a way into the first caller's.
    """

    return ApprovalRequest.objects.filter(
        capability=capability,
        target="" if target is None else str(target),
        content_fingerprint=digest,
        **askers.asked_as(principal),
        state=ApprovalRequest.State.PENDING,
    ).first()


AWAITING_APPROVAL: Final = "awaiting_approval"


def is_held(result: dict[str, Any]) -> bool:
    """Whether a capability's answer is a call waiting for a person."""

    return result.get("status") == AWAITING_APPROVAL


def _awaiting(held: ApprovalRequest, *, repeated: bool) -> HeldCall:
    """What a non-interactive caller is told, which is not an error.

    A success with a state, because the caller has nothing to fix and nothing
    to retry: a failure reads as something to try again, and a caller that
    tries again builds a queue of identical decisions. What waiting elsewhere
    would end it is said too (``approval_review.ends``), so the caller knows
    the request may end without a decision.
    """

    ending = ends(held)
    return {
        "ok": True,
        "status": AWAITING_APPROVAL,
        "queued": False,
        "applied": False,
        "message": (
            "This change needs approval in HQ. Nothing is written or queued "
            "until an operator approves it, which a token cannot. Report the "
            f"request id to your user, and read `{HELD}` by that id for how it stands."
            + (f" {ended(f'Cancelled if {lower_first(ending)}')}" if ending else "")
        ),
        "repeated": repeated,
        "approval": serialize_approval(held),
    }


# How a request that ran nothing ended, as the refusal its caller is answered with.
_UNAPPLIED = {
    ApprovalState.EXPIRED: (
        Code.EXPIRED,
        "This request expired before it was decided, so nothing was written. Ask again if you still need the change.",
    ),
    ApprovalState.STALE: (
        Code.STALE,
        (
            "This request's target changed after you asked, so nothing was written. "
            "Ask again if you still need the change."
        ),
    ),
    ApprovalState.WITHDRAWN: (Code.WITHDRAWN, "You withdrew this request, so nothing was written."),
}


def outcome(held: ApprovalRequest) -> dict[str, Any] | Refused | None:
    """What the held call answers once it is settled, or None while a person may still decide it.

    Approved, it is what the call answered when it ran. Any other end is a
    refusal, which the caller reads as it would the call refused outright:
    rejected, with the note left, or lapsed or overtaken with nothing
    written.
    """

    state = stands(held)
    if state == ApprovalRequest.State.PENDING:
        return None
    if state == ApprovalRequest.State.APPROVED:
        return held.result
    if state == ApprovalRequest.State.REJECTED:
        note = held.decision_note.strip()
        # By an operator, or by an agent that turned down the preview it applies (``turn_down``).
        said = f"This change was rejected in HQ: {note}" if note else "This change was rejected in HQ."
        return Refused(said, code=Code.OPERATOR_REJECTED)
    code, said = _UNAPPLIED[state]
    return Refused(said, code=code)


def lapse_expired() -> int:
    """Mark every request past its expiry lapsed, and every one whose
    workflow instance ended stale, and say how many moved.

    For the hourly sweep: such a request already stands so everywhere
    (``held_answer.stands``), and this makes the record say it.
    """

    waiting = ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING)
    return sum(map(_lapsed, waiting.select_related("instance")))


def _lapsed(held: ApprovalRequest) -> bool:
    """Record that nobody may decide the pending ``held`` any more, and say whether it was."""

    if (state := stands(held)) not in _LAPSES:
        return False
    operation, note = _LAPSES[state]
    return _settle(held, state, note, operation=operation, principal=internal_principal("approvals"))


def _settle(held: ApprovalRequest, state: str, note: str, *, operation: str, principal: Principal) -> bool:
    """Record an outcome nobody chose, in a savepoint of its own, and say
    whether it was: a request decided since ``held`` was read keeps its
    decision, read again here under the lock.

    A caller that goes on to raise ``Settled`` must not leave its own
    transaction raised: rolled back, the mark the refusal explains is
    gone and the request is found still pending, offering the next reader a
    decision that cannot be taken.
    """

    with own_operation(held, operation=operation, principal=principal), transaction.atomic():
        waiting = ApprovalRequest.objects.select_for_update().filter(pk=held.pk, state=ApprovalRequest.State.PENDING)
        if (locked := waiting.first()) is not None:
            _record(locked, state, decision_note=note)
    return locked is not None


def _lock_pending(held: ApprovalRequest) -> ApprovalRequest:
    """Re-read a request under a lock, inside the caller's transaction, and refuse one already decided."""

    locked = ApprovalRequest.objects.select_for_update().get(pk=held.pk)
    require(DECIDABLE, locked)
    return locked


def _record(row: ApprovalRequest, state: str, **fields: Any) -> None:
    """Write a decision: its state, when, and the fields it sets. Who took it
    is its audit row's (``approval_review.review``)."""

    row.state = state
    row.decided_at = timezone.now()
    for name, value in fields.items():
        setattr(row, name, value)
    row.save(update_fields=("state", "decided_at", *fields))
    close_ended(row)


def _named(named: Mapping[str, Any]) -> ApprovalRequest | None:
    """The request a decision names, from the one read of those waiting where it waits."""

    wanted = str(named.get("approval_id", ""))
    if (waiting := next((row for row in all_waiting() if str(row.pk) == wanted), None)) is not None:
        return waiting
    return stored(ApprovalRequest)(wanted)


def _undecided(held: ApprovalRequest) -> Reading:
    now = copy(held)
    now.state = stands(held)
    if now.state == ApprovalState.PENDING:
        return Reading.met()
    return Reading.unmet(detail=f"That request is already {now.get_state_display().lower()}, so nothing was written")


# What a held request must be for anyone to decide it, or its asker to take it back.
DECIDABLE = (Need("request-undecided", _undecided, worded("That request is decided")),)
# Pausing agents or blocking one stops what it already asked for, not only
# what it asks next; rejecting it still answers it.
APPROVABLE = (
    *DECIDABLE,
    Need(
        "asker-unstopped",
        lambda held: held.pk not in _stopped(),
        worded("The agent that asked for this is paused or blocked. Resume or allow it to approve this, or reject it"),
    ),
)
HELD_REQUEST = Addressed(find=_named, missing=worded("That approval request was not found."), by=("approval_id",))
# A caller is told of a request that is not its own the same as of none at all.
OWN_REQUEST = replace(HELD_REQUEST, missing=worded("You have no request with that id."), may=askers.asked_it)


REQUEST = Titled("approval.request", "Requested a change that needs approval")
APPROVE = "approval.approve"
REJECT = "approval.reject"
WITHDRAW = "approval.withdraw"
LAPSE = Titled("approval.lapse", "Approval request expired")
# Each decision a person takes on a held request, by its command.
DECISIONS: Final = (APPROVE, REJECT)
# Why a request whose subject moved since it was asked is not approved: where
# its Approve would be, and what its press answers.
MOVED: Final = "This changed after the agent asked. Ask the agent to request it again."
# HQ settling a request whose step's work started by another route, or whose workflow instance ended.
OVERTAKE = Titled("approval.overtake", "Approval request outdated")
# How each request nobody may decide any more is recorded, by where it stands.
_LAPSES = {
    ApprovalState.EXPIRED: (LAPSE, "It expired without an answer."),
    ApprovalState.STALE: (OVERTAKE, "Its workflow ended first."),
}


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why one reader may not take one decision: what a page says where its
    button would be, and what the decision raises: ``error``, or, for a reader
    short of what it takes, ``Principal.require``'s own refusal of ``needs``."""

    words: str
    error: Exception | None = None
    needs: tuple[Capability | str, ...] = ()


@dataclass(frozen=True, slots=True)
class Offer:
    """What one held request offers one reader: a button for each decision
    they may take, drawn refused where the request's state refuses it now,
    and why the reader may take no other, in their words."""

    actions: tuple[ActionLink, ...]
    withheld: str


NO_OFFER: Final = Offer((), "")


def refusals(principal: Principal, rows: Iterable[ApprovalRequest]) -> dict[Any, dict[str, Refusal | None]]:
    """Who may decide a held request, for each of ``rows``: each decision's
    refusal by its capability name, None where ``principal`` may take it.

    The one rule: a decision refuses what this refuses (``require_decidable``)
    and a page offers what it allows (``offers``), so the two cannot disagree.
    What the request itself must be is its command's ``needs``, which its press
    and its run ask.
    """

    return {row.pk: {decision: _refusal(principal, row, decision) for decision in DECISIONS} for row in rows}


def require_decidable(principal: Principal, held: ApprovalRequest, decision: str) -> None:
    """Raise what the rule refuses ``principal`` for ``decision`` on ``held``."""

    refused = refusals(principal, (held,))[held.pk][decision]
    if refused is None:
        require(capabilities.command_spec(decision).needs, held)
        return
    if refused.error is not None:
        raise refused.error
    principal.require(*refused.needs)


def offers(principal: Principal, rows: Iterable[ApprovalRequest]) -> dict[Any, Offer]:
    """What each of ``rows`` offers ``principal``, by its id: the only place a
    decision's button is made, and only for a decision the rule allows.

    An Approve its press could not apply now is drawn refused, saying why:
    both ask ``_measured``, here only where the rule would offer Approve.
    """

    rows = tuple(rows)
    asked = {row.pk: row for row in rows}
    offered = {}
    for pk, refused in refusals(principal, rows).items():
        actions = tuple(
            _decision_link(pk, each, _refused_now(asked[pk], each, principal))
            for each, why in refused.items()
            if why is None
        )
        withheld = next((why.words for why in refused.values() if why), "")
        offered[pk] = Offer(actions, withheld)
    return offered


def _refused_now(held: ApprovalRequest, decision: str, principal: Principal) -> Refused | None:
    """Why ``decision`` on ``held`` would be refused now, or None: its
    command's own answer, then, for an Approve, what it could not apply."""

    refused = capabilities.refusal(decision, {"approval_id": str(held.pk)})
    if refused is not None or decision != APPROVE:
        return refused
    ready = _measured(held, principal, drawn=True)
    if ready is None:
        return Refused(MOVED)
    return ready if isinstance(ready, Refused) else None


_RETIRED: Final = "This command no longer exists."


@stored_values()
def _measured(held: ApprovalRequest, principal: Principal, *, drawn: bool = False) -> Approval | Refused | None:
    """What ``principal`` approving ``held`` now would run, or why it would
    not: None where its subject moved since it was asked, or its call
    no longer validates or measures (a machine gone); else what its command
    would refuse its asker now, for which it keeps waiting. Its press runs
    what this answers, and a page draws the press by it (``drawn``)."""

    spec, target = capabilities.command_spec(held.capability), held.target or None
    acting = askers.runs_as(
        held,
        principal.capabilities,
        approved_by=decides_as(principal),
        approval=str(held.id),
        passkey_at=principal.passkey_at,
    )
    try:
        command = validate_command(spec, held.payload, target, drawn=drawn)
        named = capabilities.named_by(spec, command, target)
        refused = capabilities.would_store_stand_ins(spec, named) or capabilities.unmet(
            spec, named, acting, command, drawn=drawn
        )
        if refused is None and moved(held, spec, command, drawn=drawn):
            return None
        refused = refused or unoffered(spec.name, named, acting)
    except HostRefusal, PydanticValidationError:
        return None
    return refused or Approval(spec, command, target, acting, frozenset(held.payload), flow_of(held))


# Whoever ``_refusal`` lets decide: it asks more of a reader than the
# decision's own grant, so a decision's link is made only once it has answered.
_DECIDER = Principal("", WEB_INTERFACE, frozenset({Capability.DECIDE_APPROVALS}))


def _decision_link(approval_id: Any, decision: str, refused: Refused | None = None) -> ActionLink:
    press = Press(decision, {"approval_id": str(approval_id)}, name=decision, answered=(refused,))
    link = cast(ActionLink, offer(press, _DECIDER))
    return with_lead(link, leads=decision == APPROVE)


def _stopped() -> frozenset[Any]:
    """Which waiting requests an asker the brakes hold now asked for, one read
    however many of them are drawn."""

    waiting = ApprovalRequest.objects.filter(agent_access.held_askers(), state=ApprovalRequest.State.PENDING)
    return read_once("approvals.stopped", lambda: frozenset(waiting.values_list("pk", flat=True)))


def _refusal(principal: Principal, held: ApprovalRequest, decision: str) -> Refusal | None:
    """Why ``principal`` may not take ``decision`` on ``held``, or None.

    Only a person, and not the caller that asked. The interface is the test,
    never a capability: a capability to approve would be one more thing the
    requesting token could be granted, and the gate would be back where it
    started.
    """

    if (decided := broken(DECIDABLE, held)) is not None:
        return _said(ApprovalError(decided.said))
    need = [*capabilities.command_spec(decision).required_capabilities]
    if decision == APPROVE:
        spec = capabilities.capability_spec(held.capability)
        if spec is None:
            group = disabled_with(held.capability)
            return _said(ApprovalError(say(t"{group} is disabled. Enable it to approve this.") if group else _RETIRED))
        # The approver has to be allowed to do the thing themselves. Otherwise
        # this would be a way to run a capability the clicker does not hold.
        need += spec.required_capabilities
    if not is_interactive(principal):
        return _said(AuthorizationError("Approve this in the browser, signed in. An agent cannot approve a change."))
    if principal.actor == held.requested_actor:
        return _said(AuthorizationError("You cannot approve a request you asked for."))
    if not principal.permits(*need):
        # A device's token can lack what its person's role holds, which a new
        # sign-in grants (``InsufficientScope``).
        if principal.grantable.intersection(need):
            return Refusal("Sign in again to approve this.", needs=tuple(need))
        return Refusal(_deciders(need), needs=tuple(need))
    return None


def _said(error: Exception) -> Refusal:
    return Refusal(str(error), error)


def _deciders(need: list[Capability | str]) -> str:
    """Who may take a decision a reader's role does not let them: the roles that grant it."""

    named = [Role(role).label.lower() for role in Role.values if roles.grants(role).issuperset(need)]
    if not named:
        return "No role can approve this."
    return f"Only {' or '.join(f'{name}s' for name in named)} can decide this."


@dataclass(frozen=True, slots=True)
class ApproveCommand:
    """The request to approve."""

    approval_id: Annotated[str, Describe(api="The request to approve.")]


@dataclass(frozen=True, slots=True)
class RejectCommand:
    """The request to reject, and a note for the agent that asked."""

    approval_id: Annotated[str, Describe(api="The request to reject.")]
    note: Annotated[str, Describe("A note for the agent that asked.")] = ""


def approve(_command: ApproveCommand, *, principal: Principal, current: ApprovalRequest) -> ApprovalApplied:
    """Agree to a held change and run exactly the call that was held.

    The replay runs under a principal that names whoever asked and who allowed
    it, so the audit trail keeps saying that a token asked and a person agreed.
    Not one transaction end to end: a superseded mark is written before the
    refusal (``Settled``), and only the application is atomic.
    """

    with own_operation(current, operation=APPROVE, principal=principal):
        return _apply(current, principal)


@final
class Approved(Sealed):
    """A held change a person has just approved, the only thing ``execute_approved`` runs (``sealing``).

    Only ``_apply`` makes one, once the approver may decide and the change is
    still what was asked. It carries the whole change and who acts, so what
    runs is what the person saw.
    """

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class Approval:
    """What an ``Approved`` carries: the change a person approved, who it
    runs as (its asker, with ``approved_by`` naming the person), and the
    workflow instance it was asked in."""

    spec: CapabilitySpec
    command: Any
    target: str | int | None
    acting: Principal
    sent: frozenset[str]
    filed: Flow | None = None


_seal, approval = sealer(Approved, Approval)


def _apply(held: ApprovalRequest, principal: Principal) -> ApprovalApplied:
    require_decidable(principal, held, APPROVE)
    ready = _measured(held, principal)
    if ready is None:
        _settle(
            held,
            ApprovalRequest.State.STALE,
            "Its target changed after it was requested.",
            operation=APPROVE,
            principal=principal,
        )
        raise Settled(MOVED)
    if isinstance(ready, Refused):
        # It keeps waiting: what is in its way may end, and says why until then.
        raise HostRefusal(ready)
    with transaction.atomic():
        # Re-read under a lock. Two people can have this page open, and an
        # approval applied twice is the change made twice, which for a queued
        # operation is caught by its idempotency key and for a declaration is not.
        locked = _lock_pending(held)
        # The one binding that runs as someone other than whoever started the
        # operation: the approver agreed, and the change is the requester's.
        with own_operation(held, operation=ready.spec.name, principal=ready.acting):
            result = execute_approved(_seal(ready), asked_under=locked.asked_under)
        _record(locked, ApprovalRequest.State.APPROVED, result=result)
    # Work it queued is said as it stands now, the word its card draws.
    work = call_work(locked)
    said = ended(f"Approved. {work.standing.label}") if work is not None else "Approved and applied."
    return {"ok": True, "approved": str(locked.id), "result": result, "message": said}


@dataclass(frozen=True, slots=True)
class WithdrawCommand:
    """The held request to withdraw, which you asked for."""

    approval_id: Annotated[
        str, Describe(api="The held request to withdraw. The `approval.id` its held answer carried.")
    ]


def withdraw(_command: WithdrawCommand, *, principal: Principal, current: ApprovalRequest) -> ApprovalWithdrawn:
    """Take back a held request its asker no longer wants, before anybody decides it.

    Only the caller that asked may: another caller's request reads as one
    nothing holds (``OWN_REQUEST``). Withdrawn, it applies nothing, no person is
    asked to decide it, and it no longer counts against its asker's
    ``MAX_PENDING_PER_ACTOR``.
    """

    with own_operation(current, operation=WITHDRAW, principal=principal), transaction.atomic():
        locked = _lock_pending(current)
        _record(locked, ApprovalRequest.State.WITHDRAWN)
    return {"ok": True, "withdrawn": str(locked.id)}


def reject(command: RejectCommand, *, principal: Principal, current: ApprovalRequest) -> ApprovalRejected:
    """Refuse a held change, so the caller's request has an answer either way."""

    require_decidable(principal, current, REJECT)
    with transaction.atomic():
        _reject(_lock_pending(current), command.note, principal=principal)
    return {"ok": True, "rejected": str(current.id), "message": "Rejected."}


def _reject(locked: ApprovalRequest, note: str, *, principal: Principal) -> None:
    """Record the rejection, under the command that runs."""

    with own_operation(locked, principal=principal):
        _record(locked, ApprovalRequest.State.REJECTED, decision_note=note.strip()[:300])
    if locked.capability == APPLY_PREVIEW:
        settled()


def for_audit_event(event) -> ApprovalRequest | None:
    """The request an audit row is about, if it is about one."""

    return stored(ApprovalRequest)(event.object_id) if event.object_type == AUDIT_LABEL else None


def private_requests() -> frozenset[str]:
    """The id of each request whose command's record keeps something private."""

    def read() -> frozenset[str]:
        held = ApprovalRequest.objects.values_list("pk", "capability")
        return frozenset(str(pk) for pk, name in held if capabilities.private_in_command(name) is not None)

    return read_once("approvals.private_requests", read)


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


def change_asked(spec, command: Any, target: Any, *, drawn: bool = False) -> Change | None:
    """What a held call would change, which it is measured against: shared by
    hold and approve, whose fingerprints must match. None for a read, or a
    record HQ holds no more.
    """

    # Reads never wait for anybody: an effect added later is held unless it says it changes nothing.
    if not spec.effect.changes:
        return None
    try:
        current = capabilities.acted_on(spec, command, target, drawn=drawn)
        if spec.change is not None:
            change = spec.change(command, current)
            return change if isinstance(change, Change) else None
        if spec.subject_resource == DECLARATIONS and current is not None:
            return Change(kind=current.kind, key=current.key, read=baseline_of(current))
        return _record_asked(spec, target, current)
    except RecordNotFound:
        return None


def overtake(capability: str, command: Any, filed: Flow | None, result: Mapping[str, Any], *, by: Principal) -> None:
    """Settle stale every other request whose step a call of ``capability``
    took (a person's own press, or another request approved, ``by``): each
    held for it in the workflow instance the call's work is in, else the one
    ``filed`` names, and each that instance no longer needs, whichever
    command it asks (``SequenceSpec.awaits``). What each asks is under way
    without it, so nobody is asked to decide it. Its note names the work that
    overtook it, and its asker hears ``stale``. A preview (``CHECK``) does
    nothing a request asked for, so it overtakes none."""

    if getattr(command, CHECK, False):
        return
    asked = result.get("operation") or {}
    work = OperationRequest.objects.filter(pk=asked["id"]).select_related("instance").first() if asked else None
    row = work.instance if work is not None else None
    if row is None and filed is not None:
        row = newest(filed.sequence, filed.key)
    spec = named(row.workflow) if row is not None else None
    if row is None or spec is None:
        return
    note = ended(dotted("Its step's work started without it", asked.get("url") or ""))
    waiting = ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING, instance=row)
    for held in waiting.exclude(pk__in=[by.approval] if by.approval else []):
        if held.capability == capability or not spec.awaits(row, held):
            _settle(
                held, ApprovalRequest.State.STALE, note, operation=OVERTAKE, principal=internal_principal("approvals")
            )


def moved(held: ApprovalRequest, spec, command: Any, *, drawn: bool = False) -> bool:
    """Whether what ``held`` acts on no longer measures as it did when it was
    asked, so approving it would apply something other than its card shows:
    the press settles it stale (``_apply``), and no page offers its
    approval (``offers``)."""

    target = held.target or None
    current = change_asked(spec, command, target, drawn=drawn)
    baseline = current.baseline if current is not None else {}
    return fingerprint(held.capability, target, held.payload, baseline) != held.content_fingerprint


def _record_asked(spec, target: Any, current: Any) -> Change:
    """A record's baseline is its canonical read, taken internally: it is shown
    to the person deciding, never returned to the caller.
    """

    kind = spec.subject_resource or spec.name
    if target is None or not spec.subject_resource:
        return Change(kind=kind, key="" if target is None else str(target))
    try:
        baseline = resources.get_resource(
            spec.subject_resource,
            target,
            principal=internal_principal("approval-baseline"),
            strict=False,
        )
    except UnsupportedResourceOperation, InvalidResourceInput:
        # No canonical read: still holdable, but staleness cannot be detected.
        baseline = {}
    if baseline and spec.effect is not Effect.DESTRUCTIVE:
        # A change shows the fields it sends, as they are now, and the record's
        # name; the rest of a read (a last push, open pulls) moves with sweeps.
        read = baseline.get("resource", baseline)
        # A field is as its save keeps it, whole, over what the read tells of it:
        # each reader is told theirs as it is said (``approval_review.preview``).
        kept = spec.keeps
        held = {**baseline, **(to_jsonable_python(kept.read(current)) if kept else {})}
        sent = {key: held[key] for key in capability_fields(spec) if key in held}
        baseline = {"name": item_name(read) if isinstance(read, dict) else "", **sent}
    return Change(kind=kind, key=str(target), read=baseline)


def leads(approval_id: str) -> str:
    """Where the request ``approval_id`` leads whoever decided it: the page of its workflow (``instances.workflow_of``)."""

    held = ApprovalRequest.objects.filter(pk=approval_id).first()
    link = workflow_of(held) if held is not None else None
    return link.url if link is not None else ""
