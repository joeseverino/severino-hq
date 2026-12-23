"""Lease and report protocol for the privileged homelab controller."""

import hashlib
import json
from dataclasses import field
from datetime import datetime, timedelta
from functools import partial
from typing import Annotated, Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, Exists, F, JSONField, OuterRef, Q, QuerySet, Value, When
from django.utils import timezone
from pydantic import MISSING, ConfigDict, Field
from pydantic.dataclasses import dataclass as pydantic_dataclass
lazy from django.conf import settings

from hq.domains.control_plane.connection_kinds import CONNECTION_CREDENTIALS
from hq.domains.control_plane.models import OPERATION_LAPSE, Applied, ManagedResource, OperationHost, OperationRequest
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.observations.automation import AutomationLoginRecord
from hq.domains.control_plane.provider_adapters.tls import (
    CERTIFICATE_KIND,
    UPLOADED_CERTIFICATE_KIND,
)
from hq.domains.control_plane.providers import (
    LOGGING_IN,
    PROVIDERS,
    controller_capability_registry,
    enabled_controller_actions,
    observed_by_sweep,
)
from hq.platform.application.json_schemas import POINTER, Int64
from hq.platform.core.attribution import own_operation
from hq.platform.core.audit import Outcome, work_ended
from hq.platform.core.facets import Failure
lazy from hq.domains.control_plane.bridge_contract import declared_names
lazy from hq.domains.control_plane.observations.github import REPOSITORY_KIND
lazy from hq.domains.control_plane.provider_adapters.declarations import DELIVERY_TARGET_KIND
lazy from hq.domains.control_plane.secret_shapes import struck

from . import agent_access
from .adoption import manages_through, observes_only
from .automation_catalog import SourceCatalog
from .conditions import DRIFTED, PROBLEMS, Condition, holding, stamped
from .infrastructure import CALLED_OFF, controller_contract, resolved_spec, serialize_resource
from .instance_rows import close_ended
from .inventory import keep_stated, read_as, reads_since, strike_removed, tried_since
from .plugin_admission import admitted_sources
from .projection import iso, serialized_reads
from .resource_operations import (
    FOLLOWED,
    RELEASED,
    REPLACES,
    WHILE_OFF,
    Prepared,
    answering,
    enqueue,
    follow,
    requeue,
    serialize_operation,
)
from .run_outcome import (
    LEFT_OUT,
    OUTCOME,
    PREVIEW_BYTES,
    STATED_BYTES,
    Ending,
    RunOutcome,
    RunPreview,
    RunStated,
    ended_as,
)
lazy from . import host_sections
lazy from .automation_logins import LoginsInput, record_logins
lazy from .automation_runs import RunInput, claimant, other_profiles
lazy from .automation_sources import propose
lazy from .cadence import ask, swept
lazy from .certificate_renewal import Certificate
lazy from .certificates import certificate_expires, served
lazy from .dependency_updates import plan as dependency_updates
lazy from .doors import is_hq
lazy from .findings.derived import auto_remediable
lazy from .freshness import freshness
lazy from .github_profile import plan as github_profiles
lazy from .github_repositories import plan as github_repositories
lazy from .inbound_events import told_since
lazy from .run_evidence import RUN_EVENTS, RunEvent, run_said
lazy from .security import CONTROLLER_INTERFACE, cli_principal


@pydantic_dataclass(frozen=True, slots=True, config=ConfigDict(extra="forbid", use_attribute_docstrings=True))
class ControllerReport:
    success: bool
    observed_generation: Int64
    status: Annotated[dict[str, Any], Field(json_schema_extra={"x-go-type": "any"})] = field(default_factory=dict)
    """The provider's status for the resource; its shape belongs to the kind."""
    conditions: list[Condition] = field(default_factory=list)
    message: str = ""
    """How the work ended, in a line; a run says only what its report leaves out, beside its outcome."""
    changed: bool = False
    """Whether applying a record changed anything; a run says what it changed by its tasks' outcomes."""
    detail: str = ""
    """A refused operation's cause in its own text, kept apart from the message; empty for none."""
    catalog: Annotated[SourceCatalog | MISSING, POINTER] = MISSING
    """What a scan of an automation source found; an operation other than a scan reports none."""
    stated: Annotated[RunStated | MISSING, POINTER] = MISSING
    """What a run's playbook stated beside its result; an operation other than a run reports none."""
    preview: Annotated[RunPreview | MISSING, POINTER] = MISSING
    """What a run's playbook wrote of what it changes on each machine; an operation other than a run reports none."""
    outcome: Annotated[RunOutcome | MISSING, POINTER] = MISSING
    """How a run ended; HQ refuses a run's report without one, and any other operation's with one."""
    logins: Annotated[list[AutomationLoginRecord] | MISSING, Field(max_length=1000)] = MISSING
    """Whether each login a try of a playbook's logins tried let the worker in, one per machine it names; an operation
    other than a try reports none.
    """
    limited: bool = False
    """Refused only because an allowance is spent, the provider's or HQ's own: the work is queued again for the next
    round of reads instead of ending.
    """


