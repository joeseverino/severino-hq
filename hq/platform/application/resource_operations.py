"""Operations queued against a declared resource.

Reconcile, lifecycle, removal, route approval, reach and certificate renewal:
each is checked against the provider's policy, queued atomically and audited
before the controller runs it.
"""

import logging
import secrets
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Annotated, Any, Final, Literal, TypedDict, cast

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from pydantic import Field

from hq.domains.control_plane.desired_state import advance_dependents
from hq.domains.control_plane.models import (
    TAKES_ITS_TURN,
    UNENDED,
    Applied,
    ManagedResource,
    OperationHost,
    OperationLease,
    OperationRequest,
)
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.core.audit import Outcome, work_ended
from hq.platform.core.facets import Failure
lazy from hq.platform.core.attribution import own_operation

from . import askers
from .adoption import Live, found_live, keep_out_declaration, keeping, live_read
from .answer_fields import CallMessage
from .answers.managed import ConditionPart, ManagedResourceItem, OperationReason
from .approval_subjects import Change, Declaration
from .asks import Asked, AskedAnswer, Standing
from .cadence import ask, swept
from .checks import require
from .command_fields import Describe, stored_in
from .conditions import holding, problem_in
from .infrastructure import (
    ManagedResourceCommand,
    release_anchor,
    save_adopted,
    save_managed_resource,
    suggest_key,
)
from .json_schemas import MESSAGE
from .record_errors import HostRefusal, PolicyError
from .records.saves import Created, held
from .run_outcome import HEARD_LATE, OUTCOME, REPORT_AWAITED, Ending, ended_as
from .run_reads import OperationItem, work_item
from .security import CONTROLLER_INTERFACE, Principal
from .ui import counted, ended
lazy from .approvals import baseline_of
lazy from .automation_runs import playing, read_moved
lazy from .automation_sources import scan_ended
lazy from .capabilities import Consent, Consented, capability_words, consent
lazy from .doors import is_hq
lazy from .effects import Effect
lazy from .entity_links import record_name
lazy from .history import Acts, asked_by, asking, who_did_each
lazy from .host_recap import recapped
lazy from .instance_rows import FELL, REFUSED, close_ended, go_on, reopen
lazy from .instances import file_in, flow_of
lazy from .integration_specs import requested
lazy from .inventory import read_after, record_identity
lazy from .labels import dotted
lazy from .linked_accounts import account_ended
lazy from .projection import read_once, shared_until_written
lazy from .record_needs import LIFECYCLE_VERBS, acting, forgotten
lazy from .run_evidence import CHECK, RUN_EVENTS, STATED, RunEvidence, run_said
lazy from .sequence_steps import Flow
lazy from .sequences import after, own_flow
lazy from .work_runs import WorkRun, run_rows, run_url, shown_result, standing_of

logger = logging.getLogger("severino.operations")

# What a step says where an error of HQ's own kept what follows it from starting.
BROKE = "HQ failed to start this. See Errors."

type AskReason = Annotated[str, Describe(api="Why it is done, kept with the operation it queues.")]


@stored_in(OperationRequest)
@dataclass(frozen=True, slots=True)
class OperationCommand:
    reason: Annotated[AskReason, Field(title="Reason")] = ""


# The reconcile a save queues, which every answer built on a save carries.
type Applying = Annotated[
    OperationItem | None, Describe("The operation queued to apply the change at once; null where none was.")
]


class ResourceSaved(TypedDict):
    """A managed record as saved, and the reconcile queued to apply it."""

    ok: Literal[True]
    created: Created
    resource: ManagedResourceItem
    applying: Applying
    message: CallMessage


type Queued = Annotated[bool, Describe("Whether this call queued it; false when the same one was already waiting.")]


class OperationAsked(AskedAnswer):
    """An operation asked of a worker, as every ask answers: how it stands,
    and the operation, and whether this call queued it."""

    queued: Queued
    operation: OperationItem


class RunAsked(OperationAsked):
    """A playbook's run as asking for it or cancelling it answers: the run
    that `runs` reads by its `operation.id`."""


def operation_asked(
    operation: OperationRequest,
    *,
    queued: bool,
    message: str = "",
    standing: Standing | None = None,
    run: WorkRun | None = None,
) -> OperationAsked:
    """What asking for ``operation`` answers: how it stands as a list of work
    says it (``work_runs.standing_of``) unless the caller words it, read from
    ``run`` where the caller read it."""

    run = run or run_rows((operation,))[0]
    asked = Asked(standing or standing_of(run), message).answer()
    return {**asked, "queued": queued, "operation": serialize_operation(operation, run)}


