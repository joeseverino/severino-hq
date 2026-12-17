"""A change an agent asked for that no other workflow takes, declared as a
sequence (``sequences.SequenceSpec``): its approval, then the work its call
queued. ``approvals.hold_for_approval`` files such a request under its own id,
and its approved replay is filed where it was, so each step is read from a
record HQ already keeps: the request, and its work."""

from dataclasses import dataclass
from typing import Any

from django.db.models import Q

from hq.domains.control_plane.models import ApprovalRequest, Filing, OperationRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .asks import DONE, FAILED, IDLE, RUNNING, Standing
from .instances import asked_row, current_work
from .routes import reverse
from .security import internal_principal
from .sequences import PERSON, Example, Read, SequenceSpec, StepSpec
lazy from .approval_review import asked
lazy from .approvals import pending
lazy from .history import asked_by
lazy from .work_runs import standing

# The workflow's name, which its instances are filed under.
NAME = "change"


@dataclass(frozen=True, slots=True)
class Change:
    """A held request no other workflow takes, and the newest work its call
    queued once approved."""

    held: ApprovalRequest
    work: OperationRequest | None = None


def _approval(change: Change) -> Read:
    held = change.held
    entry = reverse("core:approval_entry", kwargs={"approval_id": held.id})
    if held.state == ApprovalRequest.State.PENDING:
        return Read(Standing(IDLE, url=entry))
    return Read(Standing(DONE, since=held.decided_at, word="Approved", url=entry))


def _run(change: Change) -> Read | None:
    return Read(standing(change.work)) if change.work is not None else None


DECISION = StepSpec("Approval", _approval, PERSON)
RUN = StepSpec("Run", _run, HOST)


def _changes() -> dict[str, Change]:
    """Each change that waits for a person, or whose work is under way or
    ended within ``instances.OUTCOME_SHOWN`` and no other workflow takes, by
    its request's id, with the newest work it queued."""

    work = CHANGE.filed()
    waiting = pending(principal=internal_principal("action-queue"), limit=None)
    taken = Filing.objects.exclude(sequence=NAME).values("operation")
    current = Filing.objects.filter(sequence=NAME, operation__in=current_work()).exclude(operation__in=taken)
    found = ApprovalRequest.objects.filter(
        Q(filings__sequence=NAME)
        & (Q(pk__in=[held.pk for held in waiting]) | Q(filings__key__in=current.values("key")))
    )
    return {str(held.pk): Change(held, work.get(str(held.pk), (None,))[0]) for held in found}


# The example estate's agent's package upgrade, approved (``example_estate.automation.approved_held``).
_UPGRADE = "bbd3eddd-0c8c-5bd5-8bab-aa05ef2607f6"

CHANGE = SequenceSpec(
    NAME,
    (DECISION, RUN),
    about=lambda change: str(
        asked(change.held, who=asked_by(ApprovalRequest, (change.held,)).get(str(change.held.pk)))
    ),
    subjects=_changes,
    # While it waits, its row is the request's own: what was asked, and its decisions.
    draws=lambda change: asked_row(change.held, f"{NAME}:{change.held.pk}") if change.work is None else None,
    examples={
        "asked": Example("held-run-asked", _UPGRADE, DECISION, IDLE, DECISION, row="approve"),
        "running": Example("held-run-running", _UPGRADE, RUN, RUNNING, row="waiting"),
        "failed": Example("held-run-failed", _UPGRADE, RUN, FAILED, row="yours"),
        "done": Example("held-run-done", _UPGRADE, row="yours"),
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflow a change held in no other goes through."""

    return (CHANGE,)