def _confirm_delivery_targets(resource: ManagedResource) -> None:
    """Mark the places a certificate was just verified at as observed.

    No sweep reports a delivery target, so ``confirm_observed`` skips it.
    Reconciling the certificate observes it, a stronger check than any sweep:
    one HQ issues names each consumer that answered, and one uploaded succeeds
    only once every place its spec names was reached.
    """

    if resource.kind not in (CERTIFICATE_KIND, UPLOADED_CERTIFICATE_KIND):
        return
    held = served(resource)
    answered = {item.consumer for item in held.consumers} if held else set()

    # Joined on the connection each consumer names, never the consumer name,
    # which belongs to the certificate: a target holding a second certificate
    # is named after that one there, so matching by name would confirm the
    # wrong row or nothing.
    reached = {
        consumer.get("connection_ref")
        for consumer in resolved_spec(resource).get("consumers", ())
        if consumer.get("connection_ref") and (held is None or consumer.get("name") in answered)
    }
    if not reached:
        return
    ManagedResource.objects.filter(kind=DELIVERY_TARGET_KIND, spec__connection_ref__in=reached).update(
        last_observed_at=timezone.now()
    )


def _stopped(operation: OperationRequest, result: dict[str, Any], at: datetime | None = None) -> None:
    """End a run whose lease lapsed, ``at`` the moment it did, or whose worker
    stopped before it reported, as one whose outcome is unknown, whatever the
    worker said."""

    _end(operation, OperationRequest.State.CANCELLED, {**result, OUTCOME: ended_as(Ending.UNKNOWN)}, at)


def _repeats(run: OperationRequest) -> bool:
    return run.resource is not None and run.resource.spec.get("retry") == "safe"


def put_back(run: OperationRequest) -> bool:
    """Whether ``run`` waits its turn again once its lease ran out: its
    manifest calls it safe to repeat, and its playbook is on."""

    return _repeats(run) and run.resource is not None and run.resource.enabled


def _fail_lapsed_runs(now) -> None:
    """End each lapsed run its manifest does not call safe to repeat (``_repeats``).

    A run may have changed machines before its worker stopped, so running it
    again could act twice. It ends cancelled, saved under its own id so each
    ending is an audited row. Its playbook's page says what its retry
    (``OperationManifest.retry``) lets it do next (``RETRY_WORDS``).
    """

    lapsed = (
        OperationRequest.objects.select_for_update()
        .select_related("resource")
        .filter(OPERATION_LAPSE.q(now), action=OperationRequest.Action.RUN)
    )
    for operation in lapsed:
        if _repeats(operation):
            continue
        with own_operation(operation):
            _stopped(operation, {}, operation.lease_expires_at)


def release_lapsed(now) -> None:
    """Put back the work whose lease ran out, or end it if its record is off.

    Asked before every claim, so work nobody is doing never holds a playbook or
    a machine. Claimed work for a switched-off record ends cancelled rather
    than queueing again, and a run is never put back blindly
    (``_fail_lapsed_runs``).
    """

    _fail_lapsed_runs(now)

    called_off = Q(resource__in=ManagedResource.objects.filter(enabled=False).values("pk")) & ~Q(action__in=WHILE_OFF)
    OperationRequest.objects.filter(OPERATION_LAPSE.q(now)).update(
        state=Case(
            When(called_off, then=Value(OperationRequest.State.CANCELLED)),
            default=Value(OperationRequest.State.QUEUED),
        ),
        completed_at=Case(When(called_off, then=F("lease_expires_at")), default=None),
        result=Case(When(called_off, then=Value(CALLED_OFF, output_field=JSONField())), default=F("result")),
        **RELEASED,
    )


def _performs(capabilities: tuple[tuple[str, str], ...]) -> Q:
    """The operations one of ``capabilities`` performs. A caller naming none
    is offered none: a claim says what it can do, so a worker never takes
    work only another worker has a handler for."""

    predicate = Q(pk__isnull=True)
    for kind, action in capabilities:
        predicate |= Q(resource__kind=kind, action=action)
    return predicate


def _verification(operation: OperationRequest) -> dict[str, int] | None:
    """The verification policy the operation's action declares, if any.

    A certificate reconcile redeploys and verifies under the renewal policy.
    """

    if operation.resource is None:
        return None
    kind = operation.resource.kind
    capability = controller_capability_registry().capabilities.get(kind)
    action = "renew" if kind == CERTIFICATE_KIND else operation.action
    policy = capability.actions.get(action) if capability else None
    verification = policy.verification if policy else None
    if verification is None:
        return None
    return {
        "timeout_seconds": verification.timeout_seconds,
        "interval_seconds": verification.interval_seconds,
    }


def _pending(operation: OperationRequest, *, claimed: bool = False) -> dict[str, Any]:
    pending: dict[str, Any] = {"ok": True, "operation": serialize_operation(operation)}
    verification = _verification(operation)
    if verification is not None:
        pending["verification"] = verification
    # A worker learns what to do from its claim alone: its declared input
    # (the bridge's ``Pending.input``) and nothing else of the row, a run's
    # the parameters and hosts it was asked and approved for, a try of the
    # logins the machines it was asked to try. A peek leases nothing, so it
    # is told none of it.
    inputs: dict[str, Any] = {OperationRequest.Action.RUN: RunInput, OperationRequest.Action.TRY_LOGINS: LoginsInput}
    if claimed and (shape := inputs.get(operation.action)) is not None:
        named = shape.__required_keys__ | shape.__optional_keys__
        pending["input"] = {name: value for name, value in (operation.input or {}).items() if name in named}
    return pending


