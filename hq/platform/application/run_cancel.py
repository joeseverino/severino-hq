"""Cancelling a run nothing has claimed, so it holds nothing more: any
operation on Runs, a playbook's run or work the controller takes, through
the one command, and the button every page that shows a run offers for it."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Annotated, Any

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone

lazy from hq.domains.control_plane.models import OperationRequest

from .command_fields import Describe
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .record_errors import PolicyError, RecordNotFound
from .run_outcome import OUTCOME, Ending, ended_as
from .security import Capability, Principal
lazy from . import approvals, pages
lazy from .automation_runs import run_authority
lazy from .automation_sources import PLAYBOOKS
lazy from .capabilities import capability_spec
lazy from .controller import release_lapsed
lazy from .resource_operations import ACTION_CAPABILITY, RunAsked, operation_asked, serialize_operation
lazy from .work_runs import RUN, WorkRun

if TYPE_CHECKING:
    from .pages import PageAction


CANCEL = "automation.run.cancel"


def _authority(kind: str, playbook: str, effect: str) -> tuple[Capability | str, ...]:
    """What asking for a run takes, and so what cancelling it does: a
    playbook's run its effect's, any other the command that asks for its
    action (``kind``), and work no command asks for, as a scan, what a run
    that changes something takes."""

    spec = None if playbook else capability_spec(ACTION_CAPABILITY.get(kind, ""))
    if spec is None:
        return (run_authority(effect),)
    required = spec.required_capability
    return required if isinstance(required, tuple) else (required,)


def _named(operation: OperationRequest) -> tuple[str, str, str]:
    """An operation as a row of Runs names it for cancelling: its action, its playbook and its effect."""

    playbook = (
        str((operation.input or {}).get("operation") or "") if operation.action == OperationRequest.Action.RUN else ""
    )
    effect = str((operation.resource.spec or {}).get("effect", "")) if operation.resource else ""
    return operation.action, playbook, effect


@dataclass(frozen=True, slots=True)
class CancelRunCommand:
    """The run to cancel, by its operation id."""

    operation_id: Annotated[
        str,
        Describe(
            "The run to cancel.",
            api="Its `operation.id`, from the answer that queued it, or its held request's `operation` once approved.",
        ),
    ]


def _cancellable(operation_id: str, principal: Principal) -> OperationRequest:
    """The run ``principal`` may cancel, locked, else a refusal.

    A person cancels any run they have the authority to ask for. An agent
    cancels only a run it asked for, and another's reads as no run at all.
    """

    try:
        found = OperationRequest.objects.select_for_update().select_related("resource").filter(pk=operation_id).first()
    except ValueError, DjangoValidationError:
        found = None
    if found is not None and not approvals.reads_every_hold(principal) and not _asked_it(found, principal):
        found = None
    if found is None:
        raise RecordNotFound("No run you may cancel has that id.")
    principal.require(*_authority(*_named(found)))
    return found


def _asked_it(operation: OperationRequest, principal: Principal) -> bool:
    return (operation.requested_actor, operation.requested_interface, operation.requested_person_key) == (
        principal.actor,
        principal.interface,
        principal.person_key,
    )


@transaction.atomic
def cancel_run(command: CancelRunCommand, *, principal: Principal) -> RunAsked:
    """Cancel a run nothing has claimed, so it holds nothing more.

    A claimed run is left to its worker, which ends it or lets its lease run
    out, and a lapsed lease holds nothing (``release_lapsed``).
    """

    # A claim whose lease ran out is put back or ended first, by the rule a claim applies.
    release_lapsed(timezone.now())
    operation = _cancellable(command.operation_id, principal)
    if operation.state == OperationRequest.State.CLAIMED:
        raise PolicyError(
            "A worker started this run, so it runs until it ends or the worker stops reporting.",
            details={"operation": serialize_operation(operation)},
        )
    if operation.state != OperationRequest.State.QUEUED:
        raise PolicyError(
            f"This run already ended: {operation.get_state_display().lower()}.",
            details={"operation": serialize_operation(operation)},
        )
    operation.state = OperationRequest.State.CANCELLED
    operation.completed_at = timezone.now()
    operation.result = {OUTCOME: ended_as(Ending.CANCELLED)}
    operation.save(update_fields=("state", "completed_at", "result", "updated_at"))
    return operation_asked(operation, queued=False)


def cancel_action(
    operation_id: str, kind: str, playbook: str, state: str, effect: str, principal: Principal
) -> PageAction | None:
    """The button that cancels the run ``operation_id`` names, of action
    ``kind`` (its playbook ``playbook`` and effect ``effect`` for a playbook's
    run), posting its id: one nothing has claimed, for a person who may ask
    for it themselves; None otherwise."""

    if not (
        state == OperationRequest.State.QUEUED
        and approvals.reads_every_hold(principal)
        and principal.permits(Capability.READ, *_authority(kind, playbook, effect))
    ):
        return None
    return pages.PageAction.post(CANCEL, sends={"operation_id": operation_id})


def operation_cancel(operation: OperationRequest, principal: Principal | None) -> PageAction | None:
    """``cancel_action`` of an operation already read, for a ``principal`` who may."""

    return (
        None if principal is None else cancel_action(str(operation.pk), *_named(operation), operation.state, principal)
    )


def holder_cancel(holding: dict[str, Any], principal: Principal | None) -> PageAction | None:
    """The button that cancels the run in the way, read as it stands now, for a ``principal`` who may."""

    holder = OperationRequest.objects.select_related("resource").filter(pk=holding.get("id")).first()
    return None if holder is None else operation_cancel(holder, principal)


def listed_with_actions(runs: Iterable[WorkRun], principal: Principal) -> list[WorkRun]:
    """``runs`` each with what ``principal`` may do to it where it is listed."""

    return [
        replace(run, actions=(action,))
        if run.source == RUN
        and (action := cancel_action(run.id, run.kind, run.procedure, run.state, run.effect, principal))
        else run
        for run in runs
    ]


def cancel_spec() -> CapabilitySpec:
    return CapabilitySpec(
        CANCEL,
        "Cancel a run that has not started, a playbook's or work the controller takes, so it holds nothing more. "
        "Send the run's `operation.id`. An agent may cancel only a run it asked for.",
        Effect.REMOTE_WRITE,
        # Held to the run's own authority by the handler, which reads the run.
        Capability.READ,
        CancelRunCommand,
        cancel_run,
        execution_notes=(
            "Find the run, and refuse one you may not ask for, or another agent's.",
            "Refuse a run a worker has started: it runs until it ends or the worker stops reporting.",
            "Mark it cancelled, so nothing runs, and the next run of its record or machines can be asked.",
        ),
        label="Cancel run",
        # Read on a held cancel's card, after "example-agent wants to".
        wants="call off work before a worker starts it",
        reached_from="jobs:list",
        home=PLAYBOOKS,
    )
