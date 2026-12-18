"""Changes a credential may ask for but only a person may allow.

Authority answers "may this caller do it", never "does anybody want it done",
and anything that comes to hold a workstation's token (a compromised machine,
an agent following instructions it read somewhere) inherits its authority. So
for the kinds that matter most a person has to agree; what a held request may
and may not do is docs/Security.md#what-hq-enforces.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from functools import wraps
from typing import TYPE_CHECKING, Annotated, Any, Final, cast, final

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from pydantic import ValidationError as PydanticValidationError

from hq.domains.control_plane.models import APPROVAL_LAPSE, ApprovalRequest, ManagedResource
from hq.platform.core.attribution import own_operation
lazy from hq.domains.control_plane.providers import PROVIDERS, observed_spec
lazy from hq.platform.core.audit import bound_who, say_on_save
lazy from hq.platform.core.models import AuditLog

from .answer_clock import reached
from .approval_subjects import DECLARATIONS, ApprovalSubject, fingerprint, subject_by
from .command_fields import Describe
from .contracts import Effect
from .derivations import as_of
from .held_answer import HELD, ApprovalApplied, ApprovalRejected, HeldCall, serialize_approval
from .linked import Linked
from .record_errors import HostRefusal, PolicyError, RecordNotFound
from .references import Kind, Reference
from .refusal_codes import Code
from .refusal_status import RefusalEnvelope, refusal_of, refuse
from .sealing import Sealed, sealer
from .security import (
    INTERNAL_INTERFACE,
    OPERATOR_INTERFACES,
    AuthorizationError,
    Capability,
    Principal,
    internal_principal,
    is_interactive,
)
from .titled import Titled
from .workflow_contracts import ActionLink
lazy from . import agent_access, capabilities, resources, roles, sequences
lazy from .action_links import command_action, held_back
lazy from .approval_review import asked, ends, work
lazy from .automation_verdict import held_words
lazy from .capabilities import execute_approved, validate_command
lazy from .command_targets import item_name
lazy from .held_answer import ApprovalWithdrawn
lazy from .instances import file_in, filed_in
lazy from .integration_specs import capability_fields
lazy from .labels import dotted
lazy from .resource_refusals import UnsupportedResourceOperation
lazy from .resources import InvalidResourceInput
lazy from .role_choices import Role
lazy from .ui import counted, ended

if TYPE_CHECKING:
    from .integration_specs import CapabilitySpec
    from .sequences import Flow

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


class Settled(ApprovalError):
    """A refusal that first marked the request lapsed or stale (``_settle``).

    A posted decision runs inside its retry key's transaction, which a raise
    rolls back, mark and audit row with it; ``answered`` returns it instead.
    """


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
    spec, payload: dict[str, Any], command: Any, target: Any, *, principal: Principal, filed: Iterable[Flow] = ()
) -> HeldCall | RefusalEnvelope | None:
    """Hold this call for a person, or return nothing if it needs no holding.

    The one call site is the capability runner, immediately after authority and
    payload validation and before the handler. In that order on purpose: a
    caller that may not do this at all is told so, and a malformed request is
    still malformed, rather than either becoming a decision for somebody to read.
    What it is about is read from ``command``; ``payload`` is kept to replay.
    It is filed under each instance of ``filed`` as it is held, never later.
    """

    # Every non-interactive adapter runs a capability through the one runner,
    # so this check covers each one and a new adapter cannot bypass it. The
    # operator's own signed-in surfaces are the consent this waits for.
    if is_interactive(principal):
        return None
    subject = approval_subject(spec, command, target)
    if subject is None:
        raise UnreadableSubject(
            "This change needs approval, but HQ could not read what it would change. Check the target and ask again."
        )
    digest = fingerprint(spec.name, target, payload, subject.baseline)
    existing = _asked_already(spec.name, target, digest, principal)
    if existing is not None:
        # The same ask, again, from the same caller. Answered with the request
        # that is already waiting, so a caller that retries learns nothing new
        # and creates nothing new.
        return _awaiting(existing, repeated=True)
    # A call its command would refuse now is refused now, as its handler
    # would refuse it, rather than held for an Approve that could not run.
    named = capabilities.named_by(spec, command, target)
    if (refused := capabilities.declared_refusal(spec, named, principal)) is not None:
        return cast(RefusalEnvelope, refused.answer())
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
    reason = str(getattr(command, "reason", ""))[:300]
    # The request alone: no declaration and no operation row, so there is
    # nothing for the controller to claim and no filter has to exclude it.
    held = ApprovalRequest(
        capability=spec.name,
        target="" if target is None else str(target),
        payload=payload,
        resource_kind=subject.kind,
        resource_key=subject.resource_key,
        baseline=subject.baseline,
        content_fingerprint=digest,
        requested_actor=principal.actor,
        requested_interface=principal.interface,
        requested_device=principal.device,
        requested_person_key=principal.person_key,
        reason=reason,
        expires_at=timezone.now() + _window(),
    )
    with own_operation(held, operation=REQUEST, principal=principal):
        # The audit says it as the card does.
        say_on_save(held, str(asked(held, who=bound_who())))
        try:
            with transaction.atomic():
                held.save(force_insert=True)
                file_in(held, filed)
        except IntegrityError:
            # The same caller's identical ask, written between the read above
            # and this one: answered as the repeat it is.
            existing = _asked_already(spec.name, target, digest, principal)
            if existing is None:
                raise
            return _awaiting(existing, repeated=True)
    return _awaiting(held, repeated=False)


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
        requested_actor=principal.actor,
        requested_interface=principal.interface,
        requested_person_key=principal.person_key,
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
            "This change waits for approval in HQ. Nothing is written or queued "
            "until an operator approves it, which a token cannot. Report the "
            f"request id to your user, and read `{HELD}` by that id for how it stands."
            + (f" {ending} ends this request." if ending else "")
        ),
        "repeated": repeated,
        "approval": serialize_approval(held),
    }


def own_held_request(approval_id: str, *, principal: Principal) -> ApprovalRequest | None:
    """The held request ``principal`` itself asked for, by its id, or None.

    None as much for another caller's request as for an id nothing holds, so
    a caller learns nothing of a request that is not its own.
    """

    try:
        return ApprovalRequest.objects.filter(
            pk=approval_id,
            requested_actor=principal.actor,
            requested_interface=principal.interface,
            requested_person_key=principal.person_key,
        ).first()
    except ValueError, DjangoValidationError:
        return None


# How a request that ran nothing ended, as the refusal its caller is answered with.
_UNAPPLIED = {
    ApprovalRequest.State.EXPIRED: (
        Code.EXPIRED,
        "This request expired before it was decided, so nothing was written. Ask again if you still need the change.",
    ),
    ApprovalRequest.State.STALE: (
        Code.STALE,
        (
            "This request's target changed after you asked, so nothing was written. "
            "Ask again if you still need the change."
        ),
    ),
    ApprovalRequest.State.WITHDRAWN: (Code.WITHDRAWN, "You withdrew this request, so nothing was written."),
}


def outcome(held: ApprovalRequest) -> dict[str, Any] | None:
    """What the held call answers once it is settled, or None while a person may still decide it.

    Approved, it is what the call answered when it ran. Any other end is a
    refusal in the shape a capability refuses in, so the caller reads it as
    it would the call refused outright: rejected, with the operator's note, or
    lapsed or overtaken with nothing written.
    """

    state = held.state
    if APPROVAL_LAPSE.holds(held, timezone.now()):
        state = ApprovalRequest.State.EXPIRED
    if state == ApprovalRequest.State.PENDING and ended_under(held):
        state = ApprovalRequest.State.STALE
    if state == ApprovalRequest.State.PENDING:
        return None
    if state == ApprovalRequest.State.APPROVED:
        return held.result
    if state == ApprovalRequest.State.REJECTED:
        note = held.decision_note.strip()
        said = f"An operator rejected this change in HQ: {note}" if note else "An operator rejected this change in HQ."
        return refuse(Code.OPERATOR_REJECTED, said)
    code, said = _UNAPPLIED[state]
    return refuse(code, said)


def lapse_expired() -> int:
    """Mark every request past its expiry lapsed, and every one whose
    workflow instance ended stale, and say how many moved.

    For the hourly sweep: an expired request is already out of ``pending`` and
    refused by ``approve``, so this makes the record say what is already true.
    """

    principal = internal_principal("approvals")
    lapsed = 0
    for approval_id in ApprovalRequest.objects.filter(APPROVAL_LAPSE.q(timezone.now())).values_list("pk", flat=True):
        # One at a time, so each lapse is audited as part of its request.
        with transaction.atomic():
            held = (
                ApprovalRequest.objects.select_for_update()
                .filter(APPROVAL_LAPSE.q(timezone.now()), pk=approval_id)
                .first()
            )
            if held is not None:
                # HQ's own lapse of the request, whoever runs the sweep.
                _settle(
                    held,
                    ApprovalRequest.State.EXPIRED,
                    _LAPSED_NOTE,
                    operation=LAPSE,
                    principal=principal,
                )
                lapsed += 1
    # And every request whose workflow instance ended, as stale: nothing waits on it.
    for held in ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING).prefetch_related("filings"):
        if ended_under(held):
            _settle(held, ApprovalRequest.State.STALE, ENDED_NOTE, operation=OVERTAKE, principal=principal)
            lapsed += 1
    return lapsed


def reads_every_hold(principal: Principal) -> bool:
    """Whether ``principal`` reads every held request, rather than only its own.

    A person decides them, and HQ composes the person's queue, so both read
    them all. Any other caller is a credential, which reads only what it asked
    for: another caller's requests, and who made them, are not its business.
    An allowlist, so an interface added later reads only its own.
    """

    return principal.interface in OPERATOR_INTERFACES or principal.interface == INTERNAL_INTERFACE


def pending(*, principal: Principal, limit: int | None = 50, capability: str = "") -> tuple[ApprovalRequest, ...]:
    """Every request still waiting for a person that ``principal`` may read,
    oldest first: only those of ``capability``, when one is named.

    A read: one past its expiry is left out whether or not the sweep has
    marked it lapsed (``lapse_expired``), so it is never offered for a
    decision ``approve`` would refuse.
    """

    waiting = ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING)
    if capability:
        waiting = waiting.filter(capability=capability)
    if not reads_every_hold(principal):
        waiting = waiting.filter(
            requested_actor=principal.actor,
            requested_interface=principal.interface,
            requested_person_key=principal.person_key,
        )
    # The answer changes as the first of them expires.
    live = waiting.exclude(APPROVAL_LAPSE.q(as_of(APPROVAL_LAPSE, waiting))).order_by("created_at")
    # One whose workflow instance ended is stale, settled so by the sweep that lapses requests.
    found = [held for held in live.prefetch_related("filings") if not ended_under(held)]
    return tuple(found[:limit])


def _settle(held: ApprovalRequest, state: str, note: str, *, operation: str, principal: Principal) -> None:
    """Record an outcome nobody chose, in a savepoint of its own.

    The two callers below go on to raise ``Settled``, which must not leave the
    caller's transaction raised: rolled back, the mark the refusal explains is
    gone and the request is found still pending, offering the next reader a
    decision that cannot be taken.
    """

    with own_operation(held, operation=operation, principal=principal), transaction.atomic():
        _record(held, state, decision_note=note)


def _refuse_decided(row: ApprovalRequest) -> None:
    if row.state != ApprovalRequest.State.PENDING:
        raise _decided(row)


def _decided(row: ApprovalRequest) -> ApprovalError:
    return ApprovalError(f"That request is already {row.get_state_display().lower()}, so nothing was written.")


def _lock_pending(held: ApprovalRequest) -> ApprovalRequest:
    """Re-read a request under a lock, inside the caller's transaction, and refuse one already decided."""

    locked = ApprovalRequest.objects.select_for_update().get(pk=held.pk)
    _refuse_decided(locked)
    return locked