def peek_next_operation(*, capabilities: tuple[tuple[str, str], ...] = ()) -> dict[str, Any]:
    """Read the next operation a claim naming ``capabilities`` would take, without leasing it."""
    operation = claimable(capabilities).first()
    if operation is None:
        return {"ok": True, "operation": None}
    result = _pending(operation)
    try:
        result.update(controller_contract(operation.resource))
    except (KeyError, TypeError, ValueError) as exc:
        # Said rather than raised. This is the read-only look at what is next,
        # and a caller asking what the controller would do next is owed the
        # answer "it cannot build this one, because ..." rather than a traceback.
        result["unresolvable"] = str(exc)
    return result


def _automatic_reconcile(resource: ManagedResource) -> tuple[bool, str, str]:
    if (held := served(resource)) and held.not_after and certificate_expires(resource) is None:
        return True, "Automatic: the certificate's expiry could not be read.", "invalid-expiry"
    if resource.applied is Applied.BEHIND:
        return True, "Automatic: HQ's config for it changed.", "generation"
    problems = holding(resource.conditions, *PROBLEMS)
    if problems:
        # Keyed on what drifted, so a new difference is new work the same day
        # and the same one is acted on once.
        said = "|".join(str(item.get("message", "")) for item in problems)
        digest = hashlib.sha256(said.encode()).hexdigest()[:16]
        return True, "Automatic: it was changed outside HQ.", f"drift-{digest}"
    # No sweep reads it, so the reconcile is what reads it again, once per
    # reading, and the next day again if that one failed: on its schedule, and
    # once an event asks, since no sweep answers that ask.
    provider = PROVIDERS.get(resource.kind)
    if provider is not None and provider.rechecked_every:
        read_at = resource.last_observed_at
        if freshness(resource.kind, read_at).due:
            return True, "Automatic: HQ checks it again on its schedule.", f"recheck-{iso(read_at)}"
        if read_at is not None and told_since(resource.kind, read_at):
            return True, "Automatic: an event said it changed.", f"recheck-{iso(read_at)}"
    return False, "", ""


def _automatic_renewal(resource: ManagedResource, now) -> tuple[bool, str, str]:
    held = served(resource)
    if held and (opens := Certificate(resource).opens) is not None and now >= opens:
        return True, "Automatic renewal window reached.", held.not_after
    return False, "", ""


def _automatic_action(
    resource: ManagedResource,
    action: str,
    now,
) -> tuple[bool, str, str]:
    """Evaluate one declared automatic action without executing it."""

    if action == OperationRequest.Action.RECONCILE:
        return _automatic_reconcile(resource)
    if action == OperationRequest.Action.RENEW:
        return _automatic_renewal(resource, now)
    return False, "", ""


def _automatic(resource: ManagedResource, controller_id: str, reason: str) -> Prepared:
    """What the controller queues of its own accord on ``resource``: as itself, toward its declaration."""

    return resource, {
        "requested_actor": controller_id,
        "requested_interface": CONTROLLER_INTERFACE,
        "reason": reason,
        "input": {"generation": resource.generation},
    }


def _finding_repairs(controller_id: str, now) -> list[str]:
    """Queue repairs for findings the controller contract already runs itself.

    A second source of due work beside `_automatic_action`, which cannot see
    this class of fault: it asks "has the declaration changed, or is something
    reporting broken?" and the failure it misses is the one where nothing
    changed and nothing looked broken. Serialized, so deriving the findings
    holds no writer back and reads each thing once.
    """

    if not settings.SEVERINO_FINDINGS_AUTO_REMEDY:
        return []
    return serialized_reads(partial(_repairs, controller_id, now))


def _repairs(controller_id: str, now) -> list[str]:
    queued: list[str] = []
    manages = manages_through()
    for repair in auto_remediable(principal=cli_principal()):
        resource = ManagedResource.objects.select_for_update().filter(key=repair.resource_key, enabled=True).first()
        if resource is None or observes_only(resource.kind, resource.spec, manages):
            continue
        # Keyed on the evidence, not the attempt.
        idempotency_key = (f"finding:{repair.rule}:{resource.pk}:g{resource.generation}:{now.date().isoformat()}")[:200]
        _, created = enqueue(
            OperationRequest.Action.RECONCILE,
            partial(_automatic, resource, controller_id, repair.reason),
            once=idempotency_key,
        )
        if created:
            queued.append(resource.key)
    return queued


# One record's automatic work: the record, its action, why, and the key it is queued once for.
type Scheduled = tuple[ManagedResource, str, str, str]


def _automatic_due(resources: QuerySet[ManagedResource], now: datetime) -> list[Scheduled]:
    """What the controller asks for of its own accord on ``resources`` now:
    each record's first due automatic action, a renewal before a reconcile."""

    by_kind: dict[str, list[str]] = {}
    for kind, action in enabled_controller_actions(automatic_only=True):
        by_kind.setdefault(kind, []).append(action)
    for actions in by_kind.values():
        actions.sort(key=lambda action: action != OperationRequest.Action.RENEW)
    manages = manages_through()
    due: list[Scheduled] = []
    for resource in resources.filter(enabled=True, kind__in=by_kind):
        if observes_only(resource.kind, resource.spec, manages):
            continue
        for action in by_kind[resource.kind]:
            asked, reason, identity = _automatic_action(resource, action, now)
            if asked:
                key = f"controller:{action}:{resource.pk}:g{resource.generation}:{identity}:{now.date().isoformat()}"
                due.append((resource, action, reason, key[:200]))
                break
    return due


