"""Lease and report protocol for the privileged homelab controller."""

import hashlib
import logging
from collections.abc import Mapping
from dataclasses import field, replace
from datetime import datetime, timedelta
from functools import partial
from itertools import chain
from typing import Annotated, Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, Exists, F, OuterRef, Q, QuerySet, Value, When
from django.utils import timezone
from pydantic import MISSING, ConfigDict, Field
from pydantic.dataclasses import dataclass as pydantic_dataclass
lazy from django.conf import settings

from hq.domains.control_plane.connection_kinds import CONNECTION_CREDENTIALS
from hq.domains.control_plane.models import (
    OPERATION_LAPSE,
    Applied,
    ManagedResource,
    OperationHost,
    OperationLease,
    OperationRequest,
)
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.observations.automation import AutomationLoginRecord
from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND, CertificateRenewal
from hq.domains.control_plane.providers import (
    LOGGING_IN,
    PROVIDERS,
    controller_capability_registry,
    enabled_controller_actions,
    observed_by_sweep,
)
from hq.platform.application.json_schemas import POINTER, Int64
from hq.platform.core.attribution import own_operation
from hq.platform.core.lapses import LEASE_SECONDS
lazy from hq.domains.control_plane.bridge_contract import declared_names
lazy from hq.domains.control_plane.provider_adapters.caddy import PublishInput
lazy from hq.domains.control_plane.provider_adapters.declarations import DELIVERY_TARGET_KIND
lazy from hq.domains.control_plane.provider_adapters.github import MergeInput, ProposeInput, SaveInput, WriteInput
lazy from hq.domains.control_plane.provider_adapters.github_account import ACCOUNT_KIND, GitHubGrantKept, GitHubMadeAs
lazy from hq.domains.control_plane.provider_adapters.pocket_id import declared_callbacks
lazy from hq.domains.control_plane.provider_adapters.portainer import StopInput
lazy from hq.domains.control_plane.secret_shapes import struck

from . import agent_access
from .adoption import manages_through, observes_only
from .automation_catalog import SourceCatalog
from .claims import QUEUE_ORDER, Claiming, own_ending, release_lapsed, stopped
from .conditions import DRIFTED, PROBLEMS, Condition, holding, stamped
from .infrastructure import controller_contract, resolved_spec, serialize_resource
from .inventory import keep_stated, read_as, reads_since, strike_removed, tried_since
from .plugin_admission import admitted_sources
from .projection import iso, serialized_reads
from .record_errors import HostRefusal
from .resource_operations import (
    BROKE,
    FOLLOWED,
    REPLACES,
    Prepared,
    answering,
    asked_fields,
    end,
    enqueue,
    follow,
    requeue,
    serialize_operation,
)
from .run_outcome import (
    LEFT_OUT,
    OUTCOME,
    REPORT_AWAITED,
    Ending,
    RunOutcome,
    RunPreview,
    RunStated,
    ended_as,
    hold_preview,
    hold_stated,
)
from .ui import counted
lazy from . import reading_due
lazy from .automation_heads import preview_heads, settled
lazy from .automation_logins import LoginsInput, record_logins
lazy from .automation_runs import RunInput, claimant, other_profiles
lazy from .automation_sources import propose
lazy from .automation_verdict import BEHIND, behind, next_ahead, run_overtaken, waits_for_worker, waits_its_turn
lazy from .cadence import WORKER_WORK, ask, swept
lazy from .certificate_renewal import Certificate
lazy from .certificates import certificate_expires, served
lazy from .containers.standard import docker_carriers
lazy from .dependency_updates import covered
lazy from .findings.derived import auto_remediable
lazy from .landings import landing_body
lazy from .linked_accounts import author, handed, keep_grant
lazy from .moments import today
lazy from .reading_due import Clock, Reach, Row
lazy from .resource_operations import RoutesInput, acting_for
lazy from .run_evidence import RUN_EVENTS, RunEvent, run_events
lazy from .security import CONTROLLER_INTERFACE, Principal, cli_principal
lazy from .sweep_verdict import rechecked