def _record(row: ApprovalRequest, state: str, **fields: Any) -> None:
    """Write a decision: its state, when, and the fields it sets. Who took it
    is its audit row's (``approval_review.review``)."""

    row.state = state
    row.decided_at = timezone.now()
    for name, value in fields.items():
        setattr(row, name, value)
    row.save(update_fields=("state", "decided_at", *fields, "updated_at"))


def _decidable(approval_id: str, principal: Principal) -> ApprovalRequest:
    try:
        held = ApprovalRequest.objects.get(pk=approval_id)
    except (ApprovalRequest.DoesNotExist, ValueError) as exc:
        raise ApprovalError("That approval request was not found.") from exc
    _refuse_decided(held)
    if APPROVAL_LAPSE.holds(held, timezone.now()):
        _settle(held, ApprovalRequest.State.EXPIRED, _LAPSED_NOTE, operation=LAPSE, principal=principal)
        raise Settled("That request expired before it was decided, so nothing was written.")
    return held


REQUEST = Titled("approval.request", "Asked for a change an operator approves")
APPROVE = "approval.approve"
REJECT = "approval.reject"
WITHDRAW = "approval.withdraw"
LAPSE = Titled("approval.lapse", "Approval request expired")
# What a caller is told of a request that is not its own, the same as of none at all.
NOT_YOURS: Final = "You have no request with that id."
_LAPSED_NOTE = "It expired without an answer."
# Each decision a person takes on a held request, by its command.
DECISIONS: Final = (APPROVE, REJECT)
# Why a request whose subject moved since it was asked is not approved: where
# its Approve would be, and what its press answers.
MOVED: Final = "This changed after the agent asked. Ask the agent to request it again."
# HQ settling a request whose step's work started by another route, or whose workflow instance ended.
OVERTAKE = Titled("approval.overtake", "Approval request overtaken")
ENDED_NOTE: Final = "The workflow it asked in ended without it."


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why one reader may not take one decision: what a page says where its
    button would be, and what the decision raises: ``error``, or, for a reader
    short of what it takes, ``Principal.require``'s own refusal of ``needs``."""

    words: str  # ``Linked`` where they name a page, such as the run in the way.
    error: Exception | None = None
    needs: tuple[Capability | str, ...] = ()
    # Whether it is the request's own state now (a run in its way, its
    # subject moved, its asker stopped), so its press is drawn refused,
    # saying why; any other is the reader's own, and leaves the press out.
    now: bool = False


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
    Whether each asker is stopped is one query for all of ``rows``.
    """

    rows = tuple(rows)
    stopped = _stopped_askers(principal, rows)
    return {
        row.pk: {decision: _refusal(principal, row, decision, stopped=row.pk in stopped) for decision in DECISIONS}
        for row in rows
    }


def require_decidable(principal: Principal, held: ApprovalRequest, decision: str) -> None:
    """Raise what the rule refuses ``principal`` for ``decision`` on ``held``."""

    refused = refusals(principal, (held,))[held.pk][decision]
    if refused is None:
        return
    if refused.error is not None:
        raise refused.error
    principal.require(*refused.needs)


def offers(principal: Principal, rows: Iterable[ApprovalRequest]) -> dict[Any, Offer]:
    """What each of ``rows`` offers ``principal``, by its id: the only place a
    decision's button is made, and only for a decision the rule allows.

    An Approve its press could not apply now (``_unappliable``) is drawn refused,
    saying why. The press keeps its own checks (``_apply``), so a read writes
    nothing, and this is measured only where the rule would offer Approve.
    """

    rows = tuple(rows)
    asked = {row.pk: row for row in rows}
    offered = {}
    for pk, refused in refusals(principal, rows).items():
        if refused[APPROVE] is None and (unappliable := _unappliable(asked[pk], principal)) is not None:
            refused = {**refused, APPROVE: unappliable}
        actions = tuple(_decision_link(pk, each, why) for each, why in refused.items() if why is None or why.now)
        withheld = next((why.words for why in refused.values() if why and not why.now), "")
        offered[pk] = Offer(actions, withheld)
    return offered


def _unappliable(held: ApprovalRequest, principal: Principal) -> Refusal | None:
    """Why ``principal`` approving ``held`` now could not apply it, or None:
    its subject moved since it was asked, so its press would settle it stale,
    as a call that no longer validates or measures (a machine gone) does; or
    something its command would refuse its asker now (``refused_when``),
    saying why: a run in its way named and linked until it ends."""

    spec = capabilities.capability_spec(held.capability)
    try:
        command = validate_command(spec, held.payload, held.target or None)
        if moved(held, spec, command):
            return Refusal(MOVED, now=True)
        named = capabilities.named_by(spec, command, held.target or None)
        refused = capabilities.declared_refusal(spec, named, _acting(held, principal))
    except HostRefusal, PydanticValidationError:
        return Refusal(MOVED, now=True)
    if refused is None:
        return None
    holding = held_words(refused.details)
    return Refusal(Linked(holding.waits, holding.href) if holding is not None else refused.said, now=True)


def _decision_link(approval_id: Any, decision: str, refused: Refusal | None = None) -> ActionLink:
    link = command_action(
        decision,
        decision,
        target={"approval_id": str(approval_id)},
        recommended=decision == APPROVE,
    )
    return link if refused is None else held_back(link, refused.words)


def _stopped_askers(principal: Principal, rows: tuple[ApprovalRequest, ...]) -> frozenset[Any]:
    """Which of ``rows`` an asker the brakes hold now asked for. Read only for
    a reader who could approve anything, so a viewer's queue costs nothing."""

    if not rows or not is_interactive(principal) or not principal.permits(Capability.DECIDE_APPROVALS):
        return frozenset()
    return frozenset(
        ApprovalRequest.objects.filter(agent_access.held_askers(), pk__in=[row.pk for row in rows]).values_list(
            "pk", flat=True
        )
    )