def schedules() -> list[Scheduled]:
    """What the controller's schedule would queue now: its automatic work
    that no operation already answers (``resource_operations.answering``).
    A pass is due for it (``cadence.pass_due``) exactly when the schedule
    would queue it, so work held or ended at its key rings nothing."""

    due = _automatic_due(ManagedResource.objects.all(), timezone.now())
    answered = answering((resource, action, key) for resource, action, _reason, key in due)
    return [each for each in due if each[3] not in answered]


def doing_itself(resources: QuerySet[ManagedResource]) -> frozenset[str]:
    """The keys of ``resources`` whose automatic work is due on the schedule,
    queued or under way: what HQ is still doing about them itself, which a
    finding leaves to it until that work has ended."""

    due = _automatic_due(resources, timezone.now())
    answered = answering((resource, action, key) for resource, action, _reason, key in due)
    return frozenset(
        resource.key
        for resource, _action, _reason, key in due
        if (work := answered.get(key)) is None or not work.completed_at
    )


def schedule_automatic_operations(controller_id: str) -> dict[str, Any]:
    """Queue work declared automatic by the validated controller contract."""
    scheduled: list[str] = []
    now = timezone.now()
    for resource, action, reason, key in _automatic_due(ManagedResource.objects.select_for_update(), now):
        operation, created = enqueue(action, partial(_automatic, resource, controller_id, reason), once=key)
        if created:
            scheduled.append(str(operation.id))
    # The second source, after the contract-driven pass so anything already
    # queued is deduped by the guards above rather than queued twice.
    repaired = _finding_repairs(controller_id, now)
    return {"ok": True, "scheduled": scheduled, "repaired": repaired}


_ATTEMPT_LENGTH = 64
# Marks the result of work a spent allowance refused, queued again (``_next_round``).
LIMITED = "limited"


def _check_lease(lease_seconds: int) -> None:
    if not 30 <= lease_seconds <= 3600:
        raise ValueError("Lease duration must be between 30 and 3600 seconds.")


def claimable(capabilities: tuple[tuple[str, str], ...], profile: str | None = None):
    """The queued operations a claim naming ``capabilities`` and ``profile`` is
    offered, oldest first: what a claim takes, and what makes a pass due
    (``cadence.pass_due``)."""

    operations = (
        OperationRequest.objects.select_related("resource")
        .filter(state=OperationRequest.State.QUEUED)
        .order_by("created_at")
    )
    for hold, _said in _holds(capabilities):
        operations = operations.exclude(hold)
    if profile is not None:
        operations = operations.exclude(other_profiles(profile))
    return operations


def held(operations: QuerySet[OperationRequest]) -> dict[str, str]:
    """Why each of ``operations`` that is queued is offered to no
    controller's claim, by id; one a claim takes is absent."""

    said = Case(
        *(When(hold, then=Value(words)) for hold, words in _holds(enabled_controller_actions())), default=Value("")
    )
    queued = operations.filter(state=OperationRequest.State.QUEUED).annotate(held=said).exclude(held="")
    return {str(pk): words for pk, words in queued.values_list("pk", "held")}


def _holds(capabilities: tuple[tuple[str, str], ...]) -> tuple[tuple[Q, str], ...]:
    """What keeps queued work from a claim naming ``capabilities``, each
    with what a page says of the work it holds."""

    return (
        # The pause and a block stop what an agent already asked for, not only
        # what it asks next. Left queued, so lifting the brake resumes it.
        (agent_access.held_askers(), "Waiting: the agent that asked is paused or blocked."),
        (_awaiting_read(), "Waiting for a fresh read of its record."),
        (_awaiting_round(), "Rate limited. Waiting to retry."),
        (~_performs(capabilities), "No controller does this work."),
    )


def _awaiting_read() -> Q:
    """A reconcile that applies only over a live record read since it was
    queued (``over_live``), while no read has come. The read asked for as it
    was queued comes due on its own (``sweep_verdict.sweep_due``), and the pass
    that stores it takes the work as it ends."""

    read = Exists(reads_since(OuterRef("resource__kind"), OuterRef("created_at")))
    return Q(input__has_key=REPLACES, input__generation=F("resource__generation")) & Q(~read)


def _awaiting_round() -> Q:
    """Work a spent allowance refused (``_next_round``) while no read has
    been asked since, so a pass tries it once a round rather than on every
    ring until the allowance comes back."""

    return Q(result__has_key=LIMITED) & Q(~Exists(tried_since(OuterRef("updated_at"))))


