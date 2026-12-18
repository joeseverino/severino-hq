"""Work asked for that no other workflow takes, filed under its own id
(``instances.file_in``): a held request's approval, then the work its call
queued; or work a person or an agent asked that nobody had to approve, its
run alone."""

from dataclasses import dataclass, replace
from typing import Any

from django.db.models import Q

from hq.domains.control_plane.models import OPERATION_LAPSE, ApprovalRequest, Filing, OperationRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .asks import DONE, FAILED, IDLE, RUNNING, Standing
from .instances import asked_row, current_work, unfiled_asks
from .routes import reverse
from .security import internal_principal
from .sequences import PERSON, Example, Read, SequenceSpec, StepSpec
lazy from .approval_review import title, titled
lazy from .approvals import pending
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


def _changes() -> dict[str, Change]:
    """Each change that waits for a person, or whose work is under way or
    ended within ``instances.OUTCOME_SHOWN``, by its request's id, with the
    newest work it queued; work no request held, by its own id. Work another
    workflow files is never filed here (``instances.file_in``)."""

    work = CHANGE.filed()
    waiting = pending(principal=internal_principal("action-queue"), limit=None)
    current = set(Filing.objects.filter(sequence=NAME, operation__in=current_work()).values_list("key", flat=True))
    found = ApprovalRequest.objects.filter(
        Q(filings__sequence=NAME) & (Q(pk__in=[held.pk for held in waiting]) | Q(filings__key__in=current))
        | Q(pk__in=unfiled_asks())
    ).distinct()
    held = {str(each.pk): Change(each, work.get(str(each.pk), (None,))[0]) for each in found}
    return held | {key: Change(None, work[key][0]) for key in current - held.keys()}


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
    draws=lambda change: (
        asked_row(change.held, f"{NAME}:{change.held.pk}") if change.held is not None and change.work is None else None
    ),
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
