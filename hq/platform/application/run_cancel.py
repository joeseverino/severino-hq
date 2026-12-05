"""Cancelling a run nothing has claimed, so it holds nothing more: any
operation on Runs, a playbook's run or work the controller takes, through
the one command. The button each page that shows a run offers for it is
``work_runs.cancel_action``."""

from dataclasses import dataclass
from typing import Annotated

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
lazy from . import approvals
lazy from .automation_sources import PLAYBOOKS
lazy from .controller import release_lapsed
lazy from .resource_operations import RunAsked, operation_asked, serialize_operation
lazy from .work_runs import CANCEL, cancel_authority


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
    principal.require(*cancel_authority(found))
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


def capability_specs() -> tuple[CapabilitySpec, ...]:
    """Cancelling a run, declared with the playbooks it belongs beside."""

    return (
        CapabilitySpec(
            CANCEL,
            "Cancel a run that has not started, a playbook's or work the controller takes, so it holds nothing "
            "more. Send the run's `operation.id`. An agent may cancel only a run it asked for.",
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
        ),
    )