@transaction.atomic
def waiting_profiles(profiles: tuple[str, ...], *, capabilities: tuple[tuple[str, str], ...]) -> list[str]:
    """Which of ``profiles`` has a queued scan or run its worker's claim of
    ``capabilities`` would take (``claimant``), so the host starts only those
    workers. Work whose lease ran out is put back first, as before a claim."""

    release_lapsed(timezone.now())
    queued = claimable(capabilities).order_by().values_list("resource__spec__privilege", flat=True).distinct()
    due = {claimant(privilege) for privilege in queued}
    return [profile for profile in profiles if profile in due]


@transaction.atomic
def claim_next_operation(
    controller_id: str,
    *,
    lease_seconds: int = 300,
    capabilities: tuple[tuple[str, str], ...],
    attempt: str = "",
    profile: str | None = None,
) -> dict[str, Any]:
    """Lease the oldest queued operation one of ``capabilities`` performs,
    of ``profile`` alone when it is a playbook run and the claim names one.

    ``attempt`` names this claim, so a claim retried after its answer was
    lost is answered the operation it already leased rather than a second
    one, as Amazon SQS's receive attempt id does. A run whose lease lapses
    ends rather than queuing again, so a lost answer would otherwise fail a
    run nothing ever started.
    """

    _check_lease(lease_seconds)
    if not controller_id:
        raise ValueError("A claim names the controller making it.")
    if len(attempt) > _ATTEMPT_LENGTH:
        raise ValueError(f"A claim attempt is at most {_ATTEMPT_LENGTH} characters.")
    now = timezone.now()
    release_lapsed(now)
    if attempt:
        held = (
            OperationRequest.objects.select_related("resource")
            .filter(state=OperationRequest.State.CLAIMED, claimed_by=controller_id, claim_attempt=attempt)
            .exclude(OPERATION_LAPSE.q(now))
            .first()
        )
        if held is not None:
            result = _pending(held, claimed=True)
            result.update(controller_contract(held.resource))
            return result
    operation, contract = _next_resolvable(claimable(capabilities, profile).select_for_update(skip_locked=True))
    if operation is None:
        return {"ok": True, "operation": None}
    operation.state = OperationRequest.State.CLAIMED
    operation.claimed_by = controller_id
    operation.claimed_at = now
    operation.lease_expires_at = now + timedelta(seconds=lease_seconds)
    operation.claim_attempt = attempt
    operation.attempt_count += 1
    # A run taken up again starts its tasks afresh.
    afresh = RUN_EVENTS in (operation.result or {})
    if afresh:
        operation.result = {name: value for name, value in operation.result.items() if name != RUN_EVENTS}
    with own_operation(operation):
        operation.save(
            update_fields=(
                *(("result",) if afresh else ()),
                "state",
                "claimed_by",
                "claimed_at",
                "lease_expires_at",
                "claim_attempt",
                "attempt_count",
            )
        )
    # What its workflow asks for as it starts is a side effect of the claim,
    # run once the claim commits, so nothing it raises takes the claim back.
    transaction.on_commit(partial(_started, operation), robust=True)
    result = _pending(operation, claimed=True)
    result.update(contract)
    return result


def _started(operation: OperationRequest) -> None:
    with own_operation(operation):
        follow(operation)


def _next_resolvable(operations):
    """The first queued operation HQ can actually describe, failing the rest.

    A resource whose spec cannot be resolved is not work waiting to happen; it
    is work that cannot be done, and saying so is the only useful thing left.
    Raising would roll back the claim and leave the operation at the head of a
    queue ordered by age, so every later poll would hit it and nothing behind
    it would ever be claimed.
    """

    for operation in operations:
        if standing := over_live(operation):
            with own_operation(operation):
                _end(operation, OperationRequest.State.FAILED, _unstarted(operation, standing, DRIFTED))
            continue
        try:
            return operation, controller_contract(operation.resource)
        except (KeyError, TypeError, ValueError) as exc:
            with own_operation(operation):
                _end(operation, OperationRequest.State.FAILED, _unstarted(operation, str(exc), "Unresolvable"))
    return None, {}


def _unstarted(operation: OperationRequest, message: str, reason: str) -> dict[str, Any]:
    """How work HQ would not hand a worker ends: a run as one refused
    (``RunOutcome``), anything else with the reason."""

    if operation.action == OperationRequest.Action.RUN:
        return {OUTCOME: ended_as(Ending.REFUSED, message=message)}
    return {"ok": False, "message": message, "reason": reason}


def over_live(operation: OperationRequest) -> str:
    """Why a reconcile that carries the copy it replaces may not be applied,
    or "" when it may. A claim is offered one only once its kind was read
    since it was queued (``claimable``).

    The apply writes HQ's whole copy over the live record, so it is held to the
    change that queued it: a live record changed in between would be
    overwritten too, so the reconcile is refused and asked again.
    """

    replaced = (operation.input or {}).get(REPLACES)
    resource = operation.resource
    if replaced is None or resource is None:
        return ""
    if operation.input.get("generation") != resource.generation:
        return "HQ's copy changed"
    if not read_as(resource.kind, replaced, resource.spec):
        return "Changed outside HQ"
    return ""


def _stop(reason: str, lease_expires_at=None) -> dict[str, Any]:
    return {
        "ok": True,
        "continue": False,
        "reason": reason,
        "lease_expires_at": iso(lease_expires_at),
    }