logger = logging.getLogger("severino.operations")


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
    made_as: Annotated[GitHubMadeAs | MISSING, POINTER] = MISSING
    """Whom a change to git was merged on GitHub as; work that merged nothing there reports none."""
    renewal: Annotated[CertificateRenewal | MISSING, POINTER] = MISSING
    """When the certificate it is about is due, whether or not the work succeeded; other work reports none."""
    unreachable: bool = False
    """Nothing answered, so what failed may answer again with nobody acting on it."""
    limited: bool = False
    """Refused only because an allowance is spent, the provider's or HQ's own: the work is queued again for the next
    round of reads instead of ending.
    """


def _confirm_delivery_targets(resource: ManagedResource) -> None:
    """Mark the places a certificate was just verified at as observed.

    No sweep reports a delivery target, so ``confirm_observed`` skips it.
    Reconciling the certificate observes it, a stronger check than any sweep,
    and names each consumer that answered.
    """

    if resource.kind != CERTIFICATE_KIND:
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
        if consumer.get("connection_ref") and consumer.get("name") in answered
    }
    if not reached:
        return
    ManagedResource.objects.filter(kind=DELIVERY_TARGET_KIND, spec__connection_ref__in=reached).update(
        last_observed_at=timezone.now()
    )


def _performs(capabilities: tuple[tuple[str, str], ...]) -> Q:
    """The operations one of ``capabilities`` performs. A caller naming none
    is offered none: a claim says what it can do, so a worker never takes
    work only another worker has a handler for."""

    predicate = Q(pk__isnull=True)
    # A few actions over many kinds, so the database is asked one question for each action.
    for action in dict.fromkeys(action for _kind, action in capabilities):
        predicate |= Q(action=action, resource__kind__in=[kind for kind, each in capabilities if each == action])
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


def _contract(operation: OperationRequest) -> dict[str, Any]:
    """What a worker is handed of ``operation`` beside its row: the record it
    is for, at the generation it was asked on, the one its report names back,
    whatever moved the record while it waited; how to verify it; and its input."""

    pending = controller_contract(operation.resource)
    pending["resource"]["generation"] = operation.input["generation"]
    verification = _verification(operation)
    if verification is not None:
        pending["verification"] = verification
    if operation.resource is not None and operation.resource.renewal is not None:
        pending["renewal"] = operation.resource.renewal
    if operation.resource is not None and operation.resource.callbacks is not None:
        pending["callbacks"] = declared_callbacks(operation.resource)
    # A worker learns what to do from its claim alone: its declared input
    # (the bridge's ``Pending.input``) and nothing else of the row, a run's
    # the parameters and hosts it was asked and approved for, a try of the
    # logins the machines it was asked to try, an approval of routes the routes,
    # a publish, a save, a proposal and a merge what each changes in git and says there.
    inputs: dict[str, Any] = {
        OperationRequest.Action.RUN: RunInput,
        OperationRequest.Action.TRY_LOGINS: LoginsInput,
        OperationRequest.Action.APPROVE_ROUTES: RoutesInput,
        OperationRequest.Action.PUBLISH: PublishInput,
        OperationRequest.Action.SAVE: SaveInput,
        OperationRequest.Action.PROPOSE: ProposeInput,
        OperationRequest.Action.WRITE: WriteInput,
        OperationRequest.Action.MERGE: MergeInput,
    }
    if operation.resource is not None and operation.resource.kind == ACCOUNT_KIND:
        pending["input"] = handed(operation.resource)
    if operation.action == OperationRequest.Action.STOP and operation.resource is not None:
        spec = operation.resource.spec
        pending["input"] = StopInput(carries_docker=(spec.get("host"), spec.get("name")) in docker_carriers())
    if (shape := inputs.get(operation.action)) is not None:
        named = shape.__required_keys__ | shape.__optional_keys__
        pending["input"] = {name: value for name, value in (operation.input or {}).items() if name in named}
        if "body" in named:
            pending["input"]["body"] = landing_body(operation)
            pending["opted_in"] = covered()
            # A proposal merges nothing, so it is handed no one's grant.
            proposes = operation.action in (OperationRequest.Action.PROPOSE, OperationRequest.Action.WRITE)
            if not proposes and (whose := author(acting_for(operation))):
                pending["author"] = whose
    return pending


