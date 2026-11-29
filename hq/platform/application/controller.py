"""Lease and report protocol for the privileged homelab controller."""

import hashlib
import json
from dataclasses import dataclass, field, replace
from datetime import timedelta
from functools import partial
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, F, JSONField, Q, Value, When
from django.utils import timezone
lazy from django.conf import settings

from hq.domains.control_plane.connection_kinds import CONNECTION_CREDENTIALS
from hq.domains.control_plane.models import OPERATION_LAPSE, ManagedResource, OperationRequest
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND, UPLOADED_CERTIFICATE_KIND
from hq.domains.control_plane.providers import (
    LOGGING_IN,
    PROVIDERS,
    controller_capability_registry,
    enabled_controller_actions,
    observed_by_sweep,
)
from hq.platform.core.attribution import own_operation
from hq.platform.core.audit import Outcome, work_ended
from hq.platform.core.facets import Failure
lazy from hq.domains.control_plane.bridge_contract import declared_names, departs, limit
lazy from hq.domains.control_plane.observations.host import AUTOMATION_HELD
lazy from hq.domains.control_plane.provider_adapters.declarations import DELIVERY_TARGET_KIND
lazy from hq.domains.control_plane.secret_shapes import struck

from . import agent_access
from .adoption import manages_through, observes_only
from .conditions import DRIFTED, PROBLEMS, holding, stamped
from .infrastructure import CALLED_OFF, controller_contract, resolved_spec, serialize_resource
from .inventory import read_as, read_since, strike_removed
from .plugin_admission import admitted_sources
from .projection import iso, serialized_reads
from .record_errors import PolicyError
from .resource_operations import HANDOFF, REPLACES, SETTLES, THEN, Prepared, enqueue, follow, serialize_operation
from .run_outcome import LEFT_OUT, OUTCOME, Ending, ended_as
lazy from .automation_runs import claimant, held_runs, operation_registry, other_profiles, queue_settling
lazy from .automation_sources import propose
lazy from .cadence import ask, swept
lazy from .dependency_updates import plan as dependency_updates
lazy from .derivations import present
lazy from .expiry import certificate_expiry, renewal_opens_at, renewal_window
lazy from .findings import auto_remediable
lazy from .freshness import freshness
lazy from .github_profile import plan as github_profiles
lazy from .github_repositories import plan as github_repositories
lazy from .resource_capabilities import LIFECYCLE_VERBS
lazy from .security import CONTROLLER_INTERFACE, cli_principal
lazy from .work_runs import RUN_EVENTS, run_said


@dataclass(frozen=True, slots=True)
class ControllerReport:
    success: bool
    observed_generation: int
    status: dict[str, Any] = field(default_factory=dict)
    conditions: list[dict[str, Any]] = field(default_factory=list)
    message: str = ""
    # A refused operation's cause in its own text, kept apart from ``message``.
    detail: str = ""
    # What a scan found (``SourceCatalog``); no other operation reports one.
    catalog: dict[str, Any] | None = None
    # What a run's playbook stated beside its result (``RunStated``); no other
    # operation reports any.
    stated: dict[str, Any] | None = None
    # How a run ended (``RunOutcome``); every run reports one, nothing else does.
    outcome: dict[str, Any] | None = None


def _confirm_delivery_targets(resource: ManagedResource, status: dict[str, Any]) -> None:
    """Mark the places a certificate was just verified at as observed.

    No sweep reports a delivery target, so ``confirm_observed`` skips it.
    Reconciling the certificate observes it, matching each target's served
    fingerprint against what HQ issued, a stronger check than any sweep; that
    answer arrives under the certificate's name, so it is recorded here.
    """

    if resource.kind not in (CERTIFICATE_KIND, UPLOADED_CERTIFICATE_KIND):
        return
    verified = {str(item.get("consumer", "")) for item in (status or {}).get("consumers", ()) if item.get("consumer")}
    if not verified:
        return

    # Joined on the connection each consumer names, never the consumer name,
    # which belongs to the certificate: a target holding a second certificate
    # is named after that one there, so matching by name would confirm the
    # wrong row or nothing.
    reached = {
        consumer.get("connection_ref")
        for consumer in resolved_spec(resource).get("consumers", ())
        if consumer.get("name") in verified and consumer.get("connection_ref")
    }
    if not reached:
        return
    now = timezone.now()
    ManagedResource.objects.filter(kind=DELIVERY_TARGET_KIND, spec__connection_ref__in=reached).update(
        last_observed_at=now, updated_at=now
    )