def _refusal(principal: Principal, held: ApprovalRequest, decision: str, *, stopped: bool) -> Refusal | None:
    """Why ``principal`` may not take ``decision`` on ``held``, or None.

    Only a person, and not the caller that asked. The interface is the test,
    never a capability: a capability to approve would be one more thing the
    requesting token could be granted, and the gate would be back where it
    started.
    """

    if held.state != ApprovalRequest.State.PENDING:
        return _said(_decided(held))
    # A pending request lapses at its expiry (``APPROVAL_LAPSE``).
    if reached(held.expires_at):
        return _said(ApprovalError("That request expired before it was decided."))
    need = [*capabilities.capability_spec(decision).required_capabilities]
    if decision == APPROVE:
        spec = capabilities.capability_spec(held.capability)
        if spec is None:
            return _said(ApprovalError("HQ can no longer do what this request asks."))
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
            return Refusal("Sign in again so this device carries what deciding this takes.", needs=tuple(need))
        return Refusal(_deciders(need), needs=tuple(need))
    # Pausing agents or blocking one stops what it already asked for, not
    # only what it asks next; rejecting it still answers it.
    if decision == APPROVE and stopped:
        stops = ApprovalError(
            "The agent that asked for this is paused or blocked. Resume or allow it to approve this, or reject it."
        )
        return Refusal(str(stops), stops, now=True)
    return None