@transaction.atomic
def renew_operation(
    operation_id: str,
    *,
    controller_id: str,
    lease_seconds: int = 300,
    events: list[RunEvent] | None = None,
) -> dict[str, Any]:
    """Extend the lease the claimant holds, hold a run's tasks so far, and say whether it may go on.

    Only the claimant renews, and only before its lease runs out. ``continue``
    is false once its asker is paused or blocked or the operation was
    cancelled; the lease is still extended so the worker can report. No audit
    row: a row per renewal would bury the claim and the outcome.

    ``events``, a run's tasks so far (``RunProgress``), replace what the run's
    result held of them, so a renewal sent twice holds the same. They are the
    run's one record of its tasks: only the claimant writes them, while its
    lease holds, within the contract's bounds and struck at the bridge's door,
    and each carries only the four fields the worker keeps of a task.
    """

    _check_lease(lease_seconds)
    if not controller_id:
        raise ValueError("A renewal names the controller making it.")
    now = timezone.now()
    try:
        operation = OperationRequest.objects.select_for_update().get(pk=operation_id)
    except (OperationRequest.DoesNotExist, ValueError, ValidationError) as exc:
        raise ValueError(f"Operation {operation_id!r} was not found.") from exc
    if operation.claimed_by and operation.claimed_by != controller_id:
        raise ValueError("Operation is leased by a different controller.")
    if operation.state == OperationRequest.State.CANCELLED:
        return _stop("Cancelled")
    if operation.state != OperationRequest.State.CLAIMED:
        raise ValueError(f"Operation is {operation.state!r}, not claimed.")
    if OPERATION_LAPSE.holds(operation, now):
        raise ValueError("Operation lease has expired.")
    expires = now + timedelta(seconds=lease_seconds)
    progress: dict[str, Any] = {}
    if events is not None:
        if operation.action != OperationRequest.Action.RUN:
            raise ValueError("Only a run reports events.")
        progress["result"] = {**(operation.result or {}), RUN_EVENTS: events}
    OperationRequest.objects.filter(pk=operation.pk).update(lease_expires_at=expires, updated_at=now, **progress)
    held = OperationRequest.objects.filter(pk=operation.pk).filter(agent_access.held_askers()).exists()
    if held:
        return _stop("Held", expires)
    return {"ok": True, "continue": True, "reason": "", "lease_expires_at": iso(expires)}


@transaction.atomic
def _read_back(operation: OperationRequest) -> None:
    """Ask for a followed operation's kind to be read once it is reported
    done, whatever its outcome, so the press that follows it settles on that
    read. The ask made when it was queued can be answered by a sweep already
    running then, which read the state before the operation acted."""

    resource = operation.resource
    if resource is not None and operation.action in FOLLOWED and swept(resource.kind):
        ask(reads=(resource.kind,))


def report_operation(
    operation_id: str,
    report: ControllerReport,
    *,
    controller_id: str,
) -> dict[str, Any]:
    # Held to the bridge's secret door (``secret_shapes``) before it arrives.
    try:
        operation = OperationRequest.objects.select_for_update().select_related("resource").get(pk=operation_id)
    except (OperationRequest.DoesNotExist, ValueError, ValidationError) as exc:
        raise ValueError(f"Operation {operation_id!r} was not found.") from exc
    if operation.state != OperationRequest.State.CLAIMED:
        raise ValueError(f"Operation is {operation.state!r}, not claimed.")
    if operation.claimed_by != controller_id:
        raise ValueError("Operation is leased by a different controller.")
    if OPERATION_LAPSE.holds(operation, timezone.now()):
        raise ValueError("Operation lease has expired.")

    requested_generation = operation.input.get("generation")
    if report.observed_generation != requested_generation:
        raise ValueError("Report generation does not match the operation's requested generation.")
    run = operation.action == OperationRequest.Action.RUN
    if run and report.status:
        raise ValueError("A run reports what its tasks did as events, never a status for its record.")
    if not run and any(said is not MISSING for said in (report.outcome, report.stated, report.preview)):
        raise ValueError("Only a run reports how it ended, or what its playbook stated or changes.")
    if run and report.outcome is MISSING:
        raise ValueError("A run reports how it ended.")
    if report.outcome is not MISSING and report.success != (report.outcome["ending"] == Ending.SUCCEEDED):
        raise ValueError("A run succeeded exactly when it ran to the end.")
    if report.stated is not MISSING:
        _hold_stated(operation, report.stated)
    if report.preview is not MISSING:
        _hold_preview(operation, report.preview)
    scan = operation.action == OperationRequest.Action.SCAN
    tries = operation.action == OperationRequest.Action.TRY_LOGINS
    if report.catalog is not MISSING and not scan:
        raise ValueError("Only a scan of the playbooks' source reports the playbooks it found.")
    if report.logins is not MISSING and not tries:
        raise ValueError("Only a try of a playbook's logins reports what each login found.")
    if (scan or tries) and report.status:
        raise ValueError("A scan or a try of the logins reports what it found, never a status for its record.")
    if (scan or tries) and report.success and (report.logins if tries else report.catalog) is MISSING:
        raise ValueError("A scan or a try of the logins that succeeded reports what it found.")
    if report.limited and (report.success or run or scan or tries):
        raise ValueError("Only a refused apply to a record waits for the next round.")

    with own_operation(operation):
        if report.outcome is not MISSING:
            return _settle_run(operation, report, report.outcome)
        if tries:
            return _settle_logins(operation, report)
        if scan:
            return _settle_scan(operation, report)
        return _settle_report(operation, report)


