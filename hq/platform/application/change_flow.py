"""Work asked for that no other workflow takes, filed under its own id
(``instances.file_in``): a held request's approval, then the work its call
queued; or work a person or an agent asked that nobody had to approve, its
run alone."""

from typing import Any

from hq.domains.control_plane.models import ApprovalRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .asks import FAILED, IDLE, RUNNING, decided, waits_for_person
from .sequence_steps import PERSON
from .sequences import Example, Filed, Read, SequenceSpec, StepSpec
lazy from .approval_review import title, titled
lazy from .work_runs import standing

# The workflow's name, which its instances are filed under.
NAME = "change"


def _asked(filed: Filed) -> ApprovalRequest | None:
    """The held request ``filed`` is of: the one its newest work was approved in, else the one that waits."""

    return filed.runs[0].approval if filed.runs else filed.held


def _approval(filed: Filed) -> Read | None:
    if (held := _asked(filed)) is None:
        return None
    pending = held.state == ApprovalRequest.State.PENDING
    return Read(waits_for_person(held) if pending else decided(held), held=str(held.pk))


def _run(filed: Filed) -> Read | None:
    return Read(standing(filed.runs[0])) if filed.runs else None


DECISION = StepSpec("Approval", _approval, PERSON)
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
