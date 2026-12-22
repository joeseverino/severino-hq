"""Work asked for that no other workflow takes, filed under its own id
(``instances.file_in``): a held request's approval, then the work its call
queued; or work a person or an agent asked that nobody had to approve, its
run alone."""

from dataclasses import dataclass
from typing import Any

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .asks import FAILED, IDLE, RUNNING, decided, waits_for_person
from .sequence_steps import PERSON
from .sequences import Example, Holds, Read, SequenceSpec, StepSpec
lazy from .approval_review import title, titled
lazy from .work_runs import operation_name, standing

# The workflow's name, which its instances are filed under.
NAME = "change"


@dataclass(frozen=True, slots=True)
class Change:
    """A held request no other workflow takes, and the newest work its call
    queued once approved; or, with no request, work asked that needed none."""

    held: ApprovalRequest | None
    work: OperationRequest | None = None


def _approval(change: Change) -> Read | None:
    held = change.held
    if held is None:
        return None
    pending = held.state == ApprovalRequest.State.PENDING
    return Read(waits_for_person(held) if pending else decided(held), held=str(held.pk))


def _run(change: Change) -> Read | None:
    return Read(standing(change.work)) if change.work is not None else None


DECISION = StepSpec("Approval", _approval, PERSON)
RUN = StepSpec("Run", _run, HOST, asked=PERSON)


def _changes(holds: Holds) -> dict[str, Change]:
    """Each change that waits for a person, its request among ``holds``, by
    that request's id, and each open one with work, by its own key. Work
    another workflow files is never filed here (``instances.file_in``)."""

    moved = {key: _change(row, None) for key, row in CHANGE.open().items() if row.runs}
    return {key: Change(held) for key, held in holds.items()} | {key: each for key, each in moved.items() if each}


def _change(row: WorkflowInstance, held: ApprovalRequest | None) -> Change | None:
    """The change ``row`` is: its newest work and the request it was approved in, else ``held``."""

    if row.runs:
        return Change(row.runs[0].approval, row.runs[0])
    return Change(held) if held is not None else None


def _about(change: Change) -> str:
    """What the change is and where, in the words its request's page says it."""

    if change.held is not None:
        return title(change.held)
    work = change.work
    return titled(operation_name(work), (work.input or {}).get("hosts") or ()) if work is not None else ""


# The example estate's agent's package upgrade, approved (``example_estate.automation.approved_held``).
_UPGRADE = "bbd3eddd-0c8c-5bd5-8bab-aa05ef2607f6"

CHANGE = SequenceSpec(
    NAME,
    (DECISION, RUN),
    about=_about,
    subjects=_changes,
    asks=True,
    reads=_change,
    examples={
        "asked": Example("held-run-asked", _UPGRADE, DECISION, IDLE, DECISION, row="approve"),
        "running": Example("held-run-running", _UPGRADE, RUN, RUNNING, row="waiting"),
        "failed": Example("held-run-failed", _UPGRADE, RUN, FAILED, row="yours"),
        "done": Example("held-run-done", _UPGRADE, row="yours"),
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflow work asked in no other goes through."""

    return (CHANGE,)