def _finish(operation: OperationRequest, report: ControllerReport, result: dict[str, Any]) -> None:
    _end(operation, OperationRequest.State.SUCCEEDED if report.success else OperationRequest.State.FAILED, result)


def _end(operation: OperationRequest, state: str, result: dict[str, Any], at: datetime | None = None) -> None:
    """End ``operation`` in ``state``, now or ``at`` the moment it stopped, said by its one ending row (``work_ended``)
    under the binding in force, so its record is written past its audit signal,
    then followed by what its workflow queues after it (``follow``)."""

    now = timezone.now()
    ended = at or now
    ok = state == OperationRequest.State.SUCCEEDED
    routine = (
        ok
        and is_hq(operation.requested_actor, operation.requested_interface)
        and result.get("changed") is False
        and not holding(result.get("conditions"), *PROBLEMS)
    )
    fields = {
        "state": state,
        "result": result,
        "routine": routine,
        "completed_at": ended,
        "lease_expires_at": None,
        "claim_attempt": "",
    }
    OperationRequest.objects.filter(pk=operation.pk).update(**fields, updated_at=now)
    for name, value in {**fields, "updated_at": now}.items():
        setattr(operation, name, value)
    # What a run did, else what the controller said, else the state it ended in.
    outcome = result.get(OUTCOME)
    said = run_said(result) if outcome else str(result.get("message") or "")
    message = said or operation.get_state_display()
    failure = Failure(message=message[:400], kind=str((outcome or {}).get("ending") or result.get("reason") or state))
    seconds = (ended - operation.claimed_at).total_seconds() if operation.claimed_at else 0
    facets = () if ok else (failure,)
    work_ended(operation, Outcome(message=message, seconds=seconds, ok=ok, routine=routine, facets=facets))
    follow(operation)
    close_ended(operation)


def _hold_stated(operation: OperationRequest, stated: RunStated) -> None:
    """Refuse what a run's playbook stated unless it names only the run's own
    machines and fits ``StatedBytes``.

    So a run states nothing about a machine it was not asked on: a worker,
    even a compromised one, misstates only the machines of the runs it
    claims.
    """

    hosts = set((operation.input or {}).get("hosts") or ())
    if set(stated.get("readings", {})) - hosts:
        raise ValueError("A run states only what it found on the machines it was run on.")
    if _stated_bytes(stated) > STATED_BYTES:
        raise ValueError("What the run's playbook stated is larger than the bridge accepts.")


def _hold_preview(operation: OperationRequest, preview: RunPreview) -> None:
    """Refuse what a run's playbook wrote of what it changes unless it names
    only the run's own machines and fits ``PreviewText``, for the reason
    ``_hold_stated`` gives."""

    if set(preview) - set((operation.input or {}).get("hosts") or ()):
        raise ValueError("A run hands over only what it changes on the machines it was run on.")
    if sum(len(text.encode()) for text in preview.values()) > PREVIEW_BYTES:
        raise ValueError("What the run's playbook wrote is larger than the bridge accepts.")


def _stated_bytes(stated: RunStated) -> int:
    """How many bytes ``stated`` is as ``StatedBytes`` measures it: compact JSON in UTF-8."""

    return len(json.dumps(stated, separators=(",", ":"), ensure_ascii=False).encode())


def _settle_run(operation: OperationRequest, report: ControllerReport, outcome: RunOutcome) -> dict[str, Any]:
    """Record how a run ended, as evidence on the run, struck of secrets,
    beside the tasks its renewals held (``renew_operation``), and keep each
    reading it stated that a run reads (``inventory.keep_stated``), and what
    it wrote of each machine's changes on that machine's row of the run
    (``OperationHost.preview``).

    What its playbook stated and wrote is struck again here, so one built
    outside a request holds no secret either.
    """

    held = operation.result or {}
    result: dict[str, Any] = {OUTCOME: outcome, RUN_EVENTS: list(held.get(RUN_EVENTS) or ())}
    if report.message:
        result[LEFT_OUT] = report.message
    if report.stated is not MISSING:
        result["stated"] = struck(report.stated, declared_names())[0]
        keep_stated(result["stated"].get("readings") or {}, read_at=timezone.now())
    if report.preview is not MISSING:
        # Each text struck alone, so no machine's name reads as a secret's.
        for host, text in report.preview.items():
            OperationHost.objects.filter(operation=operation, host=host).update(preview=struck(text)[0])
    ending = outcome["ending"]
    # Ended as a run whose lease lapsed is (``_fail_lapsed_runs``).
    if ending == Ending.UNKNOWN:
        _stopped(operation, result)
    elif ending == Ending.CANCELLED:
        _end(operation, OperationRequest.State.CANCELLED, result)
    else:
        _finish(operation, report, result)
    return {"ok": True, "operation": serialize_operation(operation)}


