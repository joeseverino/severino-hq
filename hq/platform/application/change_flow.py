"""How a change HQ merges in git and a server then takes up goes, whatever it
is of (``Landed``): taken back until something begins to apply it. And work
asked for that no other workflow takes, filed under its own id
(``instances.file_in``): a held request's approval, then the work its call
queued; or work a person or an agent asked that nobody had to approve, its run
alone."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import cached_property
from typing import Any, Final, Self

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.control_plane.observations.host import PROVIDER as HOST
from hq.domains.control_plane.provider_adapters.contracts import GitMerge

from .asks import DONE, FAILED, IDLE, RUNNING, Standing
from .instance_rows import carried, did_again, handed, named_by
from .moments import moment
from .sequence_steps import PERSON
from .sequences import Example, Filed, HeldBack, Read, SequenceSpec, StepSpec
lazy from .approval_review import title, titled
lazy from .cadence import ask
lazy from .capabilities import Consented, consent
lazy from .run_cancel import CancelRunCommand, cancel_run
lazy from .work_runs import standing

# The press that takes a change back, by the word its commands know it by.
UNDO: Final = "undo"
# What the work that took a change back hands its workflow: the work it took back, by its id.
_TAKES_BACK: Final = "takes_back"


def approval(work: OperationRequest | None, held: ApprovalRequest | None) -> Read | None:
    """The step of the request ``work`` was approved in, else of the one ``held`` that waits; None for neither."""

    asked = work.approval if work is not None else held
    return Read.asked_of(asked) if asked is not None else None


def head_made(work: OperationRequest) -> dict[str, Any]:
    """Once ``work``, a merge, ended, read its repository again: the head it made is
    scanned, and previewed as any other (``automation_heads.preview_heads``)."""

    if work.completed_at is not None:
        ask(reads=(REPOSITORY_KIND,), subject=named_by(work).get("repository", ""))
    return {}


def never_started(work: OperationRequest) -> bool:
    return work.completed_at is not None and work.claimed_at is None


def takes_back(work: OperationRequest) -> str:
    """The work ``work`` takes back, by its id, "" for none."""

    return str(handed(work).get(_TAKES_BACK, ""))


def hands(back: HeldBack) -> dict[str, str]:
    """What the work that takes ``back`` a change hands its workflow, by which it is a step of that change."""

    return {_TAKES_BACK: str(back.work.pk)}


def call_off(back: HeldBack, consented: Consented) -> None:
    """Cancel what was to apply ``back``, refused once a worker has it."""

    if back.queued is not None:
        cancel = CancelRunCommand(str(back.queued.pk))
        cancel_run(cancel, principal=consent(consented).principal, current=back.queued)


@dataclass(frozen=True)
class Landed:
    """One change HQ merges in git and a server then takes up, as the work filed in its instance says it."""

    filed: Filed

    @classmethod
    def of(cls, row: WorkflowInstance) -> Self:
        return cls(Filed(row.key, row))

    @cached_property
    def names(self) -> Mapping[str, str]:
        return carried(self.filed.row).names if self.filed.row is not None else {}

    @cached_property
    def undo(self) -> OperationRequest | None:
        """The work that took it back, None while none did."""

        return next(filter(takes_back, self.filed.runs), None)

    @cached_property
    def held_back(self) -> HeldBack | None:
        """What may be taken back now; None once something began to apply it, or it was."""

        raise NotImplementedError

    @cached_property
    def never_applied(self) -> bool:
        """Whether no machine had it before it was taken back."""

        raise NotImplementedError


def merged_said(merged: GitMerge) -> str:
    return f"Merged pull request {merged.number}"


def merged_by(work: OperationRequest) -> Standing:
    """How ``work`` stands until it says what it merged, then that: git holds it, whatever comes after."""

    said, stands = (work.lease.status if work.lease else (work.result or {}).get("status")) or {}, standing(work)
    if not said.get("merged"):
        return stands
    merged = GitMerge.model_validate(said["merged"])
    ended = moment(merged.at)
    return Standing(
        DONE, merged_said(merged), since=stands.since, ended=ended, url=merged.url, run=stands.run, own=True
    )


def undone(change: Landed) -> Read | None:
    """The step that took it back, None while none did."""

    if (work := change.undo) is None:
        return None
    stands = merged_by(work)
    return Read(
        replace(stands, note="Never applied") if change.never_applied else stands, approval=str(work.approval_id or "")
    )


# The workflow's name, which its instances are filed under.
NAME = "change"


def _asked(filed: Filed) -> ApprovalRequest | None:
    """The held request ``filed`` is of: the one its newest work was approved in, else the one that waits."""

    return filed.runs[0].approval if filed.runs else filed.held


def _run(filed: Filed) -> Read | None:
    return Read(standing(filed.runs[0])) if filed.runs else None


DECISION: StepSpec[Filed] = StepSpec(
    "Approval", lambda filed: approval(next(iter(filed.runs), None), filed.held), PERSON
)
RUN = StepSpec("Run", _run, HOST, asked=PERSON)


def _about(filed: Filed) -> str:
    """What the change is and where, in the words its request's page says it."""

    if (held := _asked(filed)) is not None:
        return title(held)
    work = filed.runs[0]
    return titled(work.title, (work.input or {}).get("hosts") or ())


# The example estate's agent's package upgrade, approved (``example_estate.automation.approved_held``).
_UPGRADE = "bbd3eddd-0c8c-5bd5-8bab-aa05ef2607f6"

CHANGE = SequenceSpec(
    NAME,
    (DECISION, RUN),
    about=_about,
    # Work another workflow files is never filed here (``instances.file_in``).
    subject=lambda filed: filed if filed.runs or filed.held else None,
    asks=True,
    again=did_again,
    stands_on=None,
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
