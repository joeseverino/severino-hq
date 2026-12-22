"""Cancelling a run nothing has claimed, so it holds nothing more: any
operation on Runs, a playbook's run or work the controller takes, through
the one command. The button each page that shows a run offers for it is
``work_runs.cancel_action``."""

from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Annotated, Any

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone

lazy from hq.domains.control_plane.models import OPERATION_LAPSE, UNENDED, OperationRequest

from .checks import Need, Reading, require
from .command_fields import Describe
from .command_target import Addressed
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .run_outcome import OUTCOME, Ending, ended_as
from .security import Capability, Principal
lazy from . import held_answer
lazy from .automation_sources import PLAYBOOKS
lazy from .controller import release_lapsed
lazy from .resource_operations import RunAsked, cancel_waiting, operation_asked, serialize_operation
lazy from .work_runs import CANCEL, cancel_authority


@dataclass(frozen=True, slots=True)
class CancelRunCommand:
    """The run to cancel, by its operation id."""

    operation_id: Annotated[
        str,
        Describe(
            api="The run to cancel. Its `operation.id`, from the answer that queued it, or its held request's `operation` once approved.",
        ),
    ]


def _run(named: Mapping[str, Any]) -> OperationRequest | None:
    with suppress(ValueError, DjangoValidationError):
        if operation_id := named.get("operation_id"):
            return OperationRequest.objects.select_related("resource").filter(pk=operation_id).first()
    return None


def _may_cancel(operation: OperationRequest, principal: Principal) -> bool:
    """A person cancels any run they have the authority to ask for. An agent
    cancels only a run it asked for, and another's reads as no run at all."""

    return held_answer.reads_every_hold(principal) or _asked_it(operation, principal)


def _unclaimed(operation: OperationRequest) -> Reading:
    # A worker whose lease ran out holds nothing (``release_lapsed``).
    held = operation.state == OperationRequest.State.CLAIMED and not OPERATION_LAPSE.holds(operation, timezone.now())
    return Reading.unmet(details={"operation": serialize_operation(operation)}) if held else Reading.met()


def _unended(operation: OperationRequest) -> Reading:
    if operation.state in UNENDED:
        return Reading.met()
    return Reading.unmet(
        detail=f"This run already ended: {operation.get_state_display().lower()}",
        details={"operation": serialize_operation(operation)},
    )


# What a run must be to be cancelled.
CANCELLABLE = (
    Need(
        "run-unclaimed", _unclaimed, "A worker started this run, so it runs until it ends or the worker stops reporting"
    ),
    Need("run-unended", _unended, "This run already ended"),
)


def _asked_it(operation: OperationRequest, principal: Principal) -> bool:
    return (operation.requested_actor, operation.requested_interface, operation.requested_person_key) == (
        principal.actor,
        principal.interface,
        principal.person_key,
    )


@transaction.atomic
def cancel_run(_command: CancelRunCommand, *, principal: Principal, current: OperationRequest) -> RunAsked:
    """Cancel a run nothing has claimed, so it holds nothing more.

    A claimed run is left to its worker, which ends it or lets its lease run
    out, and a lapsed lease holds nothing (``release_lapsed``).
    """

    principal.require(*cancel_authority(current))
    # A claim whose lease ran out is put back or ended first, by the rule a claim applies.
    release_lapsed(timezone.now())
    operation = OperationRequest.objects.select_for_update().select_related("resource").get(pk=current.pk)
    require(CANCELLABLE, operation)
    cancel_waiting(operation, {OUTCOME: ended_as(Ending.CANCELLED)}, now=timezone.now())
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
            addressed=Addressed(
                find=_run, missing="No run you may cancel has that id.", by=("operation_id",), may=_may_cancel
            ),
            needs=CANCELLABLE,
            execution_notes=(
                "Find the run, and refuse one you may not ask for, or another agent's.",
                "Mark it cancelled, so nothing runs, and the next run of its record or machines can be asked.",
            ),
            label="Cancel run",
            # Read on a held cancel's card, after "example-agent wants to".
            wants="call off work before a worker starts it",
            reached_from="jobs:list",
            home=PLAYBOOKS,
        ),
    )