class DeclarationForgotten(TypedDict):
    """A record HQ stopped managing, left as it is at its provider."""

    ok: Literal[True]
    queued: Annotated[
        Literal[False], Describe("That nothing was queued, since the service holding it is left as it is.")
    ]
    forgotten: Annotated[str, Describe("The key of the record HQ stopped managing.")]
    released: Annotated[list[str], Describe("The keys of the records inside it that HQ stopped managing too.")]
    reason: OperationReason
    message: CallMessage


class ObservedAccepted(ResourceSaved):
    """The record as saved from what its provider holds, and why that was asked."""

    reason: OperationReason


def serialize_operation(operation: OperationRequest, run: WorkRun | None = None) -> OperationItem:
    """``operation`` as every answer says it: its row of work (``work_runs.run_rows``),
    which ``run`` is where a caller read it, and what only an operation has."""

    run = run or run_rows((operation,))[0]
    result = operation.result or {}
    return {
        **work_item(run),
        "url": run_url(run.id),
        "action": operation.action,
        "reason": operation.reason,
        "requested_actor": run.by.actor,
        "requested_interface": run.by.interface,
        # A condition the controller reported is the part's shape.
        "condition": cast(ConditionPart | None, next(iter(holding(result.get("conditions"))), None)),
        # Its tasks and readings are the row's own ``events`` and ``stated``.
        "result": {key: said for key, said in shown_result(result).items() if key not in (RUN_EVENTS, STATED)},
    }


# How many past operations are read to find the ones that changed something,
# and how many of those a record's history shows.
HISTORY_WINDOW = 200
HISTORY_ROWS = 20


def changes(operations: QuerySet[OperationRequest], limit: int) -> list[OperationRequest]:
    """The operations worth a row of history, from the latest ``HISTORY_WINDOW``
    of ``operations`` newest first, as ``work_runs.run_rows`` reads them.

    A check that runs every minute is one row until its answer changes.
    """

    # An automatic run that ended exactly as the run before it on the same
    # record (same state, same sentence, same conditions) repeats what is
    # already listed, so it is left out. Anything a person or an agent asked
    # for, anything unfinished and anything that failed is always listed.
    def signature(operation: OperationRequest) -> tuple[Any, ...]:
        result = operation.result or {}
        return (
            operation.state,
            result.get("message", ""),
            tuple(
                (item.get("type"), item.get("reason"), item.get("message"))
                for item in holding(result.get("conditions"))
            ),
        )

    last: dict[tuple[Any, str], tuple[Any, ...]] = {}
    kept: list[OperationRequest] = []
    for operation in reversed(list(operations.select_related("resource", "instance")[:HISTORY_WINDOW])):
        key = (operation.resource_id, operation.action)
        said = signature(operation)
        repeats = (
            operation.requested_interface == CONTROLLER_INTERFACE
            and operation.state == OperationRequest.State.SUCCEEDED
            and last.get(key) == said
        )
        last[key] = said
        if not repeats:
            kept.append(operation)
    kept.reverse()
    return kept[:limit]


def history_runs(resource: ManagedResource, *beside: Acts) -> list[tuple[WorkRun, OperationRequest]]:
    """One record's history, each operation that changed something newest
    first with its run, read once for the request that asks: who asked for
    each is read in the one query with who did ``beside``'s acts."""

    def load() -> list[tuple[WorkRun, OperationRequest]]:
        found = changes(resource.operations.all(), HISTORY_ROWS)
        who_did_each(asking(OperationRequest, found), *beside)
        return list(zip(run_rows(found), found, strict=True))

    return read_once(f"resource_operations.history:{resource.pk}", load)


def resource_history(resource: ManagedResource, *beside: Acts) -> list[OperationItem]:
    """One record's history as every answer says it (``history_runs``)."""

    return [serialize_operation(operation, run) for run, operation in history_runs(resource, *beside)]


# The key of a reconcile's input holding the copy of a declaration an apply by
# hand may only replace.
REPLACES = "replaces"


@MESSAGE
class RoutesInput(TypedDict):
    """What a claimed approval of a tailnet device's routes binds to, as it was asked for."""

    routes: list[str]
    """The routes to approve, beside those approved already, and no other."""


type Prepared = tuple[ManagedResource, dict[str, Any]]
# An ask to queue: its record (None before it is known), its action, and the
# key it is queued once for.
type Ask = tuple[ManagedResource | None, str, str]