def _stopped(operation: OperationRequest, result: dict[str, Any]) -> None:
    """End a run whose lease lapsed, or whose worker stopped before it
    reported, as one whose outcome is unknown, whatever the worker said."""

    _end(operation, OperationRequest.State.CANCELLED, {**result, OUTCOME: ended_as(Ending.UNKNOWN)})


def _fail_lapsed_runs(now) -> None:
    """End each lapsed run its manifest does not call safe to repeat.

    A run may have changed machines before its worker stopped, so running it
    again could act twice. It ends cancelled, saved under its own id so each
    ending is an audited row. Its playbook's page says what its retry
    (``OperationManifest.retry``) lets it do next (``RETRY_WORDS``).
    """

    lapsed = (
        OperationRequest.objects.select_for_update()
        .select_related("resource")
        .filter(OPERATION_LAPSE.q(now), action=OperationRequest.Action.RUN)
        .exclude(resource__spec__retry="safe")
        .exclude(result__has_key=HANDOFF)
    )
    for operation in lapsed:
        with own_operation(operation):
            _stopped(operation, {})


def _settle_lapsed_holds(now) -> None:
    """Ask the settling read of each held run its bound has passed, which no
    event woke: it ends the run as that read finds it, or as an unknown
    outcome where it finds nothing (``_settled``), and one that cannot be
    asked ends it so now."""

    for held in held_runs().select_for_update().filter(OPERATION_LAPSE.q(now)):
        try:
            queue_settling(held)
        except PolicyError:
            with own_operation(held):
                _stopped(held, dict(held.result or {}))


def release_lapsed(now) -> None:
    """Put back the work whose lease ran out, or end it if its record is off.

    Asked before every claim, so work nobody is doing never holds a playbook or
    a machine. Claimed work for a switched-off record ends cancelled rather
    than queueing again, and a run is never put back blindly
    (``_fail_lapsed_runs``).
    """

    _fail_lapsed_runs(now)
    _settle_lapsed_holds(now)

    switched_off = Q(resource__in=ManagedResource.objects.filter(enabled=False).values("pk")) & ~Q(
        action=OperationRequest.Action.DELETE
    )
    OperationRequest.objects.filter(OPERATION_LAPSE.q(now)).exclude(result__has_key=HANDOFF).update(
        state=Case(
            When(switched_off, then=Value(OperationRequest.State.CANCELLED)),
            default=Value(OperationRequest.State.QUEUED),
        ),
        completed_at=Case(When(switched_off, then=Value(now)), default=None),
        result=Case(When(switched_off, then=Value(CALLED_OFF, output_field=JSONField())), default=F("result")),
        claimed_by="",
        claimed_at=None,
        lease_expires_at=None,
        claim_attempt="",
    )


def _compatible_operations(operations, capabilities: tuple[tuple[str, str], ...]):
    """The operations one of ``capabilities`` performs. A caller naming none
    is offered none: a claim says what it can do, so a worker never takes
    work only another worker has a handler for."""

    if not capabilities:
        return operations.none()
    predicate = Q()
    for kind, action in capabilities:
        predicate |= Q(resource__kind=kind, action=action)
    return operations.filter(predicate)


def _verification(operation: OperationRequest) -> dict[str, int] | None:
    """The verification policy the operation's action declares, if any.

    A certificate reconcile redeploys and verifies under the renewal policy.
    """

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
    # A run's worker learns what to run from its claim alone: the parameters
    # and hosts it was asked and approved for. A peek leases nothing, so it
    # is told none of it.
    if claimed and operation.action == OperationRequest.Action.RUN:
        pending["input"] = {
            name: value for name, value in (operation.input or {}).items() if name not in (THEN, SETTLES)
        }
    return pending


def peek_next_operation(*, capabilities: tuple[tuple[str, str], ...] = ()) -> dict[str, Any]:
    """Read the next compatible queued operation without leasing it."""
    operations = (
        OperationRequest.objects.select_related("resource")
        .filter(state=OperationRequest.State.QUEUED)
        .order_by("created_at")
    )
    operations = _compatible_operations(operations, capabilities)
    operation = operations.first()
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


