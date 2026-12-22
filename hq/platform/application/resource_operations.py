"""Operations queued against a declared resource.

Reconcile, lifecycle, removal, route approval, reach and certificate renewal:
each is checked against the provider's policy, queued atomically and audited
before the controller runs it.
"""

import secrets
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Annotated, Any, Final, Literal, TypedDict, cast

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from pydantic import Field

from hq.domains.control_plane.desired_state import advance_dependents
from hq.domains.control_plane.models import UNENDED, Applied, ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND
from hq.domains.control_plane.providers import PROVIDERS, controller_action_policy
lazy from hq.platform.core.attribution import own_operation

from .adoption import (
    NOTHING_LIVE_CHANGED,
    found_live,
    keep_out_declaration,
    keeping,
    observes_only,
    require_writable,
)
from .answer_fields import CallMessage
from .answers.managed import ConditionPart, ManagedResourceItem, OperationReason
from .approval_subjects import COMPARED, ApprovalSubject, measured_by
from .asks import FAILED, Asked, AskedAnswer, Standing
from .cadence import ask, swept
from .command_fields import Describe, stored_in
from .conditions import DRIFTED, holding
from .infrastructure import (
    CALLED_OFF,
    ManagedResourceCommand,
    delivery_targets,
    save_adopted,
    save_managed_resource,
    suggest_key,
)
from .record_errors import HostRefusal, PolicyError, RecordNotFound, Sentence, worded
from .records.saves import Created
from .run_outcome import OUTCOME, Ending, ended_as
from .run_reads import OperationItem, work_item
from .security import CONTROLLER_INTERFACE, AuthorizationError, Principal
from .ui import counted, ended
lazy from . import uploads
lazy from .approvals import baseline_of
lazy from .capabilities import Consent, Consented, capability_words, consent
lazy from .entity_links import record_name
lazy from .history import Acts, asked_by, asking, who_did_each
lazy from .instances import file_in
lazy from .integration_specs import requested
lazy from .inventory import read_after, record_identity
lazy from .machines import container_context
lazy from .projection import read_once
lazy from .resource_capabilities import public_dns_enabled
lazy from .sequences import Flow, follow_on
lazy from .work_runs import WorkRun, run_rows, shown_result, standing_of


@stored_in(OperationRequest)
@dataclass(frozen=True, slots=True)
class OperationCommand:
    reason: Annotated[str, Field(title="Why"), Describe(api="Why it is done, kept with the operation it queues.")] = ""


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


class UploadsAllowed(ResourceSaved):
    """The proxy as saved letting through the largest request HQ takes, and why that was asked."""

    reason: OperationReason