def _settle_scan(operation: OperationRequest, report: ControllerReport) -> dict[str, Any]:
    """Record how a scan ended and, when it read the repository, what it
    proposes. The source's record holds nothing a scan found."""

    result: dict[str, Any] = {"message": report.message, "conditions": report.conditions}
    if report.catalog is not MISSING:
        result["proposal"] = propose(operation, dict(report.catalog)).pk
        # The head's files are known now, so whether it changes what a
        # playbook previews is too: the repository read again is the sweep
        # that previews it (``automation_sources.preview_heads``).
        ask(reads=(REPOSITORY_KIND,), subject=report.catalog["repository"])
    _finish(operation, report, result)
    return {"ok": True, "operation": serialize_operation(operation)}


def _settle_logins(operation: OperationRequest, report: ControllerReport) -> dict[str, Any]:
    """Store what a try of the logins found, as the reading of them, and record how it ended."""

    result: dict[str, Any] = {"message": report.message, "conditions": report.conditions}
    if report.logins is not MISSING:
        found = [login.model_dump(mode="json", exclude_unset=True) for login in report.logins]
        result |= record_logins(operation, found)
    _finish(operation, report, result)
    return {"ok": True, "operation": serialize_operation(operation)}


def _settle_report(operation: OperationRequest, report: ControllerReport) -> dict[str, Any]:
    """Record what the controller reports of ``operation`` and of its resource."""

    if report.limited:
        return _next_round(operation, report)
    resource = operation.resource
    _finish(
        operation,
        report,
        {
            "message": report.message,
            "detail": report.detail,
            "status": report.status,
            "conditions": report.conditions,
            "changed": report.changed,
        },
    )
    if resource is None:
        return {"ok": True, "operation": serialize_operation(operation)}

    resource.conditions = stamped(resource.conditions, report.conditions)
    resource_fields: tuple[str, ...] = ("conditions",)
    if report.success:
        resource.last_observed_at = timezone.now()
        resource.observed_generation = report.observed_generation
        resource_fields += ("last_observed_at", "observed_generation")
        # A swept kind's observation is its record, which the read-back's
        # sweep brings (``_read_back``).
        if not observed_by_sweep(resource.kind):
            resource.status = report.status
            resource_fields += ("status",)
    resource.save(update_fields=resource_fields)
    if report.success and operation.action != OperationRequest.Action.DELETE:
        _confirm_delivery_targets(resource)
    _read_back(operation)

    answer = {
        "ok": True,
        "operation": serialize_operation(operation),
        "resource": serialize_resource(resource),
    }
    if report.success and operation.action == OperationRequest.Action.DELETE:
        # The declaration outlived the thing it described. Keeping it would put
        # a row on the board for something that is no longer anywhere, and the
        # next reconcile would recreate what was just removed. Its operations
        # go with it, since nothing else is about them; the audit trail is
        # written separately, and outlives both.
        OperationRequest.objects.filter(resource=resource).delete()
        # The stored list still holds the record: struck here, where HQ learns
        # it is gone, so no reader of a stored list takes it back on.
        strike_removed(resource.kind, resource.spec)
        resource.delete()
        return {**answer, "removed": True}
    release_anchor(operation)
    return answer


def _next_round(operation: OperationRequest, report: ControllerReport) -> dict[str, Any]:
    """Give back a rate-limited claim. Only work still allowed may wait for another round."""

    requeue(operation, {"message": report.message, "detail": report.detail, LIMITED: True})
    return {"ok": True, "operation": serialize_operation(operation)}


def release_anchor(operation: OperationRequest) -> None:
    """Delete the record ``operation`` was done to, now that it ended, where
    its kind declares the record only so the operation had a target
    (``ends_with``). The operation stays, filed in its workflow, with its
    record unset."""

    resource = operation.resource
    if resource is not None and operation.action == PROVIDERS[resource.kind].ends_with:
        resource.delete()


def controller_registry() -> dict[str, Any]:
    """The provider declarations a controller acts on, as data, for a controller that cannot import them."""

    registry = controller_capability_registry()
    return {
        "ok": True,
        "capabilities": [{"kind": kind, "action": action} for kind, action in enabled_controller_actions()],
        "locked": [
            {"kind": kind, "action": action, "reason": policy.reason}
            for kind, capability in sorted(registry.capabilities.items())
            for action, policy in sorted(capability.actions.items())
            if policy.mode == "locked"
        ],
        "material_kinds": sorted(kind for kind, provider in PROVIDERS.items() if provider.material_capability),
        "connection_providers": {
            kind: list(provider.connection_providers) for kind, provider in sorted(PROVIDERS.items())
        },
        "controller_machine": sorted(kind for kind, provider in PROVIDERS.items() if provider.controller_machine),
        "enrolled": sorted(kind for kind, provider in PROVIDERS.items() if provider.enrolled),
        "observations": {
            kind: reading.provider for kind, reading in sorted(OBSERVATIONS.items()) if reading.provider is not None
        },
        "connection_credentials": sorted(CONNECTION_CREDENTIALS),
        "logging_in": sorted(LOGGING_IN),
        "extensions": [dict(source) for source in admitted_sources()],
        "github_profiles": github_profiles(),
        "github_repositories": github_repositories(),
        "dependency_updates": dependency_updates(),
        **{
            key: host_sections.load(answer)()
            for descriptor in host_sections.HOST_DOMAINS
            for key, answer in descriptor.registry
        },
    }