def _said(error: Exception) -> Refusal:
    return Refusal(str(error), error)


def _deciders(need: list[Capability | str]) -> str:
    """Who may take a decision a reader's role does not let them: the roles that grant it."""

    named = [Role(role).label.lower() for role in Role.values if roles.grants(role).issuperset(need)]
    if not named:
        return "No role can decide this."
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


def approve(command: ApproveCommand, *, principal: Principal) -> ApprovalApplied:
    """Agree to a held change and run exactly the call that was held.

    The replay runs under a principal that names whoever asked and who allowed
    it, so the audit trail keeps saying that a token asked and a person agreed.
    Not one transaction end to end: a lapsed or superseded mark is written
    before the refusal (``Settled``), and only the application is atomic.
    """

    held = _decidable(command.approval_id, principal)
    with own_operation(held, operation=APPROVE, principal=principal):
        return _apply(held, principal)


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
    workflow instances it was filed under as it was asked."""

    spec: CapabilitySpec
    command: Any
    target: str | int | None
    acting: Principal
    sent: frozenset[str]
    filed: tuple[Flow, ...] = ()


_seal, approval = sealer(Approved, Approval)


def _acting(held: ApprovalRequest, principal: Principal) -> Principal:
    """Who ``held`` runs as once ``principal`` approves it: its asker, approved by them."""

    return Principal(
        held.requested_actor,
        held.requested_interface,
        principal.capabilities,
        approved_by=principal.actor,
        approval=str(held.id),
        person_key=held.requested_person_key,
        device=held.requested_device,
    )


def _apply(held: ApprovalRequest, principal: Principal) -> ApprovalApplied:
    require_decidable(principal, held, APPROVE)
    spec = capabilities.capability_spec(held.capability)
    command = validate_command(spec, held.payload, held.target or None)
    if moved(held, spec, command):
        _settle(
            held,
            ApprovalRequest.State.STALE,
            "Its target changed after it was requested.",
            operation=APPROVE,
            principal=principal,
        )
        raise Settled(MOVED)
    acting = _acting(held, principal)
    with transaction.atomic():
        # Re-read under a lock. Two people can have this page open, and an
        # approval applied twice is the change made twice, which for a queued
        # operation is caught by its idempotency key and for a declaration is not.
        locked = _lock_pending(held)
        # The one binding that runs as someone other than whoever started the
        # operation: the approver agreed, and the change is the requester's.
        with own_operation(held, operation=spec.name, principal=acting):
            result = execute_approved(
                _seal(Approval(spec, command, locked.target or None, acting, frozenset(held.payload), filed_of(held)))
            )
        _record(locked, ApprovalRequest.State.APPROVED, result=result)
    # Work it queued is said as it stands now, the word its card draws.
    queued = work(locked)
    said = ended(f"Approved. {queued[1].label}") if queued is not None else "Approved and applied."
    return {"ok": True, "approved": str(locked.id), "result": result, "message": said}


def answered[**P, R](decide: Callable[P, R]) -> Callable[P, R | dict[str, Any]]:
    """``decide`` as its capability runs: a ``Settled`` refusal is answered, so
    the transaction it ran in commits the mark."""

    @wraps(decide)
    def run(*args: P.args, **kwargs: P.kwargs) -> R | dict[str, Any]:
        try:
            return decide(*args, **kwargs)
        except Settled as settled:
            return refusal_of(settled).answer()

    return run


@dataclass(frozen=True, slots=True)
class WithdrawCommand:
    """The held request to take back, which you asked for."""

    approval_id: Annotated[
        str, Describe(api="The held request to withdraw. The `approval.id` its held answer carried.")
    ]


def withdraw(command: WithdrawCommand, *, principal: Principal) -> ApprovalWithdrawn:
    """Take back a held request its asker no longer wants, before anybody decides it.

    Only the caller that asked may: another caller's request reads as one
    nothing holds (``own_held_request``). Withdrawn, it applies nothing, no person is
    asked to decide it, and it no longer counts against its asker's
    ``MAX_PENDING_PER_ACTOR``.
    """

    held = own_held_request(command.approval_id, principal=principal)
    if held is None:
        raise RecordNotFound(NOT_YOURS)
    held = _decidable(str(held.pk), principal)
    with own_operation(held, operation=WITHDRAW, principal=principal), transaction.atomic():
        locked = _lock_pending(held)
        _record(locked, ApprovalRequest.State.WITHDRAWN)
    return {"ok": True, "withdrawn": str(locked.id)}


def reject(command: RejectCommand, *, principal: Principal) -> ApprovalRejected:
    """Refuse a held change, so the caller's request has an answer either way."""

    held = _decidable(command.approval_id, principal)
    require_decidable(principal, held, REJECT)
    with own_operation(held, operation=REJECT, principal=principal), transaction.atomic():
        locked = _lock_pending(held)
        _record(locked, ApprovalRequest.State.REJECTED, decision_note=command.note.strip()[:300])
    return {"ok": True, "rejected": str(locked.id), "message": "Rejected. Nothing was applied."}


