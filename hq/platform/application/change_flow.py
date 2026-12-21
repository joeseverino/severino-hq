"""Work asked for that no other workflow takes, filed under its own id
(``instances.file_in``): a held request's approval, then the work its call
queued; or work a person or an agent asked that nobody had to approve, its
run alone."""

from dataclasses import dataclass, replace
from typing import Any

from hq.domains.control_plane.models import OPERATION_LAPSE, ApprovalRequest, Filing, OperationRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .asks import DONE, FAILED, IDLE, RUNNING, Standing
from .instances import current_work
from .routes import reverse
from .sequences import PERSON, Example, Holds, Read, SequenceSpec, StepSpec
lazy from .approval_review import title, titled
lazy from .derivations import as_of
lazy from .run_evidence import run_events, stopped_at
lazy from .work_runs import operation_name, standings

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
    entry = reverse("approvals:request", kwargs={"approval_id": held.id})
    if held.state == ApprovalRequest.State.PENDING:
        return Read(Standing(IDLE, url=entry))
    return Read(Standing(DONE, since=held.decided_at, word="Approved", url=entry))


def _run(change: Change) -> Read | None:
    if (work := change.work) is None:
        return None
    # As of the derivation's instant, held until the run's lease lapses, never the clock read directly.
    said = standings((work,), as_of(OPERATION_LAPSE, OperationRequest.objects.filter(pk=work.pk)))[0]
    if said.state != FAILED:
        return Read(said)
    # The task that failed, by its name, and what it said, in its own words.
    if (stopped := stopped_at(run_events(work.result or {}))) is None:
        return Read(said)
    task, told = stopped
    return Read(replace(said, note=task or said.note, stated=told))


DECISION = StepSpec("Approval", _approval, PERSON)
RUN = StepSpec("Run", _run, HOST, asked=PERSON)


def _changes(holds: Holds) -> dict[str, Change]:
    """Each change that waits for a person, its request among ``holds``, by
    that request's id; and each whose work is under way or ended within
    ``instances.OUTCOME_SHOWN``, with the newest of it and the request it was
    approved in, by that request's id or, where none held it, its own. Work
    another workflow files is never filed here (``instances.file_in``)."""

    work = CHANGE.filed()
    current = Filing.objects.filter(sequence=NAME, operation__in=current_work()).values_list("key", flat=True)
    moved = {key: Change(work[key][0].approval, work[key][0]) for key in set(current)}
    return {key: Change(held) for key, held in holds.items()} | moved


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