def answering(asks: Iterable[Ask]) -> dict[str, OperationRequest]:
    """The operation each ask to queue is answered with instead of a new one,
    by its key: the one queued for its key, else one of its action that waits
    on its record and still answers an ask for the record as it stands
    (``_answers``). One query for any number, so a caller asking what it
    would queue (``controller.schedules``) asks what ``enqueue`` does."""

    asked = list(asks)
    match = Q(idempotency_key__in=[key for _resource, _action, key in asked])
    for resource, action, _key in asked:
        if resource is not None:
            match |= Q(resource=resource, action=action, state__in=UNENDED)
    found = list(OperationRequest.objects.filter(match)) if asked else []
    once = {operation.idempotency_key: operation for operation in found}
    waits = {(operation.resource_id, operation.action): operation for operation in found if operation.state in UNENDED}
    return {
        key: answer for resource, action, key in asked if (answer := once.get(key) or _answers(waits, resource, action))
    }


def _answers(
    waits: dict[tuple[Any, str], OperationRequest], resource: ManagedResource | None, action: str
) -> OperationRequest | None:
    """The work of ``action`` waiting on ``resource`` where it answers an ask
    for the record as it stands: work under way does, since nothing runs
    beside it, and queued work does while what it applies leaves the
    record's last change applied."""

    if resource is None:
        return None
    waiting = waits.get((resource.pk, action))
    if waiting is None or waiting.state == OperationRequest.State.CLAIMED:
        return waiting
    return None if resource.applied_at(waiting.input.get("generation")) is Applied.BEHIND else waiting


@transaction.atomic
def enqueue(
    action: str,
    prepare: Callable[[], Prepared],
    *,
    once: str = "",
    flow: Flow | None = None,
    filed: bool = True,
) -> tuple[OperationRequest, bool]:
    """The one way an operation enters the queue: once per record and action
    while one waits that answers it (``answering``), a playbook's run beside its
    others (``_run_waiting``), and once for ``once``, a step of ``flow`` unless
    not ``filed``: work the step that queued it says. Returns it and whether this call queued it.

    ``once`` is what HQ's own work is queued once for, answered before
    ``prepare`` checks anything. A caller's retry key is the capability
    runner's, never the row's.
    """

    key = once or f"{action}:{secrets.token_urlsafe(18)}"
    if found := answering([(None, action, key)]).get(key):
        return found, False
    resource, fields = prepare()
    if action == OperationRequest.Action.RUN:
        waiting = _run_waiting(resource, fields, once, flow)
    else:
        waiting = answering([(resource, action, key)]).get(key)
        # Work asked with another input is another ask, never answered with this one's.
        if waiting is not None and _carried(waiting.input) != _carried(fields["input"]):
            waiting = None
        # A publish waits its turn behind the one before it, which may be HQ's own load of the server.
        if waiting is None and action not in TAKES_ITS_TURN:
            _supersede(resource.operations.filter(action=action))
    if waiting is not None:
        return waiting, False
    operation, created = OperationRequest.objects.get_or_create(
        idempotency_key=key, defaults={"resource": resource, "action": action, **fields}
    )
    if created and action == OperationRequest.Action.PUBLISH:
        OperationHost.objects.create(operation=operation, host=operation.input["server"])
    if created and filed:
        file_in(operation, flow)
    return operation, created


# A paused declaration can still be removed. The same actions survive
# switch-off in the queue and when a worker gives back its claim.
WHILE_OFF = (OperationRequest.Action.DELETE,)


def _switched_off(resource: ManagedResource, action: str) -> bool:
    return not resource.enabled and action not in WHILE_OFF


def switched_off(operation: OperationRequest) -> bool:
    """Whether ``operation`` may not run, since its record is off."""

    return operation.resource is not None and _switched_off(operation.resource, operation.action)


# How work its record's switch-off called off ends, waiting or claimed; its
# row names the record, and a run reads as cancelled for it.
_SWITCHED_OFF = "Disabled"
CALLED_OFF = {
    "ok": False,
    "message": _SWITCHED_OFF,
    "reason": "SwitchedOff",
    OUTCOME: ended_as(Ending.CANCELLED, message=_SWITCHED_OFF),
}


# Every route back to the queue relinquishes the entire claim, including
# the attempt id under which its worker can ask for the same lease again.
RELEASED = {"claimed_by": "", "claimed_at": None, "lease": None, "claim_attempt": ""}


def drop_leases(*let_go: int | None) -> None:
    """Delete each lease of ``let_go``, by its id, once no claim holds it."""

    OperationLease.objects.filter(pk__in=[each for each in let_go if each is not None]).delete()