def _automatic_reconcile(resource: ManagedResource, rechecks: Rechecks) -> tuple[bool, str, str]:
    # No sweep reads it, so the reconcile is what reads it again, once for
    # each time it was last read, whatever else it is asked for.
    row = rechecks.get((resource.kind, resource.key))
    again = f"recheck-{iso(row.tried_at)}" if row and row.tried_at else ""
    if (held := served(resource)) and held.not_after and certificate_expires(resource) is None:
        return True, "Automatic: the certificate's expiry could not be read.", again or "invalid-expiry"
    if held and resource.renewal is None:
        return True, "Automatic: when it renews is not known.", again or "renewal-unknown"
    if resource.applied is Applied.BEHIND:
        return True, "Automatic: HQ's config for it changed.", again or "generation"
    if problems := holding(resource.conditions, *PROBLEMS):
        # Keyed on what drifted, so a new difference is new work the same day
        # and the same one is acted on once until it is due to be read again.
        said = "|".join(str(item.get("message", "")) for item in problems)
        digest = hashlib.sha256(said.encode()).hexdigest()[:16]
        return True, "Automatic: it was changed outside HQ.", again or f"drift-{digest}"
    if row is None:
        return False, "", ""
    why = "Automatic: an event said it changed." if row.asked_at else "Automatic: HQ checks it again on its schedule."
    return True, why, again or "recheck"


def _automatic_renewal(resource: ManagedResource, now) -> tuple[bool, str, str]:
    held = served(resource)
    if held and (opens := Certificate(resource).opens) is not None and now >= opens:
        return True, "Automatic: its renewal is due.", held.not_after
    return False, "", ""


def _automatic_action(
    resource: ManagedResource,
    action: str,
    now,
    rechecks: Rechecks,
) -> tuple[bool, str, str]:
    """Evaluate one declared automatic action without executing it."""

    if action == OperationRequest.Action.RECONCILE:
        return _automatic_reconcile(resource, rechecks)
    if action == OperationRequest.Action.RENEW:
        return _automatic_renewal(resource, now)
    return False, "", ""


def _automatic(resource: ManagedResource, controller_id: str, reason: str) -> Prepared:
    """What the controller queues of its own accord on ``resource``: as itself, toward its declaration."""

    itself = Principal(controller_id, CONTROLLER_INTERFACE, frozenset())
    return resource, asked_fields(itself, reason=reason, generation=resource.generation)


def _finding_repairs(controller_id: str) -> list[str]:
    """Queue repairs for findings the controller contract already runs itself.

    A second source of due work beside `_automatic_action`, which cannot see
    this class of fault: it asks "has the declaration changed, or is something
    reporting broken?" and the failure it misses is the one where nothing
    changed and nothing looked broken. Serialized, so deriving the findings
    holds no writer back and reads each thing once.
    """

    if not settings.SEVERINO_FINDINGS_AUTO_REMEDY:
        return []
    return serialized_reads(partial(_repairs, controller_id))


def _repairs(controller_id: str) -> list[str]:
    queued: list[str] = []
    manages = manages_through()
    for repair in auto_remediable(principal=cli_principal()):
        resource = ManagedResource.objects.select_for_update().filter(key=repair.resource_key, enabled=True).first()
        if resource is None or observes_only(resource.kind, resource.spec, manages):
            continue
        # Keyed on the evidence, not the attempt.
        idempotency_key = f"finding:{repair.rule}:{resource.pk}:g{resource.generation}:{today()}"[:200]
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

# The row of each record due to be read again, by its kind and key.
type Rechecks = Mapping[tuple[str, str], Row]


def _acted_on(resources: QuerySet[ManagedResource]) -> list[ManagedResource]:
    """Those of ``resources`` the controller acts on of its own accord: enabled, and HQ's to change."""

    manages = manages_through()
    return [each for each in resources.filter(enabled=True) if not observes_only(each.kind, each.spec, manages)]