def _certificate_expiry(resource: ManagedResource):
    """The provider's public expiry observation, parsed once, preserving UTC."""

    return certificate_expiry(resource.status)


def _automatic_reconcile(resource: ManagedResource) -> tuple[bool, str, str]:
    not_after = resource.status.get("not_after")
    if resource.kind == CERTIFICATE_KIND and not_after and _certificate_expiry(resource) is None:
        return True, "Automatic: the certificate's expiry could not be read.", "invalid-expiry"
    if resource.generation != resource.observed_generation:
        return True, "Automatic: HQ's config for it changed.", "generation"
    problems = holding(resource.conditions, *PROBLEMS)
    if problems:
        # Keyed on what drifted, so a new difference is new work the same day
        # and the same one is acted on once.
        said = "|".join(str(item.get("message", "")) for item in problems)
        digest = hashlib.sha256(said.encode()).hexdigest()[:16]
        return True, "Automatic: it was changed outside HQ.", f"drift-{digest}"
    # No sweep reads it, so the reconcile is what reads it again, once per
    # reading, and the next day again if that one failed.
    provider = PROVIDERS.get(resource.kind)
    if provider is not None and provider.rechecked_every:
        read_at = resource.last_observed_at
        if freshness(resource.kind, read_at).due:
            return True, "Automatic: HQ checks it again on its schedule.", f"recheck-{iso(read_at)}"
    return False, "", ""


def _automatic_renewal(resource: ManagedResource, now) -> tuple[bool, str, str]:
    if resource.kind != CERTIFICATE_KIND:
        return False, "", ""
    expiry = _certificate_expiry(resource)
    if expiry is None:
        return False, "", ""

    if now >= renewal_opens_at(expiry, renewal_window(resource.spec)):
        return True, "Automatic renewal window reached.", resource.status["not_after"]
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


def schedule_automatic_operations(controller_id: str) -> dict[str, Any]:
    """Queue work declared automatic by the validated controller contract."""
    scheduled: list[str] = []
    now = present()
    automatic = enabled_controller_actions(automatic_only=True)
    by_kind: dict[str, list[str]] = {}
    for kind, action in automatic:
        by_kind.setdefault(kind, []).append(action)
    for actions in by_kind.values():
        actions.sort(key=lambda action: action != OperationRequest.Action.RENEW)
    resources = ManagedResource.objects.select_for_update().filter(enabled=True, kind__in=by_kind)
    manages = manages_through()
    for resource in resources:
        if observes_only(resource.kind, resource.spec, manages):
            continue
        selected = next(
            (
                (action, reason, identity)
                for action in by_kind[resource.kind]
                for due, reason, identity in [_automatic_action(resource, action, now)]
                if due
            ),
            None,
        )
        if selected is None:
            continue
        action, reason, identity = selected
        idempotency_key = (
            f"controller:{action}:{resource.pk}:g{resource.generation}:{identity}:{now.date().isoformat()}"
        )[:200]
        operation, created = enqueue(action, partial(_automatic, resource, controller_id, reason), once=idempotency_key)
        if created:
            scheduled.append(str(operation.id))
    # The second source, after the contract-driven pass so anything already
    # queued is deduped by the guards above rather than queued twice.
    repaired = _finding_repairs(controller_id, now)
    return {"ok": True, "scheduled": scheduled, "repaired": repaired}


_ATTEMPT_LENGTH = 64


def _check_lease(lease_seconds: int) -> None:
    if not 30 <= lease_seconds <= 3600:
        raise ValueError("Lease duration must be between 30 and 3600 seconds.")


def _claimable(capabilities: tuple[tuple[str, str], ...], profile: str | None):
    """The queued operations a claim naming ``capabilities`` and ``profile`` is offered, oldest first."""

    operations = (
        OperationRequest.objects.select_related("resource")
        .filter(state=OperationRequest.State.QUEUED)
        .order_by("created_at")
    )
    # The pause and a block stop what an agent already asked for, not only
    # what it asks next. Left queued, so lifting the brake resumes it.
    operations = operations.exclude(agent_access.held_askers())
    operations = _compatible_operations(operations, capabilities)
    if profile is not None:
        operations = operations.exclude(other_profiles(profile))
    return operations