def end(
    operation: OperationRequest,
    state: str,
    result: dict[str, Any],
    *,
    given_back: bool = False,
    lapsed: bool = False,
    replaced: bool = False,
) -> None:
    """End ``operation`` in ``state``: the one way an operation ends.

    It ended now, or when its lease ran out, where it ``lapsed``. Its ending row
    (``work_ended``), under the binding in force, says how, so its record is
    written past its audit signal. Then what a run may have moved is asked for
    (``read_moved``, ``scan_ended``), its workflow goes on (``follow``) and closes where this
    was its last step, and the next run is rung, none of which a failure of
    another, or of its own, takes the end back for (``_apart``). A claim
    ``given_back`` is let go whole, so the work reads as never started
    (``automation_runs.NEVER_STARTED``); one that ``lapsed`` keeps its claim's
    name, under which its worker's own report still ends it, as it really did.
    The record made only for it goes with it (``release_anchor``), but where the
    ask that ``replaced`` it is about to act on the same one.
    """

    now = timezone.now()
    ended_at = min(now, operation.lease.expires_at) if lapsed and operation.lease else now
    if operation.completed_at:
        reopen(operation)
        if now - operation.updated_at > REPORT_AWAITED:
            result = {**result, HEARD_LATE: True}
    outcome = result.get(OUTCOME) or {}
    cancelled = outcome.get("ending") == Ending.CANCELLED
    succeeded = state == OperationRequest.State.SUCCEEDED
    problem = succeeded and problem_in(result) is not None
    routine = (
        succeeded
        and is_hq(operation.requested_actor, operation.requested_interface)
        and result.get("changed") is False
        and not problem
    )
    fields = {
        "state": state,
        "result": result,
        "routine": routine,
        "completed_at": ended_at,
        "updated_at": now,
        **(RELEASED if given_back else {"lease": None}),
        **({} if lapsed else {"claim_attempt": ""}),
    }
    OperationRequest.objects.filter(pk=operation.pk).update(**fields)
    drop_leases(operation.lease_id)
    for name, value in fields.items():
        setattr(operation, name, value)
    if (title := playing(operation.title, operation)) != operation.title:
        operation.title = title
        OperationRequest.objects.filter(pk=operation.pk).update(title=title)
    word = operation.get_state_display()
    # That it was cancelled and why, else what a run did, else what the
    # controller said, else the state it ended in.
    if cancelled:
        message = str(dotted(word, outcome["message"]))
    else:
        evidence = RunEvidence(
            events=tuple(result.get(RUN_EVENTS) or ()),
            stated=recapped(operation),
            preview=(operation.input or {}).get(CHECK) is True,
            reads=operation.resource is not None and operation.resource.spec.get("effect") == Effect.READ,
        )
        message = (run_said(result, evidence) if outcome else str(result.get("message") or "")) or word
    failure = Failure(message=message[:400], kind=str(outcome.get("ending") or result.get("reason") or state))
    seconds = (ended_at - operation.claimed_at).total_seconds() if operation.claimed_at else None
    ok = succeeded or cancelled
    facets = () if ok else (failure,)
    ended = Outcome(message=message, seconds=seconds, ok=ok, problem=problem, routine=routine, facets=facets)
    work_ended(operation, ended)
    # One cancelled before any worker took it began no step to go on from.
    if operation.attempt_count or not cancelled:
        _apart(operation, read_moved, scan_ended, account_ended, follow)
    _apart(operation, close_ended, ring_next_run)
    if not replaced:
        release_anchor(operation)


def call_off(operation: OperationRequest) -> None:
    """End work its record's switch-off called off, waiting or claimed."""

    end(operation, OperationRequest.State.CANCELLED, CALLED_OFF, given_back=True)


def ring_next_run(ended: OperationRequest) -> None:
    """Ring whoever takes the work that waits as the run ``ended`` leaves its
    playbook and machines free: the host asks which profiles have work once a
    pass, so the pass under way starts no worker for one that another
    profile's run held."""

    if ended.action not in TAKES_ITS_TURN:
        return
    waiting = OperationRequest.objects.filter(action__in=TAKES_ITS_TURN, state=OperationRequest.State.QUEUED)
    for action in waiting.values_list("action", flat=True).distinct():
        ask(doorbell="automation" if action == OperationRequest.Action.RUN else "controller")


def requeue(operation: OperationRequest, result: dict[str, Any]) -> None:
    """Return work its worker could not perform, respecting a switch-off during
    the claim. That claim is no attempt, since its worker reported: only one
    that stopped reporting counts to the work's end (``claims.TRIES``)."""

    if switched_off(operation):
        call_off(operation)
        return
    fields = {
        **RELEASED,
        "state": OperationRequest.State.QUEUED,
        "result": result,
        "attempt_count": operation.attempt_count - 1,
    }
    lease = operation.lease_id
    for name, value in fields.items():
        setattr(operation, name, value)
    operation.save(update_fields=tuple(fields))
    drop_leases(lease)