def for_audit_event(event) -> ApprovalRequest | None:
    """The request an audit row is about, if it is about one."""

    if event.object_type != AUDIT_LABEL or not event.object_id:
        return None
    try:
        return ApprovalRequest.objects.filter(pk=event.object_id).first()
    except ValueError, DjangoValidationError:
        return None


def entry_event(approval_id) -> Any:
    """The audit row that records this request being made."""

    return (
        AuditLog.objects.filter(
            object_type=AUDIT_LABEL,
            object_id=str(approval_id),
            action=AuditLog.Action.CREATED,
        )
        .order_by("id")
        .first()
    )


def awaiting_ids() -> tuple[str, ...]:
    """pending(), as audit object ids."""

    return tuple(str(held.pk) for held in pending(principal=internal_principal("approvals"), limit=None))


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


def approval_subject(spec, command: Any, target: Any) -> ApprovalSubject | None:
    """What a held call is about, and its baseline. Shared by hold and approve,
    whose fingerprints must match. None for a read or a missing target.
    """

    # Reads never wait for anybody: an effect added later is held unless it says it changes nothing.
    if not spec.effect.changes:
        return None
    if (measured := subject_by(spec)) is not None:
        return measured(command, target)
    if spec.subject_resource == DECLARATIONS:
        return _declaration_subject(command, target)
    return _record_subject(spec, target)