def _rechecks(now: datetime) -> Rechecks:
    """The records only a reconcile reads that are due to be read again ``now``."""

    return {(row.kind, row.subject): row for row in reading_due.due(Reach(frozenset(rechecked())), now)}


def _automatic_due(resources: QuerySet[ManagedResource], now: datetime, rechecks: Rechecks) -> list[Scheduled]:
    """What the controller asks for of its own accord on ``resources`` now,
    ``rechecks`` among it: each record's first due automatic action, a renewal
    before a reconcile."""

    by_kind: dict[str, list[str]] = {}
    for kind, action in enabled_controller_actions(automatic_only=True):
        by_kind.setdefault(kind, []).append(action)
    for actions in by_kind.values():
        actions.sort(key=lambda action: action != OperationRequest.Action.RENEW)
    due: list[Scheduled] = []
    for resource in _acted_on(resources.filter(kind__in=by_kind)):
        for action in by_kind[resource.kind]:
            asked, reason, identity = _automatic_action(resource, action, now, rechecks)
            if asked:
                key = f"controller:{action}:{resource.pk}:g{resource.generation}:{identity}:{today()}"
                due.append((resource, action, reason, key[:200]))
                break
    return due


def _sync_rechecks() -> None:
    """A row for each record its reconcile reads again, so none is asked for that no pass would answer."""

    automatic = {kind for kind, action in enabled_controller_actions(automatic_only=True) if action == "reconcile"}
    records = _acted_on(ManagedResource.objects.filter(kind__in=rechecked().keys() & automatic))
    for kind, every in rechecked().items():
        read = {each.key: each.last_observed_at for each in records if each.kind == kind}
        for key in reading_due.sync(kind, read):
            # One HQ has read already is due an interval after that.
            if at := read[key]:
                reading_due.settle(reading_due.of(kind, (key,)), at, at + every)


def _answered(
    resources: QuerySet[ManagedResource], now: datetime, rechecks: Rechecks
) -> list[tuple[Scheduled, OperationRequest | None]]:
    """The automatic work due on ``resources`` now, each with the operation
    that already answers it (``resource_operations.answering``), None for none."""

    due = _automatic_due(resources, now, rechecks)
    answered = answering((resource, action, key) for resource, action, _reason, key in due)
    return [(each, answered.get(each[3])) for each in due]


def schedules() -> list[Scheduled]:
    """What the controller's schedule would queue now: its automatic work
    that no operation already answers.
    A pass is due for it (``cadence.pass_due``) exactly when the schedule
    would queue it, so work held or ended at its key rings nothing."""

    now = timezone.now()
    return [each for each, work in _answered(ManagedResource.objects.all(), now, _rechecks(now)) if work is None]


def doing_itself(resources: QuerySet[ManagedResource]) -> frozenset[str]:
    """The keys of ``resources`` whose automatic work is due on the schedule,
    queued or under way: what HQ is still doing about them itself, which a
    finding leaves to it until that work has ended. A look on the clock at
    what stands as declared does nothing about it, so none is counted, and a
    finding never rests on the rows each pass moves."""

    due = _answered(resources, timezone.now(), {})
    return frozenset(each[0].key for each, work in due if work is None or not work.completed_at)


def schedule_automatic_operations(controller_id: str) -> dict[str, Any]:
    """Queue work declared automatic by the validated controller contract."""
    scheduled: list[str] = []
    now = timezone.now()
    with transaction.atomic():
        _sync_rechecks()
        for resource, action, reason, key in _automatic_due(
            ManagedResource.objects.select_for_update(), now, _rechecks(now)
        ):
            operation, created = enqueue(action, partial(_automatic, resource, controller_id, reason), once=key)
            if created:
                scheduled.append(str(operation.id))
    # The second source, after the contract-driven pass so anything already
    # queued is deduped by the guards above rather than queued twice.
    repaired = _finding_repairs(controller_id)
    return {"ok": True, "scheduled": scheduled, "repaired": repaired}


_ATTEMPT_LENGTH = 64
# Marks the result of work a spent allowance refused, queued again (``_next_round``).
LIMITED = "limited"


