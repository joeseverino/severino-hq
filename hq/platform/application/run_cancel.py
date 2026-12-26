"""Cancelling a run nothing has claimed, so it holds nothing more: any
operation on Runs, a playbook's run or work the controller takes, through
the one command. The button each page that shows a run offers for it is
``work_runs.cancel_action``."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any

from django.db import transaction
from django.utils import timezone

lazy from hq.domains.control_plane.models import OPERATION_LAPSE, UNENDED, OperationRequest

from . import askers
from .checks import Need, Reading, broken, require
from .command_fields import Describe
from .command_target import Addressed, stored
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .run_outcome import OUTCOME, Ending, ended_as
from .security import Capability, Principal
lazy from . import held_answer
lazy from .automation_sources import PLAYBOOKS
lazy from .controller import release_lapsed
lazy from .instance_rows import CALLED_OFF, REFUSED, go_on, waits
lazy from .resource_operations import RunAsked, end, operation_asked, serialize_operation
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
    return stored(OperationRequest)(str(named.get("operation_id", "")))


def _drawn(named: Mapping[str, Any]) -> OperationRequest | None:
    """The run from one read of every run that has not ended, the only ones a
    list offers this on; one that has ended is read alone, so its press says so."""

    waiting = stored(OperationRequest, state__in=UNENDED)
    return waiting.among(str(named.get("operation_id", ""))) or _run(named)


def _may_cancel(operation: OperationRequest, principal: Principal) -> bool:
    """A person cancels any run they have the authority to ask for. An agent
    cancels only a run it asked for, and another's reads as no run at all."""

    return held_answer.is_no_credential(principal) or askers.asked_it(operation, principal)


def _unclaimed(operation: OperationRequest) -> Reading:
    # A worker whose lease ran out holds nothing (``release_lapsed``).
    held = operation.state == OperationRequest.State.CLAIMED and not OPERATION_LAPSE.holds(operation, timezone.now())
    return Reading.unmet(details={"operation": serialize_operation(operation)}) if held else Reading.met()


def _unended(operation: OperationRequest) -> Reading:
    if operation.state in UNENDED or waits(operation):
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


def cancellable(operation: OperationRequest) -> bool:
    """Whether a cancel would call ``operation`` off as it stands."""

    return broken(CANCELLABLE, operation) is None


@transaction.atomic
def cancel_run(_command: CancelRunCommand, *, principal: Principal, current: OperationRequest) -> RunAsked:
    """Cancel a run nothing has claimed, so it holds nothing more.

    A claimed run is left to its worker, which ends it or lets its lease run
    out, and a lapsed lease holds nothing (``release_lapsed``).
    """

    principal.require(*cancel_authority(current))
    operation = OperationRequest.objects.select_for_update().get(pk=current.pk)
    require(CANCELLABLE, operation)
    # A claim whose lease ran out is put back or ended first, by the rule a
    # claim applies, and one that ends so keeps that ending.
    release_lapsed(timezone.now())
    operation.refresh_from_db()
    if operation.state in UNENDED:
        end(operation, OperationRequest.State.CANCELLED, {OUTCOME: ended_as(Ending.CANCELLED)})
    elif waits(operation):
        go_on(operation, {REFUSED: "Called off", CALLED_OFF: True})
        # Its end was audited as it ended, so this is a change of the row like any other.
        operation.save(update_fields=("result",))
    return operation_asked(operation, queued=False)


def capability_specs() -> tuple[CapabilitySpec, ...]:
    """Cancelling a run, declared with the playbooks it belongs beside."""

    return (
        CapabilitySpec(
            CANCEL,
            "Cancel a run that has not started, a playbook's or work the controller takes, so it holds nothing "
            "more, or one that ended and waits for a check, an approval or another try before its next step. An agent may cancel only a run it asked for.",
            Effect.REMOTE_WRITE,
            # Held to the run's own authority by the handler, which reads the run.
            Capability.READ,
            CancelRunCommand,
            cancel_run,
            addressed=Addressed(
                find=_run,
                missing="No run you may cancel has that id.",
                by=("operation_id",),
                may=_may_cancel,
                shared=_drawn,
            ),
            needs=CANCELLABLE,
            execution_notes=(
                "Find the run, and refuse one you may not ask for, or another agent's.",
                "Mark it cancelled, so nothing runs, and the next run of its playbook or machines takes its turn.",
            ),
            label="Cancel run",
            # Read on a held cancel's card, after "example-agent wants to".
            wants="call off work before a worker starts it",
            reached_from="jobs:list",
            home=PLAYBOOKS,
        ),
    )