def overtake(capability: str, filed: Iterable[sequences.Flow], result: Mapping[str, Any], *, by: Principal) -> None:
    """Settle stale every other request held for ``capability`` in a
    workflow instance of ``filed``, now that a call of it ran there (a
    person's own press, or another request approved, ``by``): what each asks
    is under way without it, so nobody is asked to decide it. Its note names
    the work that overtook it, and its asker hears ``stale``."""

    instances = [(flow.sequence, key) for flow in filed for key in flow.keys]
    if not instances or not result.get("ok", True):
        return
    overtaken = (
        ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING, capability=capability)
        .filter(
            filings__sequence__in={name for name, _key in instances}, filings__key__in={key for _name, key in instances}
        )
        .exclude(pk__in=[by.approval] if by.approval else [])
        .distinct()
    )
    work = (result.get("operation") or {}).get("url") or ""
    note = ended(dotted("Its step's work started without it", work))
    for held in overtaken:
        if set(held.filings.values_list("sequence", "key")) & set(instances):
            _settle(
                held, ApprovalRequest.State.STALE, note, operation=OVERTAKE, principal=internal_principal("approvals")
            )


def moved(held: ApprovalRequest, spec, command: Any) -> bool:
    """Whether what ``held`` acts on no longer measures as it did when it was
    asked, so approving it would apply something other than its card shows:
    the press settles it stale (``_apply``), and no page offers its
    approval (``offers``)."""

    target = held.target or None
    current = approval_subject(spec, command, target)
    baseline = current.baseline if current is not None else {}
    return fingerprint(held.capability, target, held.payload, baseline) != held.content_fingerprint or ended_under(held)