def _check_lease(lease_seconds: int) -> None:
    if not 30 <= lease_seconds <= 3600:
        raise ValueError("Lease duration must be between 30 and 3600 seconds.")


def claimable(capabilities: tuple[tuple[str, str], ...], profile: str | None = None):
    """The queued operations a claim naming ``capabilities`` and ``profile`` is
    offered, in the queue's order (``QUEUE_ORDER``): what a claim takes, and what makes a pass due
    (``cadence.pass_due``)."""

    operations = (
        OperationRequest.objects.select_related("resource")
        .filter(state=OperationRequest.State.QUEUED)
        .order_by(*QUEUE_ORDER)
    )
    for hold, _said in _holds(capabilities, agent_access.held_askers()):
        operations = operations.exclude(hold)
    if profile is not None:
        operations = operations.exclude(other_profiles(profile))
    return operations


def held(operations: QuerySet[OperationRequest]) -> dict[str, str]:
    """Why each of ``operations`` that is queued waits, by id: no claim is
    offered it, or its worker is at a run; one a claim takes is absent. What
    waits behind a run names it."""

    stopped = agent_access.held_askers(drawn=True)
    holds = (*_holds((*enabled_controller_actions(), *WORKER_WORK), stopped), (waits_for_worker(), BEHIND))
    said = Case(*(When(hold, then=Value(words)) for hold, words in holds), default=Value(""))
    queued = operations.filter(state=OperationRequest.State.QUEUED).annotate(held=said, behind=next_ahead(stopped))
    # One a claim takes is dropped here: filtered out in SQL, every rule would be asked of each row twice.
    found = [row for row in queued.values_list("pk", "held", "behind") if row[1]]
    ahead = OperationRequest.objects.in_bulk({run for _pk, words, run in found if words == BEHIND})
    return {str(pk): behind(ahead[run]) if words == BEHIND else words for pk, words, run in found}


def _holds(capabilities: tuple[tuple[str, str], ...], stopped: Q) -> tuple[tuple[Q, str], ...]:
    """What keeps queued work from a claim naming ``capabilities``, each
    with what a page says of the work it holds."""

    return (
        # The pause and a block stop what an agent already asked for, not only
        # what it asks next. Left queued, so lifting the brake resumes it.
        (stopped, "Waiting: the agent that asked is paused or blocked."),
        (waits_its_turn(stopped), BEHIND),
        (_awaiting_read(), "Checking its record first."),
        (_awaiting_round(), "Rate limited. Waiting to retry."),
        (~_performs(capabilities), "No controller available."),
    )


def _awaiting_read() -> Q:
    """A reconcile that applies only over a live record read since it was
    queued (``over_live``), while no read has come. The read asked for as it
    was queued comes due on its own (``reading_due``), and the pass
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
    workers. Work whose lease ran out is put back first, as before a claim.

    The host asks as a pass starts and none is under way, so a claimed run's
    worker died: it starts too, for the report its journal holds, as does
    one whose run HQ gave up on within ``REPORT_AWAITED``."""

    now = timezone.now()
    release_lapsed(now)
    unreported = OperationRequest.objects.filter(action=OperationRequest.Action.RUN, claim_attempt__gt="").filter(
        Q(state=OperationRequest.State.CLAIMED) | Q(updated_at__gt=now - REPORT_AWAITED)
    )
    work = (
        rows.order_by().values_list("resource__spec__privilege", flat=True)
        for rows in (claimable(capabilities), unreported)
    )
    due = {claimant(privilege) for privilege in chain.from_iterable(work)}
    return [profile for profile in profiles if profile in due]


