"""A change asked for that no other workflow takes, filed under its own id
(``sequences.file_in``): its approval, then the work its call queued."""

from dataclasses import dataclass
from typing import Any

from django.db.models import Q

from hq.domains.control_plane.models import ApprovalRequest, Filing, OperationRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .asks import DONE, FAILED, IDLE, RUNNING, Standing
from .doors import Attribution
from .instances import asked_row, current_work, unfiled_asks
from .projection import projected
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
RUN = StepSpec("Run", _run, HOST, asked=PERSON)


def _changes() -> dict[str, Change]:
    """Each change that waits for a person, or whose work is under way or
    ended within ``instances.OUTCOME_SHOWN`` and no other workflow takes, by
    its request's id, with the newest work it queued."""

    work = CHANGE.filed()
    waiting = pending(principal=internal_principal("action-queue"), limit=None)
    # Only filings of work: a request's filing has no operation, and one NULL
    # in a NOT IN subquery makes it exclude every row.
    taken = Filing.objects.exclude(sequence=NAME).exclude(operation=None).values("operation")
    current = Filing.objects.filter(sequence=NAME, operation__in=current_work()).exclude(operation__in=taken)
    found = ApprovalRequest.objects.filter(
        Q(filings__sequence=NAME)
        & (Q(pk__in=[held.pk for held in waiting]) | Q(filings__key__in=current.values("key")))
        | Q(pk__in=unfiled_asks())
    ).distinct()
    return {str(held.pk): Change(held, work.get(str(held.pk), (None,))[0]) for held in found}


@projected
def _askers() -> dict[str, Attribution]:
    """Who asked for each change, by its request's id, read once for all of them."""

    return asked_by(ApprovalRequest, [change.held for change in CHANGE.now().values()])


# The example estate's agent's package upgrade, approved (``example_estate.automation.approved_held``).
_UPGRADE = "bbd3eddd-0c8c-5bd5-8bab-aa05ef2607f6"

CHANGE = SequenceSpec(
    NAME,
    (DECISION, RUN),
    about=lambda change: str(asked(change.held, who=_askers().get(str(change.held.pk)))),
    subjects=_changes,
    asks=True,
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