@transaction.atomic
def waiting_profiles(profiles: tuple[str, ...], *, capabilities: tuple[tuple[str, str], ...]) -> list[str]:
    """Which of ``profiles`` has a queued scan or run its worker's claim of
    ``capabilities`` would take (``claimant``), so the host starts only those
    workers. Work whose lease ran out is put back first, as before a claim."""

    release_lapsed(timezone.now())
    queued = _claimable(capabilities, None).order_by().values_list("action", "resource__spec__privilege").distinct()
    due = {claimant(action, privilege) for action, privilege in queued}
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
    operation, contract = _next_resolvable(_claimable(capabilities, profile).select_for_update(skip_locked=True))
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
                "updated_at",
            )
        )
    result = _pending(operation, claimed=True)
    result.update(contract)
    return result


def _next_resolvable(operations):
    """The first queued operation HQ can actually describe, failing the rest.

    A resource whose spec cannot be resolved is not work waiting to happen; it
    is work that cannot be done, and saying so is the only useful thing left.
    Raising would roll back the claim and leave the operation at the head of a
    queue ordered by age, so every later poll would hit it and nothing behind
    it would ever be claimed.
    """

    for operation in operations:
        standing = over_live(operation)
        if standing is UNREAD:
            continue
        if standing:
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


# ``over_live``'s answer for a reconcile whose kind has not been read since it was queued.
UNREAD = "unread"


def over_live(operation: OperationRequest) -> str:
    """Why a reconcile that carries the copy it replaces may not be applied,
    ``UNREAD`` while no read since it was queued can say, or "" when it may.

    The apply writes HQ's whole copy over the live record, so it is held to the
    change that queued it: a live record changed in between would be
    overwritten too, so the reconcile is refused and asked again.
    """

    replaced = (operation.input or {}).get(REPLACES)
    if replaced is None:
        return ""
    resource = operation.resource
    if operation.input.get("generation") != resource.generation:
        return "HQ's copy changed"
    if not read_since(resource.kind, operation.created_at):
        return UNREAD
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
    events: list[dict[str, Any]] | None = None,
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
    if events is not None and (violation := departs("RunProgress", {"events": events})) is not None:
        raise ValueError(violation)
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
def _read_back_lifecycle(operation: OperationRequest) -> None:
    """Ask for a lifecycle operation's kind to be read once it is reported
    done, whatever its outcome. The ask made when it was queued can be
    answered by a sweep already running then, which read the state before
    the operation acted."""

    kind = operation.resource.kind
    if operation.action in LIFECYCLE_VERBS and swept(kind):
        ask(reads=(kind,))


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
    if run != (report.outcome is not None):
        raise ValueError("A run reports how it ended, and nothing else does.")
    if run and (violation := departs("RunOutcome", report.outcome)) is not None:
        raise ValueError(violation)
    if run and report.success != ((report.outcome or {}).get("ending") == Ending.SUCCEEDED):
        raise ValueError("A run succeeded exactly when it ran to the end.")
    if report.stated is not None:
        if not run:
            raise ValueError("Only a run reports what its playbook stated.")
        _hold_stated(operation, report.stated)
    scan = operation.action == OperationRequest.Action.SCAN
    if report.catalog is not None and not scan:
        raise ValueError("Only a scan reports the playbooks it found.")
    if scan and report.status:
        raise ValueError("A scan reports the playbooks it found, never a status for its record.")
    if scan and report.success and report.catalog is None:
        raise ValueError("A scan that succeeded reports the playbooks it found.")

    with own_operation(operation):
        if run:
            return _settle_run(operation, report)
        if scan:
            return _settle_scan(operation, report)
        return _settle_report(operation, report)


def _finish(operation: OperationRequest, report: ControllerReport, result: dict[str, Any]) -> None:
    _end(operation, OperationRequest.State.SUCCEEDED if report.success else OperationRequest.State.FAILED, result)