@transaction.atomic
def claim_next_operation(
    controller_id: str,
    *,
    lease_seconds: int = LEASE_SECONDS,
    capabilities: tuple[tuple[str, str], ...],
    attempt: str = "",
    profile: str | None = None,
) -> dict[str, Any]:
    """Lease the next queued operation one of ``capabilities`` performs,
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
    claiming = Claiming(controller_id, profile, attempt) if profile is not None and attempt else None
    release_lapsed(now, claiming=claiming)
    if attempt:
        held = (
            OperationRequest.objects.select_related("resource")
            .filter(state=OperationRequest.State.CLAIMED, claimed_by=controller_id, claim_attempt=attempt)
            .exclude(OPERATION_LAPSE.q(now))
            .first()
        )
        if held is not None:
            return _claimed(held, _contract(held))
    operation, contract = _next_resolvable(claimable(capabilities, profile).select_for_update(skip_locked=True))
    if operation is None:
        return {"ok": True, "operation": None}
    operation.state = OperationRequest.State.CLAIMED
    operation.claimed_by = controller_id
    operation.claimed_at = now
    operation.lease = OperationLease.objects.create(expires_at=now + timedelta(seconds=lease_seconds))
    operation.claim_attempt = attempt
    operation.attempt_count += 1
    with own_operation(operation):
        operation.save(
            update_fields=(
                "state",
                "claimed_by",
                "claimed_at",
                "lease",
                "claim_attempt",
                "attempt_count",
            )
        )
    # What its workflow asks for as it starts is a side effect of the claim,
    # run once the claim commits, so nothing it raises takes the claim back.
    transaction.on_commit(partial(_started, operation), robust=True)
    return _claimed(operation, contract)


def _claimed(operation: OperationRequest, contract: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "operation": serialize_operation(operation), **contract}


def _started(operation: OperationRequest) -> None:
    with own_operation(operation):
        follow(operation)


def _next_resolvable(operations):
    """The first queued operation HQ can actually describe and that may still
    be done as it was asked, failing the rest.

    A resource whose spec cannot be resolved is not work waiting to happen; it
    is work that cannot be done, and saying so is the only useful thing left.
    Raising would roll back the claim and leave the operation at the head of a
    queue ordered by age, so every later poll would hit it and nothing behind
    it would ever be claimed.
    """

    for operation in operations:
        if standing := run_overtaken(operation) or over_live(operation):
            with own_operation(operation):
                end(operation, OperationRequest.State.FAILED, _unstarted(operation, standing, DRIFTED))
            continue
        try:
            return operation, _contract(operation)
        except (HostRefusal, ValueError) as refused:
            why = str(refused)
        except Exception:
            logger.exception("Work could not be described to its worker.", extra={"event": "work.claim.failed"})
            why = BROKE
        with own_operation(operation):
            end(operation, OperationRequest.State.FAILED, _unstarted(operation, why, "Unresolvable"))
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


def _leased(operation_id: str, controller_id: str, *, or_cancelled: bool = False) -> OperationRequest:
    """The operation ``controller_id`` claimed, its row locked; or one
    cancelled, which no one holds, where ``or_cancelled``.

    A lease that ran out is still its claimant's until another claims the
    work, as Kubernetes' leader election has it: a run HQ ended for it is
    the claimant's to report (``resource_operations.end``)."""

    try:
        claims = OperationRequest.objects.select_for_update().select_related("resource")
        operation = claims.get(pk=operation_id)
    except (OperationRequest.DoesNotExist, ValueError, ValidationError) as exc:
        raise ValueError(f"Operation {operation_id!r} was not found.") from exc
    if operation.claimed_by and operation.claimed_by != controller_id:
        raise ValueError("Operation is leased by a different controller.")
    # Only an ending its lapse brought keeps the claim's name (``resource_operations.end``).
    lapsed = operation.completed_at is not None and operation.claim_attempt
    given_up = lapsed or (or_cancelled and operation.state == OperationRequest.State.CANCELLED)
    if operation.state != OperationRequest.State.CLAIMED and not given_up:
        raise ValueError(f"Operation is {operation.state!r}, not claimed.")
    return operation


def _stop(reason: str, lease_expires_at=None) -> dict[str, Any]:
    return {
        "ok": True,
        "continue": False,
        "reason": reason,
        "lease_expires_at": iso(lease_expires_at),
    }


def _going(lease_expires_at=None) -> dict[str, Any]:
    return {"ok": True, "continue": True, "reason": "", "lease_expires_at": iso(lease_expires_at)}