def _supersede(asked: QuerySet[OperationRequest]) -> None:
    """End the work of ``asked`` still queued, whose place the ask being
    queued takes, row by row so each end is audited as the ask's."""

    said = {OUTCOME: ended_as(Ending.CANCELLED, message="Replaced by a newer run.")}
    for operation in asked.select_for_update().filter(state=OperationRequest.State.QUEUED):
        end(operation, OperationRequest.State.CANCELLED, said, replaced=True)


def _run_waiting(
    playbook: ManagedResource, fields: dict[str, Any], once: str, flow: Flow | None
) -> OperationRequest | None:
    """The queued run that answers its own asker asking for the same again as
    the same step (``flow``); None where the ask queues one. HQ's ask takes
    the place of the run HQ left waiting on the same machines in the same
    mode for the same workflow, or for none, since only the newest is of use
    to it. Nobody's ask ends a run somebody else asked for."""

    alike = [
        run
        for run in playbook.operations.select_related("instance").filter(
            action=OperationRequest.Action.RUN, state=OperationRequest.State.QUEUED
        )
        if _same(run.input, fields["input"], "hosts", "check")
    ]
    if is_hq(fields["requested_actor"], fields["requested_interface"]):
        workflow = flow.sequence if flow else ""
        own = [
            run.pk
            for run in alike
            if is_hq(run.requested_actor, run.requested_interface)
            and (run.instance.workflow if run.instance else "") == workflow
        ]
        _supersede(playbook.operations.filter(pk__in=own))
        return None
    if once:
        return None
    asker = Principal(
        fields["requested_actor"],
        fields["requested_interface"],
        frozenset(),
        person_key=fields["requested_person_key"],
    )
    return next(
        (
            run
            for run in alike
            if askers.asked_it(run, asker)
            and _same(run.input, fields["input"], "revision", "parameters")
            # One asked in no workflow is filed in an instance of its own.
            and flow_of(run) == (Flow(flow.sequence, flow.key) if flow else own_flow(run))
        ),
        None,
    )