def _end(operation: OperationRequest, state: str, result: dict[str, Any]) -> None:
    """End ``operation`` in ``state``, said by its one ending row (``work_ended``)
    under the binding in force, so its record is written past its audit signal,
    then followed by what its workflow queues after it (``follow``)."""

    now = timezone.now()
    fields = {"state": state, "result": result, "completed_at": now, "lease_expires_at": None, "claim_attempt": ""}
    OperationRequest.objects.filter(pk=operation.pk).update(**fields, updated_at=now)
    for name, value in {**fields, "updated_at": now}.items():
        setattr(operation, name, value)
    # What a run did, else what the controller said, else the state it ended in.
    outcome = result.get(OUTCOME)
    said = run_said(result) if outcome else str(result.get("message") or "")
    message = said or operation.get_state_display()
    ok = state == OperationRequest.State.SUCCEEDED
    failure = Failure(message=message[:400], kind=str((outcome or {}).get("ending") or result.get("reason") or state))
    seconds = (now - operation.claimed_at).total_seconds() if operation.claimed_at else 0
    work_ended(operation, Outcome(message=message, seconds=seconds, ok=ok, facets=() if ok else (failure,)))
    follow(operation)


def _hold_stated(operation: OperationRequest, stated: dict[str, Any]) -> None:
    """Refuse what a run's playbook stated unless it keeps to ``RunStated``
    and names only the run's own machines.

    So a run states nothing about a machine it was not asked on: a worker,
    even a compromised one, misstates only the machines of the runs it
    claims. Held here as well as at the bridge's door, so a report built
    outside a request keeps to the same bounds.
    """

    violation = departs("RunStated", stated)
    if violation is not None:
        raise ValueError(violation)
    hosts = set((operation.input or {}).get("hosts") or ())
    if any(set(stated.get(stat) or {}) - hosts for stat in ("readings", "preview", HANDOFF)):
        raise ValueError("A run states only what it found on the machines it was run on.")
    if stated.get(HANDOFF) and _settling_timeout(operation) is None:
        raise ValueError("A run hands off only when its playbook names the read that settles it.")
    if _stated_bytes(stated) > limit("StatedBytes", "maxLength"):
        raise ValueError("What the run's playbook stated is larger than the bridge accepts.")


def _stated_bytes(stated: dict[str, Any]) -> int:
    """How many bytes ``stated`` is as ``StatedBytes`` measures it: compact JSON in UTF-8."""

    return len(json.dumps(stated, separators=(",", ":"), ensure_ascii=False).encode())


def _settle_run(operation: OperationRequest, report: ControllerReport) -> dict[str, Any]:
    """Record how a run ended, as evidence on the run alone, struck of
    secrets, beside the tasks its renewals held (``renew_operation``).

    What its playbook stated is struck again here, so one built outside a
    request holds no secret either.
    """

    held = operation.result or {}
    result: dict[str, Any] = {OUTCOME: report.outcome, RUN_EVENTS: list(held.get(RUN_EVENTS) or ())}
    if report.message:
        result[LEFT_OUT] = report.message
    if HANDOFF in held:
        result[HANDOFF] = held[HANDOFF]
    stated = dict(report.stated or {})
    handoff = stated.pop(HANDOFF, None)
    if stated:
        result["stated"] = struck(stated, declared_names())[0]
    ending = (report.outcome or {}).get("ending")
    # Ended as a run whose lease lapsed is (``_fail_lapsed_runs``).
    if ending == Ending.UNKNOWN:
        _stopped(operation, result)
    elif handoff and report.success:
        _hold(operation, {**result, HANDOFF: handoff})
    elif ending == Ending.CANCELLED:
        _end(operation, OperationRequest.State.CANCELLED, result)
    else:
        _finish(operation, report, result)
        if settles := (operation.input or {}).get(SETTLES):
            _settled(str(settles), report)
    return {"ok": True, "operation": serialize_operation(operation)}


def _settling_timeout(operation: OperationRequest) -> int | None:
    """How long a run of ``operation``'s procedure may be held, its
    declaration's timeout, or None where it names no read that settles it."""

    manifest = operation_registry().get(str((operation.input or {}).get("operation", "")))
    return manifest.timeout_seconds if manifest is not None and manifest.settled_by else None


def _hold(operation: OperationRequest, result: dict[str, Any]) -> None:
    """Keep ``operation`` claimed once its playbook handed off to a unit it
    left running, until the read its procedure names settles it
    (``_settled``), bounded by its declaration's timeout from its claim: an
    event on the unit's machine asks that read sooner (``host_work``), and
    the bound asks it once no event did (``_settle_lapsed_holds``). No worker
    renews it. HQ looks once the hold is stored, since the unit may have
    ended before the run reported it."""

    bound = operation.claimed_at + timedelta(seconds=_settling_timeout(operation) or 0)
    OperationRequest.objects.filter(pk=operation.pk).update(
        result=result, lease_expires_at=bound, updated_at=timezone.now()
    )
    operation.result, operation.lease_expires_at = result, bound
    ask(reads=(AUTOMATION_HELD,))