def ended_under(held: ApprovalRequest) -> bool:
    """Whether a workflow instance ``held`` was filed in, as the press of a
    step of it, has ended with its subject, or no longer needs what it asks
    (``SequenceSpec.needs``), so nothing waits on it: it is stale, left out
    wherever requests are listed, judged moved by its Approve and its
    approval, and settled so by ``lapse_expired``."""

    for filed in held.filings.all():
        spec = sequences.named(filed.sequence)
        if spec is None or not spec.presses(held.capability):
            continue
        found = spec.subject_of(filed.key)
        if found is None or (spec.needs is not None and not spec.needs(found[1])):
            return True
    return False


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


def filed_of(held: ApprovalRequest) -> tuple[Flow, ...]:
    """The workflow instances ``held`` was filed under as it was asked."""

    return tuple(sequences.Flow(name, (key,)) for name, key in held.filings.values_list("sequence", "key"))


def leads(approval_id: str) -> str:
    """Where the approved request ``approval_id`` leads a person who approved
    it: the page of the workflow instance it is filed in, as the work it queued
    moves it (``SequenceSpec.page``); "" where it queued nothing or is filed in
    none, which leaves them on the request's own page."""

    held = ApprovalRequest.objects.filter(pk=approval_id).first()
    if held is None or held.queued is None or (name := filed_in(held)) is None:
        return ""
    workflow, _, key = name.partition(":")
    spec = sequences.named(workflow)
    found = spec.subject_of(key) if spec is not None else None
    return spec.page(found[0]).url if spec is not None and found is not None else ""