def _carried(asked: dict[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in asked.items() if name not in ("generation", REPLACES)}


def _same(one: dict[str, Any], other: dict[str, Any], *names: str) -> bool:
    return all(one.get(name) == other.get(name) for name in names)


def asked_fields(principal: Principal, *, reason: str, **asked: Any) -> dict[str, Any]:
    """A queued operation's fields: who asked, why, and its ``input``.

    Who asked stays who asked. Where a person had to agree before it could be
    queued, that is recorded beside the request rather than in place of it:
    an operation applied on somebody's say-so and one a credential queued
    alone must not read the same afterwards.
    """

    return {
        **askers.kept(principal),
        "reason": reason,
        "approval_id": principal.approval or None,
        "input": asked,
    }


def _queue_operation(
    resource: ManagedResource,
    command: OperationCommand,
    *,
    consented: Consented,
    action: OperationRequest.Action,
    carries: dict[str, Any] | None = None,
    once: str = "",
    flow: Flow | None = None,
) -> OperationAsked:
    """Queue ``action`` on ``resource`` under the consent of the run asking,
    with what its worker reads beside the generation in ``carries``, a step
    of ``flow``, else of the instance the call is the press of."""

    given = consent(consented)
    operation, queued = enqueue(
        action,
        partial(_prepared, resource, given, action, reason=command.reason, carries=carries),
        once=once,
        flow=flow or given.filed,
    )
    # Each of these is called by what it changes: its record is gone once it ends.
    words = (
        (operation.title,)
        if action in (OperationRequest.Action.PUBLISH, OperationRequest.Action.WRITE)
        else (capability_words(ACTION_CAPABILITY[action]), resource.key)
    )
    said = requested(*words, again=not queued)
    if not queued:
        return operation_asked(operation, queued=False, message=said)
    # Every operation a person or credential asks for is created here, a
    # capability's or not, so this rings for all of them; with the runner's
    # ring in the same commit it is one ring.
    ask()
    return operation_asked(operation, queued=True, message=said)


def _prepared(
    resource: ManagedResource,
    granted: Consent,
    action: str,
    *,
    reason: str,
    carries: dict[str, Any] | None = None,
) -> Prepared:
    require(acting(action), resource)
    # Nothing enters the queue for a gated kind without a person behind
    # it. The controller's own automatic work does not pass through here
    # (it queues as itself, converging toward a declaration somebody has
    # already agreed to) so this refuses exactly the case it is about: a
    # credential asking for the world to be changed.
    granted.require(resource.kind)
    return resource, asked_fields(granted.principal, reason=reason, generation=resource.generation, **(carries or {}))


def acting_for(asked: OperationRequest) -> Principal:
    """Who the step after ``asked`` acts as: its requester, and its
    approval and approver, as the audit row that queued it says them."""

    who = asked_by(OperationRequest, (asked,)).get(str(asked.pk))
    return askers.runs_as(asked, approved_by=who.approved_by if who else "", approval=str(asked.approval_id or ""))


def queue_carried(
    resource: ManagedResource,
    action: OperationRequest.Action,
    *,
    asked: OperationRequest,
    once: str,
    carries: dict[str, Any] | None = None,
    flow: Flow | None = None,
    called: str = "",
) -> OperationRequest:
    """Queue the ``action`` on ``resource`` that follows ``asked``, once for
    ``once``, audited as ``called``, else as the action's own capability, as its requester and its approver, whose consent is held as a
    capability's is (``Consent.require``). A key naming the step it follows
    means a replay of that step queues nothing. It is a step of ``flow``,
    where it is one of its own."""

    acting = acting_for(asked)
    with own_operation(asked, operation=called or ACTION_CAPABILITY[action], principal=acting):
        operation, queued = enqueue(
            action,
            partial(_prepared, resource, Consent(acting), action, reason=asked.reason, carries=carries),
            once=once,
            flow=flow,
            filed=flow is not None,
        )
    if queued:
        ask()
    return operation


def queue_reconcile(
    resource: ManagedResource,
    *,
    consented: Consented,
    reason: str,
    replaces: dict[str, Any] | None = None,
    once: str = "",
) -> OperationAsked:
    """Queue a reconcile of a declaration just written, as the write's own act.

    For a service that writes a declaration under its own capability (the
    contact inbox under contacts), so it is checked against the same policy
    as any other reconcile. Keyed on the generation: asking twice for one
    generation queues it once; ``once`` is a key its caller finds it by
    instead. ``replaces`` is the copy the write replaced,
    which the claim holds the live record to.
    """

    return _queue_operation(
        resource,
        OperationCommand(reason=reason),
        consented=consented,
        action=OperationRequest.Action.RECONCILE,
        # The copy an apply by hand may only replace (``controller.over_live``).
        carries={REPLACES: replaces} if replaces is not None else None,
        once=once or f"reconcile:{resource.pk}:g{resource.generation}",
    )


@transaction.atomic
def declare_one[Said](kind: str, spec: dict[str, Any], save: Callable[..., Said]) -> tuple[ManagedResource, Said]:
    """The one declaration of ``kind`` for its identity, as ``spec`` now, and
    what ``save`` (``save_managed_resource``, ``save_carried``) answered as it wrote it."""

    same = ManagedResource.objects.select_for_update().filter(kind=kind, identity=list(record_identity(kind, spec)))
    current = same.first()
    key = current.key if current else suggest_key(kind, spec)
    said = save(ManagedResourceCommand(key=key, kind=kind, spec=spec), current=current)
    return ManagedResource.objects.select_for_update().get(key=key), said


@transaction.atomic
def declare(command: OperationCommand, *, consented: Consented, change: Change) -> ResourceSaved | OperationAsked:
    """Write each declaration the command's change makes, over the record it
    was worked out from where it names one, and apply it."""

    def write(each: Declaration) -> ResourceSaved | OperationAsked:
        if each.was is None:
            save = partial(save_managed_resource, consented=consented)
            resource, saved = declare_one(each.kind, dict(each.spec), save)
            # A fix pressed after the provider moved back saves no change, and is applied again.
            if saved["applying"] is None:
                return request_lifecycle(
                    command, consented=consented, current=resource, action=OperationRequest.Action.RECONCILE
                )
            return saved
        return save_managed_resource(
            ManagedResourceCommand(key=each.key, kind=each.kind, spec=dict(each.spec), enabled=each.enabled),
            consented=consented,
            current=each.was,
            sent=frozenset({"spec"}),
        )

    return [write(each) for each in change.declares][-1]


def _contained_keys(resource: ManagedResource) -> list[str]:
    """The declarations this one holds, as the provider describes the tie.

    Named by the provider rather than matched here, so the second kind with
    anything inside it is a registry entry and not another branch in this
    function.
    """

    relation = PROVIDERS[resource.kind].contains
    if relation is None:
        return []
    kind, their_field, my_field = relation
    value = str(resource.spec.get(my_field, "")).strip().lower()
    if not value:
        return []
    return list(
        ManagedResource.objects.filter(kind=kind, **{f"spec__{their_field}__iexact": value}).values_list(
            "key", flat=True
        )
    )


@transaction.atomic
def _forget_declaration(
    resource: ManagedResource, command: OperationCommand, *, principal: Principal
) -> DeclarationForgotten:
    """Stop being responsible for something without touching the provider.

    For a declaration-only kind (a domain) and for anything whose connection
    only observes. Nothing is queued and nothing is deleted at the provider.
    """

    # The declarations inside it go too. Left behind, HQ would keep
    # reconciling records in a domain it is no longer responsible for. They
    # are forgotten rather than deleted: the records stay exactly as they
    # are at the provider, which is what stepping back means.
    contained = _contained_keys(resource)
    ManagedResource.objects.filter(key__in=contained).delete()
    key = resource.key
    kind = resource.kind
    named = record_name(kind, resource.spec, key)
    # The next sweep would adopt it again. The operator's choice is kept
    # until they manage it again.
    keep_out_declaration(kind, resource.spec, principal=principal)
    resource.delete()
    # Removing one changes what others resolve to as much as editing one,
    # so dependents advance here too.
    provider = PROVIDERS.get(kind)
    if provider is not None and provider.resolution_input:
        advance_dependents()
    inside = f" and {counted(len(contained), 'record')} in it" if contained else ""
    return {
        "ok": True,
        "queued": False,
        "forgotten": key,
        "released": contained,
        "reason": command.reason,
        "message": ended(f"Stopped tracking “{named}”{inside}"),
    }


@transaction.atomic
def request_lifecycle(
    command: OperationCommand,
    *,
    consented: Consented,
    current: ManagedResource,
    action: OperationRequest.Action,
    carries: dict[str, Any] | None = None,
) -> OperationAsked:
    """Ask the controller for ``action``, one of the verbs a person presses
    on a declaration, with what its worker reads beside it in ``carries``."""

    resource = held(current)
    # Which verbs exist is the capability registry's to say, so a verb the
    # controller does not implement is refused here rather than queued for
    # work nothing will claim.
    result = _queue_operation(resource, command, consented=consented, action=action, carries=carries)
    # The page that asked for a lifecycle verb shows the state the sweep last
    # read, so the run that applies it reads the kind again after it, rather
    # than leaving the old state up until the cadence comes round. Only a kind
    # the sweep reads: nothing would answer a request for any other.
    if action in LIFECYCLE_VERBS and result["queued"] and swept(resource.kind):
        ask(reads=(resource.kind,))
    return result


# The variant of reconcile that a record only reporting on itself offers: reading it again.
READS_AGAIN = "reads_again"
# And of one changed outside HQ: what HQ holds, written over that change.
RESTORES = "restores"

# The capability that asks for each verb, so a page asks for one by its verb
# and runs it through the capability runner like every other caller. A run is
# asked through its procedure's own command (``automation_runs.capability_name``).
ACTION_CAPABILITY: dict[OperationRequest.Action, str] = {
    OperationRequest.Action.RECONCILE: "infrastructure.resource.reconcile",
    OperationRequest.Action.RENEW: "certificate.renew",
    OperationRequest.Action.DELETE: "infrastructure.resource.remove",
    OperationRequest.Action.RESTART: "infrastructure.resource.restart",
    OperationRequest.Action.START: "infrastructure.resource.start",
    OperationRequest.Action.STOP: "infrastructure.resource.stop",
    OperationRequest.Action.RESET_FAILED: "infrastructure.resource.reset_failed",
    OperationRequest.Action.ENABLE: "infrastructure.resource.enable",
    OperationRequest.Action.APPROVE_ROUTES: "tailnet.routes.approve",
    OperationRequest.Action.MERGE: "app_update.approve",
    OperationRequest.Action.PROPOSE: "container.hardening.apply",
    OperationRequest.Action.PUBLISH: "service.publish",
    OperationRequest.Action.SAVE: "firewall.path.set",
    OperationRequest.Action.WRITE: "repository.form.start",
}
# The verbs whose press follows the operation it asked for (``asks.operation_ask``)
# until the read its end asks for is in (``controller._read_back``). A merge,
# a proposed pull request, a published site, a firewall's path and a form are followed by their own steps.
FOLLOWED: Final = frozenset(ACTION_CAPABILITY) - {
    OperationRequest.Action.MERGE,
    OperationRequest.Action.PROPOSE,
    OperationRequest.Action.PUBLISH,
    OperationRequest.Action.SAVE,
    OperationRequest.Action.WRITE,
}
# The verb each followed command asks for.
ASKED_ACTION = {capability: action for action, capability in ACTION_CAPABILITY.items() if action in FOLLOWED}


def read_since_change(resource: ManagedResource) -> bool:
    """Whether the kind's last read answered after HQ's own last change of the
    record: one taken before it lists what that change replaced."""

    changed = (
        resource.operations.filter(action__in=FOLLOWED, state=OperationRequest.State.SUCCEEDED)
        .order_by("-completed_at")
        .values_list("completed_at", flat=True)
        .first()
    )
    return changed is None or read_after(resource.kind, changed)


def _live_version(resource: ManagedResource) -> Live:
    """What ``resource``'s provider holds for it, copied as adopting it does,
    so the next sweep finds the two agreeing."""

    found = found_live(resource.kind, resource.spec)
    if found is None:
        raise PolicyError("HQ has found no live record of this one.")
    # Keeping an earlier read would declare the value HQ just undid.
    if not read_since_change(resource):
        raise PolicyError("HQ changed this record after its last read. Keep it once the next read lists it.")
    # A field no sweep can observe (what is so by design) stays as it was declared.
    return keeping(found, resource.spec)


def kept_live(_command: object, current: ManagedResource) -> Change:
    """What keeping the live version of a record changes in HQ's copy."""

    return Change(
        kind=current.kind,
        key=current.key,
        before=current.spec,
        after=live_read(_live_version(current)).spec,
        read=baseline_of(current),
    )


@transaction.atomic
def accept_observed(
    command: OperationCommand,
    *,
    consented: Consented,
    current: ManagedResource,
) -> ObservedAccepted:
    """Make the declaration say what the provider holds.

    For a change made at the provider on purpose (a policy a connector edited,
    a setting changed in its own console), which reconciling would undo.
    Nothing is written to the provider. The controller's report is evidence
    of what exists, never consent to keep it, so a kind that waits for a
    person is accepted only under one's consent.
    """

    resource = held(current)
    consent(consented).require(resource.kind)
    result = save_adopted(
        _live_version(resource),
        key=resource.key,
        enabled=resource.enabled,
        principal=consent(consented).principal,
        current=resource,
    )
    return {**result, "reason": command.reason}


@transaction.atomic
def request_removal(
    command: OperationCommand,
    *,
    consented: Consented,
    current: ManagedResource,
) -> OperationAsked | DeclarationForgotten:
    """Queue removal of the thing this declaration describes.

    Not a plain row delete: the record lives at a provider, so forgetting the
    declaration would orphan it there. HQ drops its own row only once a
    controller reports the provider is clear.
    """

    resource = held(current)
    if forgotten(resource):
        return _forget_declaration(resource, command, principal=consent(consented).principal)
    return _queue_operation(resource, command, consented=consented, action=OperationRequest.Action.DELETE)


def request_step(
    resource: ManagedResource,
    action: OperationRequest.Action,
    *,
    consented: Consented,
    flow: Flow,
    carries: dict[str, Any] | None = None,
) -> OperationAsked:
    """Queue ``action`` on ``resource``, a record its own press just declared, as a step of ``flow``."""

    return _queue_operation(
        resource, OperationCommand(), consented=consented, action=action, carries=carries, flow=flow
    )


def follow(operation: OperationRequest) -> None:
    """Queue what the step ``operation`` is starts (``sequences.Then``), as it
    begins and once it ended, however it ended, and say on it what was queued
    or why nothing was, which its end's result replaces."""

    carry_on(operation, lambda step: then.starts(step) if (then := after(step)) is not None else {})


def carry_on(operation: OperationRequest, starts: Callable[[OperationRequest], Mapping[str, Any]]) -> None:
    """Run what ``starts`` of ``operation``, and keep on it what that says,
    or why HQ did not do it: refused, or stopped by an error of HQ's own,
    which takes back only what it began."""

    try:
        with shared_until_written(), transaction.atomic():
            said = starts(operation)
    except HostRefusal as refused:
        said = {REFUSED: str(refused)}
    except Exception:
        logger.exception("What follows a step could not be started.", extra={"event": "work.follow.failed"})
        said = {REFUSED: BROKE, FELL: True}
    if said:
        go_on(operation, said)


def _apart(operation: OperationRequest, *done: Callable[[OperationRequest], object]) -> None:
    """Do each of ``done`` with ``operation``, which ended: its end is
    recorded whether or not any of them can be."""

    for each in done:
        try:
            with transaction.atomic():
                each(operation)
        except Exception:
            logger.exception("What an end asks for could not be done.", extra={"event": "work.end.failed"})