@transaction.atomic
def renew_operation(
    operation_id: str,
    *,
    controller_id: str,
    lease_seconds: int = LEASE_SECONDS,
    events: list[RunEvent] | None = None,
    status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extend the lease the claimant holds, hold a run's tasks so far, and say whether it may go on.

    Only the claimant renews. ``continue`` is false once its asker is paused
    or blocked or the operation was cancelled; the lease is still extended so
    the worker can report. A run HQ ended as its lease ran out goes on, since
    stopping it leaves a machine half changed. No audit row: a row per
    renewal would bury the claim and the outcome.

    ``events``, a run's tasks so far (``RunProgress``), replace what the lease
    held of them, so a renewal sent twice holds the same. They are the
    run's one record of its tasks: only the claimant writes them, while its
    lease holds, within the contract's bounds and struck at the bridge's door,
    and each carries only the four fields the worker keeps of a task.
    ``status``, what any other action reached so far as its report will say
    it, replaces what the lease held of it. A renewal writes the lease alone (``OperationLease``).
    """

    _check_lease(lease_seconds)
    if not controller_id:
        raise ValueError("A renewal names the controller making it.")
    now = timezone.now()
    operation = _leased(operation_id, controller_id, or_cancelled=True)
    if operation.state == OperationRequest.State.CANCELLED:
        return _going() if operation.claim_attempt else _stop("Cancelled")
    expires = now + timedelta(seconds=lease_seconds)
    if events is not None and operation.action != OperationRequest.Action.RUN:
        raise ValueError("Only a run reports events.")
    OperationLease.objects.filter(operation=operation).update(
        expires_at=expires,
        **({} if events is None else {"events": events}),
        **({} if status is None else {"status": status}),
    )
    held = OperationRequest.objects.filter(pk=operation.pk).filter(agent_access.held_askers()).exists()
    if held:
        return _stop("Held", expires)
    return _going(expires)


def _read_back(action: str, kind: str) -> None:
    """Ask for ``kind`` to be read once a followed ``action`` on it is reported
    done, whatever its outcome, so the press that follows it settles on that
    read. The ask made when it was queued can be answered by a sweep already
    running then, which read the state before the operation acted."""

    if action in FOLLOWED and swept(kind):
        ask(reads=(kind,))


@transaction.atomic
def report_operation(
    operation_id: str,
    report: ControllerReport,
    *,
    controller_id: str,
) -> dict[str, Any]:
    # Held to the bridge's secret door (``secret_shapes``) before it arrives.
    operation = _leased(operation_id, controller_id)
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
        hold_stated(operation.input.get("hosts") or (), report.stated)
    if report.preview is not MISSING:
        hold_preview(operation.input.get("hosts") or (), report.preview)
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


@transaction.atomic
def take_grant(operation_id: str, kept: GitHubGrantKept, *, controller_id: str) -> str:
    """Keep a person's GitHub grant as the work ``controller_id`` holds made
    it, and as that work's act; why not, in a sentence, where HQ does not."""

    with own_operation(operation := _leased(operation_id, controller_id)):
        return keep_grant(operation, kept)


def _finish(operation: OperationRequest, report: ControllerReport, result: dict[str, Any]) -> None:
    end(operation, OperationRequest.State.SUCCEEDED if report.success else OperationRequest.State.FAILED, result)


def _settle_run(operation: OperationRequest, report: ControllerReport, outcome: RunOutcome) -> dict[str, Any]:
    """Record how a run ended, as evidence on the run, struck of secrets,
    beside the tasks its renewals held (``renew_operation``), and keep each
    reading it stated that a run reads (``inventory.keep_stated``), and what
    it wrote of each machine's changes on that machine's row of the run
    (``OperationHost.preview``).

    What its playbook stated and wrote is struck again here, so one built
    outside a request holds no secret either.
    """

    result: dict[str, Any] = {OUTCOME: outcome, RUN_EVENTS: list(run_events(operation))}
    if report.message:
        result[LEFT_OUT] = report.message
    if report.stated is not MISSING:
        result["stated"] = struck(report.stated, declared_names())[0]
        # A late report's were read before HQ gave the run up.
        read_at = operation.completed_at or timezone.now()
        if refused := keep_stated(result["stated"].get("readings") or {}, read_at=read_at):
            misfit = f"{counted(refused, 'reading it stated is', 'readings it stated are')} not the shape HQ reads."
            result[LEFT_OUT] = " ".join(filter(None, (report.message, misfit)))
    if report.preview is not MISSING:
        # Each text struck alone, so no machine's name reads as a secret's.
        for host, text in report.preview.items():
            OperationHost.objects.filter(operation=operation, host=host).update(preview=struck(text)[0])
    ending = outcome["ending"]
    # Ended as a run whose lease lapsed is (``claims.release_lapsed``).
    if ending == Ending.UNKNOWN:
        stopped(operation, result)
    elif ending == Ending.CANCELLED:
        end(operation, OperationRequest.State.CANCELLED, result)
    else:
        _finish(operation, report, result)
    return {"ok": True, "operation": serialize_operation(operation)}


def _settle_scan(operation: OperationRequest, report: ControllerReport) -> dict[str, Any]:
    """Record how a scan ended and, when it read the repository, what it
    proposes. The source's record holds nothing a scan found."""

    result: dict[str, Any] = {"message": report.message, "conditions": report.conditions}
    if report.catalog is not MISSING:
        result["proposal"] = propose(operation, dict(report.catalog)).pk
        # The head's files are known now, and so whether it changes what a playbook previews.
        preview_heads()
        settled()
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
    if report.success and (own := own_ending(operation)):
        # Its worker read the container it stopped, which HQ runs again since.
        report = replace(report, message=own, conditions=[])
    result = {
        "message": report.message,
        "detail": report.detail,
        "status": report.status,
        "conditions": report.conditions,
        "changed": report.changed,
        **({"made_as": report.made_as} if report.made_as is not MISSING else {}),
    }
    resource = operation.resource
    if resource is None:
        _finish(operation, report, result)
        return {"ok": True, "operation": serialize_operation(operation)}

    if every := rechecked().get(resource.kind):
        began, row = operation.claimed_at or timezone.now(), reading_due.of(resource.kind, (resource.key,))
        if report.success:
            reading_due.settle(row, began, began + every)
        else:
            # What was refused is work somebody acts on, so its clock tries it no sooner.
            soonest = reading_due.RETRY_SOONEST if report.unreachable else every
            reading_due.failed(row, began, Clock(every), soonest=soonest)
    resource.conditions = stamped(resource.conditions, report.conditions)
    resource_fields: tuple[str, ...] = ("conditions",)
    if report.renewal is not MISSING:
        resource.renewal = report.renewal.model_dump()
        resource_fields += ("renewal",)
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
    found = serialize_resource(resource)
    # After what it says of the record, which goes with the work where it stood only for it.
    _finish(operation, report, result)
    _read_back(operation.action, resource.kind)

    answer = {"ok": True, "operation": serialize_operation(operation), "resource": found}
    if report.success and operation.action == OperationRequest.Action.DELETE:
        # The declaration outlived the thing it described. Keeping it would put
        # a row on the board for something that is no longer anywhere, and the
        # next reconcile would recreate what was just removed. Its earlier
        # operations go with it, since nothing else is about them. The one
        # that removed it answers whoever asked it, and stays with its record
        # unset, as ``infrastructure.release_anchor`` leaves one; the audit trail is written
        # separately, and outlives them all.
        OperationRequest.objects.filter(resource=resource).exclude(pk=operation.pk).delete()
        # The stored list still holds the record: struck here, where HQ learns
        # it is gone, so no reader of a stored list takes it back on.
        strike_removed(resource.kind, resource.spec)
        resource.delete()
        return {**answer, "removed": True}
    return answer


def _next_round(operation: OperationRequest, report: ControllerReport) -> dict[str, Any]:
    """Give back a rate-limited claim. Only work still allowed may wait for another round."""

    requeue(operation, {"message": report.message, "detail": report.detail, LIMITED: True})
    return {"ok": True, "operation": serialize_operation(operation)}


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
    }