def serialize_operation(operation: OperationRequest, run: WorkRun | None = None) -> OperationItem:
    """``operation`` as every answer says it: its row of work (``work_runs.run_rows``),
    which ``run`` is where a caller read it, and what only an operation has."""

    run = run or run_rows((operation,))[0]
    result = operation.result or {}
    return {
        **work_item(run),
        "action": operation.action,
        "reason": operation.reason,
        "requested_actor": run.by.actor,
        "requested_interface": run.by.interface,
        # A condition the controller reported is the part's shape.
        "condition": cast(ConditionPart | None, next(iter(holding(result.get("conditions"))), None)),
        "result": shown_result(result),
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
    for operation in reversed(list(operations.select_related("resource")[:HISTORY_WINDOW])):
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


def refuse_while_drifted(resource: ManagedResource) -> None:
    """Refuse to amend a declaration the provider no longer matches.

    A remedy that edits a declaration edits HQ's copy, and applying it pushes
    that whole copy. While the live record differs, whatever changed there
    would be overwritten along with the one intended change, so the operator
    decides first: keep the live version, or restore HQ's.
    """

    if holding(resource.conditions, DRIFTED):
        raise PolicyError("This record differs from what is live. Keep the live version or restore HQ's first.")


def _resource_for_operation(key: str) -> ManagedResource:
    try:
        return ManagedResource.objects.select_for_update().get(key=key)
    except ManagedResource.DoesNotExist as exc:
        raise RecordNotFound("That record was not found.") from exc


# The key of a reconcile's input holding the copy of a declaration an apply by
# hand may only replace.
REPLACES = "replaces"
# The key of an operation's input holding the step HQ queues once it ends
# (``follow``): HQ's own, never told to the worker that runs it.
THEN = "then"
# The key of what an operation's step said once HQ refused to queue it (``refusal``).
REFUSED = "refused"
# What refuses a step HQ queues in a person's name, each said on the step
# before it: a refusal of the host's, or of the person's authority.
STEP_REFUSALS = (HostRefusal, AuthorizationError)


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

    waiting = waits.get((resource.pk, action)) if resource is not None else None
    if waiting is None or waiting.state == OperationRequest.State.CLAIMED:
        return waiting
    return None if resource.applied_at(waiting.input.get("generation")) is Applied.BEHIND else waiting


def enqueue(
    action: str,
    prepare: Callable[[], Prepared],
    *,
    once: str = "",
    flows: Iterable[Flow] | None = (),
) -> tuple[OperationRequest, bool]:
    """The one way an operation enters the queue: once per record and action
    while one waits that answers it (``answering``), and once for ``once``, filed as a step of each of
    ``flows``, or nowhere for None: work the step that queued it says. Returns it and whether this call queued it.

    ``once`` is what HQ's own work is queued once for, answered before
    ``prepare`` checks anything. A caller's retry key is the capability
    runner's, never the row's.
    """

    key = once or f"{action}:{secrets.token_urlsafe(18)}"
    if found := answering([(None, action, key)]).get(key):
        return found, False
    resource, fields = prepare()
    if active := answering([(resource, action, key)]).get(key):
        return active, False
    _supersede(resource, action)
    operation, created = OperationRequest.objects.get_or_create(
        idempotency_key=key, defaults={"resource": resource, "action": action, **fields}
    )
    if created and flows is not None:
        file_in(operation, flows)
    return operation, created


# A paused declaration can still be removed. The same actions survive
# switch-off in the queue and when a worker gives back its claim.
WHILE_OFF = (OperationRequest.Action.DELETE,)


def _switched_off(resource: ManagedResource, action: str) -> bool:
    return not resource.enabled and action not in WHILE_OFF


# Every route back to the queue relinquishes the entire claim, including
# the attempt id under which its worker can ask for the same lease again.
RELEASED = {"claimed_by": "", "claimed_at": None, "lease_expires_at": None, "claim_attempt": ""}


def _save_unclaimed(operation: OperationRequest) -> None:
    """Save work queued again or called off without acting, under its caller's audit binding."""

    for name, value in RELEASED.items():
        setattr(operation, name, value)
    operation.save(update_fields=(*RELEASED, "state", "completed_at", "result", "updated_at"))


def cancel_waiting(operation: OperationRequest, result: dict[str, Any], *, now: datetime) -> None:
    """End work still waiting or returned unperformed by its worker."""

    operation.state = OperationRequest.State.CANCELLED
    operation.completed_at = now
    operation.result = dict(result)
    _save_unclaimed(operation)


def requeue(operation: OperationRequest, result: dict[str, Any]) -> None:
    """Return work its worker could not perform, respecting a switch-off during the claim."""

    if _switched_off(operation.resource, operation.action):
        cancel_waiting(operation, CALLED_OFF, now=timezone.now())
        return
    operation.state = OperationRequest.State.QUEUED
    operation.result = result
    _save_unclaimed(operation)


# What queued work an ask for its record as it stands replaced says it ended as.
SUPERSEDED = {OUTCOME: ended_as(Ending.CANCELLED, message="Asked again for its record's newer settings.")}


def _supersede(resource: ManagedResource, action: str) -> None:
    """End the work of ``action`` queued on ``resource`` that answers no ask
    for it as it stands (``answering``), so the ask is queued in its place,
    row by row so each end is audited as the ask's."""

    now = timezone.now()
    for operation in resource.operations.select_for_update().filter(action=action, state=OperationRequest.State.QUEUED):
        cancel_waiting(operation, SUPERSEDED, now=now)


def asked_fields(principal: Principal, *, reason: str, **asked: Any) -> dict[str, Any]:
    """A queued operation's fields: who asked, why, and its ``input``.

    Who asked stays who asked. Where a person had to agree before it could be
    queued, that is recorded beside the request rather than in place of it:
    an operation applied on somebody's say-so and one a credential queued
    alone must not read the same afterwards.
    """

    return {
        "requested_actor": principal.actor,
        "requested_interface": principal.interface,
        "requested_device": principal.device,
        "requested_person_key": principal.person_key,
        "reason": reason,
        "approval_id": principal.approval or None,
        "input": asked,
    }


def _queue_operation(
    resource: ManagedResource,
    command: OperationCommand,
    *,
    consented: Consented,
    action: str,
    carries: dict[str, Any] | None = None,
    once: str = "",
    flows: Iterable[Flow] = (),
) -> OperationAsked:
    """Queue ``action`` on ``resource`` under the consent of the run asking,
    with what its worker reads beside the generation in ``carries``, a step
    of each of ``flows``."""

    given = consent(consented)
    operation, queued = enqueue(
        action,
        partial(_prepared, resource, given, action, reason=command.reason, carries=carries),
        once=once,
        flows=(*flows, *given.filed),
    )
    said = requested(capability_words(ACTION_CAPABILITY[action]), resource.key, again=not queued)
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
    if _switched_off(resource, action):
        raise PolicyError("This record is switched off in HQ.")
    require_writable(resource.kind, resource.spec)
    # Nothing enters the queue for a gated kind without a person behind
    # it. The controller's own automatic work does not pass through here
    # (it queues as itself, converging toward a declaration somebody has
    # already agreed to) so this refuses exactly the case it is about: a
    # credential asking for the world to be changed.
    granted.require(resource.kind)
    allowed, explanation = controller_action_policy(resource.kind, action)
    if not allowed:
        raise PolicyError(explanation)
    return resource, asked_fields(granted.principal, reason=reason, generation=resource.generation, **(carries or {}))


def acting_for(asked: OperationRequest) -> Principal:
    """Who the step ``asked`` carries acts as: its requester, and its
    approval and approver, as the audit row that queued it says them."""

    who = asked_by(OperationRequest, (asked,)).get(str(asked.pk))
    return Principal(
        asked.requested_actor,
        asked.requested_interface,
        frozenset(),
        approved_by=who.approved_by if who else "",
        approval=str(asked.approval_id or ""),
        person_key=asked.requested_person_key,
        device=asked.requested_device,
    )


def following(asked: OperationRequest, flow: Flow) -> tuple[Flow, ...]:
    """What the work that follows ``asked`` as a step of ``flow`` is filed as:
    of each instance ``asked`` is filed in too, since a step may rename what
    it moved (an update no pin names is its commit) or be what a finding
    started."""

    return (flow, *(Flow(name, (key,)) for name, key in asked.filings.values_list("sequence", "key")))


def queue_carried(
    resource: ManagedResource,
    action: str,
    *,
    asked: OperationRequest,
    once: str,
    carries: dict[str, Any] | None = None,
    flow: Flow | None = None,
) -> OperationRequest:
    """Queue the ``action`` on ``resource`` that ``asked`` carries as its next
    step, once for ``once``, as its requester and its approver, whose consent
    is held as a capability's is (``Consent.require``). A key naming the step
    that carries it means a replay of that step queues nothing."""

    acting = acting_for(asked)
    with own_operation(asked, operation=ACTION_CAPABILITY[action], principal=acting):
        operation, queued = enqueue(
            action,
            partial(_prepared, resource, Consent(acting), action, reason=asked.reason, carries=carries),
            once=once,
            flows=following(asked, flow) if flow is not None else None,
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
) -> OperationAsked:
    """Queue a reconcile of a declaration just written, as the write's own act.

    For a service that writes a declaration under its own capability (the
    contact inbox under contacts), so it is checked against the same policy
    as any other reconcile. Keyed on the generation: asking twice for one
    generation queues it once. ``replaces`` is the copy the write replaced,
    which the claim holds the live record to.
    """

    return _queue_operation(
        resource,
        OperationCommand(reason=reason),
        consented=consented,
        action=OperationRequest.Action.RECONCILE,
        # The copy an apply by hand may only replace (``controller.over_live``).
        carries={REPLACES: replaces} if replaces is not None else None,
        once=f"reconcile:{resource.pk}:g{resource.generation}",
    )


@transaction.atomic
def request_reconcile(
    command: OperationCommand,
    *,
    consented: Consented,
    current_key: str,
) -> OperationAsked:
    resource = _resource_for_operation(current_key)

    if PROVIDERS[resource.kind].public_effect and not public_dns_enabled():
        raise PolicyError("Public DNS changes are off on this server.")
    return _queue_operation(
        resource,
        command,
        consented=consented,
        action=OperationRequest.Action.RECONCILE,
    )


@transaction.atomic
def declare_applied(
    kind: str, spec: dict[str, Any], command: OperationCommand, *, consented: Consented
) -> ResourceSaved | OperationAsked:
    """``spec`` as the one declaration of ``kind`` for its identity, applied
    now: a save that changed nothing asks its reconcile again, as a fix pressed
    after the provider moved back must, so no press says it worked having
    applied nothing."""

    identity = record_identity(kind, spec)
    current = next(
        (
            each
            for each in ManagedResource.objects.select_for_update().filter(kind=kind)
            if record_identity(kind, each.spec) == identity
        ),
        None,
    )
    key = current.key if current else suggest_key(kind, spec)
    saved = save_managed_resource(
        ManagedResourceCommand(key=key, kind=kind, spec=spec),
        consented=consented,
        current_key=key if current else None,
    )
    if saved["applying"] is None:
        return request_reconcile(command, consented=consented, current_key=key)
    return saved


@transaction.atomic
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
        advance_dependents(delivery_targets())
    inside = f" and {counted(len(contained), 'record')} in it" if contained else ""
    return {
        "ok": True,
        "queued": False,
        "forgotten": key,
        "released": contained,
        "reason": command.reason,
        "message": f"{ended(f'Stopped tracking “{named}”{inside}')} {NOTHING_LIVE_CHANGED}",
    }


@transaction.atomic
def request_lifecycle(
    command: OperationCommand,
    *,
    consented: Consented,
    current_key: str,
    action: str,
) -> OperationAsked:
    """Ask the controller for one of a declaration's lifecycle verbs.

    Not reconciliation: cycling a container or a unit is asked for once, about something
    already exactly as declared, so it neither bumps the generation nor waits
    on one.
    """

    resource = _resource_for_operation(current_key)
    gap = unit_gap(resource)
    if gap:
        raise PolicyError(gap)
    # Which verbs exist is the capability registry's to say, so a verb the
    # controller does not implement is refused here rather than queued for
    # work nothing will claim.
    result = _queue_operation(resource, command, consented=consented, action=action)
    # The page that asked shows the state the sweep last read, so the run that
    # applies this reads the kind again after it, rather than leaving the old
    # state up until the cadence comes round. Only a kind the sweep reads:
    # nothing would answer a request for any other.
    if result["queued"] and swept(resource.kind):
        ask(reads=(resource.kind,))
    return result


# Why a container its unit runs is not stopped, started or restarted from HQ:
# the controller asks a unit only through root's socket on its own machine.
UNIT_OUT_OF_REACH: Final = "A systemd unit runs this container, and HQ asks a unit only on the machine HQ runs on."


@dataclass(frozen=True, slots=True)
class Supervision:
    """The systemd unit that runs a container, as its label was last read."""

    unit: str
    # Whether HQ reaches the unit: only on the machine HQ runs on.
    reachable: bool


def supervision(resource: ManagedResource) -> Supervision | None:
    """The unit that runs the container a declaration names, or None for a
    container no unit runs (or one not read yet)."""

    spec = resource.spec or {}
    context = container_context(str(spec.get("host", "")), str(spec.get("name", "")))
    running, machine = context.get("running"), context.get("machine")
    if running is None or not running.unit:
        return None
    return Supervision(unit=running.unit, reachable=machine is not None and machine.runs_hq)


def unit_gap(resource: ManagedResource) -> Sentence:
    """Why a lifecycle verb cannot be asked of this container, or ""."""

    found = supervision(resource)
    return worded(UNIT_OUT_OF_REACH if found is not None and not found.reachable else "")


# The variant of reconcile that a record only reporting on itself offers: reading it again.
READS_AGAIN = "reads_again"
# Sets a proxy's body limit to the largest request HQ takes (``allow_uploads``).
ALLOW_UPLOADS = "infrastructure.resource.uploads.allow"

# The capability that asks for each verb, so a page asks for one by its verb
# and runs it through the capability runner like every other caller. A run is
# asked through its procedure's own command (``automation_runs.capability_name``).
ACTION_CAPABILITY = {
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
}
# The verbs whose press follows the operation it asked for (``asks.operation_ask``)
# until the read its end asks for is in (``controller._read_back``). A merge,
# and the proposal of a pull request, are followed by its update's own steps.
FOLLOWED: Final = frozenset(ACTION_CAPABILITY) - {OperationRequest.Action.MERGE, OperationRequest.Action.PROPOSE}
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


@transaction.atomic
def accept_observed(
    command: OperationCommand,
    *,
    consented: Consented,
    current_key: str,
) -> ObservedAccepted:
    """Make the declaration say what the provider holds.

    For a change made at the provider on purpose (a policy a connector edited,
    a setting changed in its own console), which reconciling would undo.
    Nothing is written to the provider. The controller's report is evidence
    of what exists, never consent to keep it, so a kind that waits for a
    person is accepted only under one's consent.
    """

    resource = _resource_for_operation(current_key)
    consent(consented).require(resource.kind)
    # Copied from the live record, the same way adopting does, so the next
    # sweep finds the two agreeing.
    found = found_live(resource.kind, resource.spec)
    if found is None:
        raise RecordNotFound("No live record was last seen for this one, so there is nothing to accept.")
    # Keeping an earlier read would declare the value HQ just undid.
    if not read_since_change(resource):
        raise RecordNotFound("HQ changed this record after its last read. Keep it once the next read lists it.")
    # A field no sweep can observe (hidden, on demand) stays as it was declared.
    result = save_adopted(
        keeping(found, resource.spec),
        key=resource.key,
        enabled=resource.enabled,
        principal=consent(consented).principal,
        current_key=resource.key,
    )
    return {**result, "reason": command.reason}


def _let_through(resource: ManagedResource) -> dict[str, Any]:
    """The setting of ``resource``, a proxy in front of HQ, that lets the largest request HQ takes through."""

    field = PROVIDERS[resource.kind].body_limit
    if not field or resource.key not in uploads.proxies_in_front():
        raise PolicyError("This record is no proxy in front of HQ.")
    return {field: uploads.proxy_body_mib()}


def _uploads_measured(_command: OperationCommand, target: object = None) -> ApprovalSubject | None:
    """What a held change of the limit is measured against: the proxy's
    declaration, and the limit it holds beside the one it is given."""

    resource = ManagedResource.objects.filter(key=str(target)).first()
    if resource is None:
        return None
    baseline = baseline_of(resource)
    try:
        after = _let_through(resource)
    except PolicyError:
        return ApprovalSubject(resource.kind, resource.key, baseline)
    before = {field: resource.spec.get(field) for field in after}
    limit = {"before": before, "after": after, "kind": resource.kind}
    return ApprovalSubject(resource.kind, resource.key, {**baseline, COMPARED: limit})


@measured_by(_uploads_measured)
def allow_uploads(
    command: OperationCommand,
    *,
    consented: Consented,
    current_key: str,
) -> UploadsAllowed:
    """Set a proxy's body limit to the largest request HQ takes, and apply it.

    The limit is derived from every file field composed (``uploads``), so
    an upload HQ accepts is never refused by the proxy in front of it.
    """

    resource = _resource_for_operation(current_key)
    spec = {**resource.spec, **_let_through(resource)}
    saved = save_managed_resource(
        ManagedResourceCommand(key=resource.key, kind=resource.kind, spec=spec, enabled=resource.enabled),
        consented=consented,
        current_key=resource.key,
        sent=frozenset({"spec"}),
    )
    return {**saved, "reason": command.reason}


def request_removal(
    command: OperationCommand,
    *,
    consented: Consented,
    current_key: str,
) -> OperationAsked | DeclarationForgotten:
    """Queue removal of the thing this declaration describes.

    Not a plain row delete: the record lives at a provider, so forgetting the
    declaration would orphan it there. HQ drops its own row only once a
    controller reports the provider is clear.
    """

    resource = _resource_for_operation(current_key)
    # HQ deletes at the provider only through a connection that manages.
    if PROVIDERS[resource.kind].declaration_only or observes_only(resource.kind, resource.spec):
        return _forget_declaration(resource, command, principal=consent(consented).principal)
    allowed, explanation = controller_action_policy(resource.kind, OperationRequest.Action.DELETE)
    if not allowed:
        raise PolicyError(explanation)
    return _queue_operation(resource, command, consented=consented, action=OperationRequest.Action.DELETE)


def certificate_renewal_allowed(resource: ManagedResource) -> tuple[bool, Sentence]:
    """Whether HQ can renew ``resource`` at all; whether a person's press of
    it is offered now is its renewal's (``instances.unoffered``)."""

    if resource.kind != CERTIFICATE_KIND:
        return False, worded("Only a certificate HQ issues can be renewed.")
    if not resource.enabled:
        return False, worded("The certificate is switched off in HQ.")
    return controller_action_policy(resource.kind, OperationRequest.Action.RENEW)


@transaction.atomic
def request_route_approval(
    command: OperationCommand,
    *,
    consented: Consented,
    current_key: str,
) -> OperationAsked:
    """Approve the routes a tailnet device is already advertising.

    The remedy the "advertises routes nothing approved" finding names. HQ does
    not choose the routes: the machine has already said what it offers, and
    this is the consent that turns that offer into something the tailnet hands
    out. Which is why it is never automatic: approving a route is a decision
    to trust that machine with traffic for those addresses.
    """

    resource = _resource_for_operation(current_key)
    return _queue_operation(
        resource,
        command,
        consented=consented,
        action=OperationRequest.Action.APPROVE_ROUTES,
    )


def request_proposal(
    command: OperationCommand,
    *,
    consented: Consented,
    current_key: str,
    carries: dict[str, Any],
    flows: Iterable[Flow],
) -> OperationAsked:
    """Open the pull request a ``github.proposal`` record names, carrying what follows it, a step of ``flows``."""

    resource = _resource_for_operation(current_key)
    return _queue_operation(
        resource, command, consented=consented, action=OperationRequest.Action.PROPOSE, carries=carries, flows=flows
    )


def request_merge(
    resource: ManagedResource, *, consented: Consented, carries: dict[str, Any], flow: Flow
) -> OperationAsked:
    """Merge the pull request ``resource`` is, carrying what follows it, a step of ``flow``."""

    return _queue_operation(
        resource,
        OperationCommand(),
        consented=consented,
        action=OperationRequest.Action.MERGE,
        carries=carries,
        flows=(flow,),
    )


def request_certificate_renewal(
    command: OperationCommand,
    *,
    consented: Consented,
    current_key: str,
) -> OperationAsked:
    resource = _resource_for_operation(current_key)
    allowed, explanation = certificate_renewal_allowed(resource)
    if not allowed:
        raise PolicyError(explanation)
    return _queue_operation(resource, command, consented=consented, action=OperationRequest.Action.RENEW)


def follow(operation: OperationRequest, *, started: bool = False) -> None:
    """Queue the step the workflow ``operation`` carries follows it with now
    that it ended, however it ended (``sequences.SequenceSpec.follow_ons``),
    and say on it what was queued or why nothing was; where ``started``, what
    it asks for as it starts (``starts``), which its end's result replaces."""

    then = (operation.input or {}).get(THEN)
    step = follow_on(then, operation.action, started=started) if isinstance(then, dict) else None
    if step is None:
        return
    try:
        with transaction.atomic():
            said = step(operation, then)
    except STEP_REFUSALS as refused:
        said = {REFUSED: str(refused)}
    if not said:
        return
    operation.result = {**(operation.result or {}), THEN: said}
    OperationRequest.objects.filter(pk=operation.pk).update(result=operation.result)


def refusal(operation: OperationRequest | None) -> Standing | None:
    """How the step that follows ``operation`` stands where HQ refused to
    queue it (``follow``): failed, in the refusal's words; None where it did not."""

    then = (operation.result or {}).get(THEN) if operation is not None else None
    said = str(then.get(REFUSED) or "") if isinstance(then, dict) else ""
    return Standing(FAILED, said, word="Refused") if said else None