def _settled(held_id: str, report: ControllerReport) -> None:
    """Settle the held run ``held_id`` from the read that settles it, now
    ended: by the readings that read stated on its machines and whether it
    succeeded, as though its own playbook had stated and ended so, so its
    outcome and what follows it are any run's (``_finish``, ``follow``):
    a read whose checks fail what it found fails the run. A read that stated none settles
    nothing, unless the run's bound has passed, which ends it as an unknown
    outcome. What woke HQ to ask is never read."""

    held = held_runs().select_for_update().filter(pk=held_id).first()
    if held is None:
        return
    readings = (report.stated or {}).get("readings")
    with own_operation(held):
        if readings:
            stated = {"readings": readings}
            _settle_run(held, replace(report, observed_generation=held.input.get("generation"), stated=stated))
        elif OPERATION_LAPSE.holds(held, timezone.now()):
            _stopped(held, dict(held.result or {}))


def _settle_scan(operation: OperationRequest, report: ControllerReport) -> dict[str, Any]:
    """Record how a scan ended and, when it read the repository, what it
    proposes. The source's record holds nothing a scan found."""

    result: dict[str, Any] = {"message": report.message, "conditions": report.conditions}
    if report.catalog is not None:
        result["proposal"] = propose(operation, report.catalog).pk
    _finish(operation, report, result)
    return {"ok": True, "operation": serialize_operation(operation)}


def _settle_report(operation: OperationRequest, report: ControllerReport) -> dict[str, Any]:
    """Record what the controller reports of ``operation`` and of its resource."""

    resource = operation.resource
    _finish(
        operation,
        report,
        {"message": report.message, "detail": report.detail, "status": report.status, "conditions": report.conditions},
    )

    resource.conditions = stamped(resource.conditions, report.conditions)
    resource_fields: tuple[str, ...] = ("conditions", "updated_at")
    if report.success:
        resource.last_observed_at = timezone.now()
        resource.observed_generation = report.observed_generation
        resource_fields += ("last_observed_at", "observed_generation")
        # A swept kind's observation is its record, which the read-back's
        # sweep brings (``_read_back_lifecycle``).
        if not observed_by_sweep(resource.kind):
            resource.status = report.status
            resource_fields += ("status",)
    resource.save(update_fields=resource_fields)
    if report.success:
        _confirm_delivery_targets(resource, report.status)
    _read_back_lifecycle(operation)

    if report.success and operation.action == OperationRequest.Action.DELETE:
        # The declaration outlived the thing it described. Keeping it would put
        # a row on the board for something that is no longer anywhere, and the
        # next reconcile would recreate what was just removed.
        #
        # Serialized before the row goes, because the caller is owed the same
        # answer shape for a delete as for anything else. The operations are
        # removed explicitly rather than by loosening the foreign key: PROTECT
        # is what stops an accidental delete elsewhere taking history with it,
        # and this is the one place the removal is deliberate. The audit trail
        # is unaffected: it is written separately, and outlives both.
        answer = {
            "ok": True,
            "operation": serialize_operation(operation),
            "resource": serialize_resource(resource),
            "removed": True,
        }
        OperationRequest.objects.filter(resource=resource).delete()
        # The stored list still holds the record: struck here, where HQ learns
        # it is gone, so no reader of a stored list takes it back on.
        strike_removed(resource.kind, resource.spec)
        resource.delete()
        return answer

    return {
        "ok": True,
        "operation": serialize_operation(operation),
        "resource": serialize_resource(resource),
    }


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
        "observations": {
            kind: reading.provider for kind, reading in sorted(OBSERVATIONS.items()) if reading.provider is not None
        },
        "connection_credentials": sorted(CONNECTION_CREDENTIALS),
        "logging_in": sorted(LOGGING_IN),
        "extensions": [dict(source) for source in admitted_sources()],
        "github_profiles": github_profiles(),
        "github_repositories": github_repositories(),
        "dependency_updates": dependency_updates(),
    }
