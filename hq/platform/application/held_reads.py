"""A held request as its asker reads it, by the id its held answer carried.

One read for every door: the API's record route, MCP's ``get_resource`` and
``hq://approvals/{id}``, and the MCP task a held call becomes, which says the
same standing as a task's state. Only the caller that asked reads a request
(``askers.own``); another caller's reads as an id nothing holds.
The commands that decide or withdraw one are declared here too, on the same domain.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any

from hq.domains.control_plane.models import ApprovalRequest
from hq.domains.jobs.models import JobState

from . import approval_review, approvals, askers, held_answer
from .answers.page import ResourceCollection
from .approval_answer import ChangeAnswer, change_answer
from .asks import FAILED
from .call_envelope import FiledIn
from .contracts import Effect
from .describe import Describe
from .held_answer import HELD, HeldRequest
from .integration_specs import CapabilitySpec, DetailRead, ListRead, ResourceSpec
from .labels import prose
from .projection import page_of
from .record_errors import RecordNotFound, Refused
from .refusal_codes import Code
from .resource_operations import serialize_operation
from .resources import EmptyQuery
from .security import Capability, Principal
from .site import site_url
from .ui import ended
from .work_runs import CallWork, call_work
lazy from .history import asked_by
lazy from .instance_rows import rows, way
lazy from .instances import filed_in, workflow_of
lazy from .sequence_steps import PERSON
lazy from .sequences import named


class HeldRequestItem(HeldRequest):
    """A held request as its list names it: what it asks."""

    asks: Annotated[str, Describe("What it asks, in the sentence its card in HQ says.")]


class HeldRequestRecord(HeldRequestItem):
    """A held request you asked for: what it asks, where it stands, and once done what the call answered."""

    said: Annotated[str, Describe("Where it stands, in a sentence.")]
    done: Annotated[
        bool,
        Describe(
            "Whether it is settled: rejected, lapsed, overtaken or withdrawn, or approved and all its work ended."
        ),
    ]
    operation: Annotated[
        str,
        Describe(
            "The id of the work its call queued first once approved, which `runs` reads a playbook's run by; "
            "empty while it waits, or for a call that queued nothing."
        ),
    ]
    answer: Annotated[
        dict[str, Any],
        Describe(
            "What the call answered once done: its command's own answer, carrying that work as it ended, or a "
            "refusal coded `operator_rejected`, `expired`, `stale`, `withdrawn` or `operation_failed`; "
            "empty until then."
        ),
    ]
    instance: FiledIn
    change: ChangeAnswer


@dataclass(frozen=True, slots=True)
class HoldStanding:
    """Where a held request stands: the call's answer once it is done, the
    sentence saying so, and the work its approved call started, if any."""

    answer: dict[str, Any] | Refused | None
    said: str
    work: CallWork | None = None


def standing(held: ApprovalRequest) -> HoldStanding:
    """``held`` as it stands now: decided, and applied where its call queued work to apply it."""

    settled = approvals.outcome(held)
    review_url = approvals.serialize_approval(held)["review_url"]
    if settled is None:
        return HoldStanding(None, ended(f"It waits for approval in HQ, at {review_url}"))
    if isinstance(settled, Refused):
        return HoldStanding(settled, settled.said)
    work = call_work(held)
    if work is None:
        return HoldStanding(settled, "It was approved in HQ, and it is done.")
    stood = ended(work.said)
    not_done = f"in HQ, but not all of it was done. {stood}"
    answered = ran(settled, work, failed=f"This change was approved {not_done}")
    if answered is None:
        return HoldStanding(None, f"It was approved in HQ, at {review_url}, and its work has not ended. {stood}", work)
    if isinstance(answered, Refused):
        return HoldStanding(answered, f"It was approved {not_done}", work)
    if work.standing.word != JobState.SUCCEEDED:
        # Work that ended with something still to do or to look at says so.
        return HoldStanding(answered, f"It was approved in HQ, and its work ended. {stood}", work)
    if comes := _comes_next(held):
        said = f"It was approved in HQ. {comes}"
        return HoldStanding({**answered, "message": said}, said, work)
    return HoldStanding(answered, "It was approved in HQ, and it is applied.", work)


def _comes_next(held: ApprovalRequest) -> str:
    """What the workflow ``held`` is a step of has done and stands at, in its
    steps' words, and where to read it later; "" once it is done, or for none."""

    row = rows().filter(approvals=held, ended_at=None).first()
    spec = named(row.workflow) if row is not None else None
    sequence = way(spec, row) if spec is not None and row is not None else None
    link = workflow_of(held)
    if sequence is None or (at := sequence.at) is None or link is None:
        return ""
    done = (step.said for step in sequence.steps if step.done and step.by != PERSON)
    return prose(*map(ended, (*done, at.said, at.standing.sentence, f"Read it at {site_url(link.url)}")))


def ran(answer: Mapping[str, Any], work: CallWork, *, failed: str) -> dict[str, Any] | Refused | None:
    """What a call that started ``work`` answers once all of it ended: its own
    answer, saying how the work ended and carrying the operation it names by its
    id as that did, or else a refusal coded ``operation_failed`` saying ``failed``, with that answer as
    its details, and the step that decided it as ``stopped_at`` where that is
    another. None while any is still to end, so the call is not yet done."""

    if work.standing.live:
        return None
    first = serialize_operation(work.first)
    answered: dict[str, Any] = {
        name: first if isinstance(value, dict) and value.get("id") == first["id"] else value
        for name, value in answer.items()
    }
    if "standing" in answered:
        answered["standing"] = work.standing.as_json()
    if work.standing.state != FAILED:
        return answered
    if work.at != work.first:
        answered["stopped_at"] = serialize_operation(work.at)
    return Refused(f"{failed} `details` holds the work as it ended.", code=Code.OPERATION_FAILED, details=answered)


def list_held(*, principal: Principal) -> ResourceCollection:
    """The changes waiting for a person that ``principal`` may read: an agent's own, or every one for a person."""

    held = held_answer.pending(principal=principal)
    askers = asked_by(ApprovalRequest, held)

    def item(each: ApprovalRequest) -> HeldRequestItem:
        asks = approval_review.asked(each, principal, who=askers.get(str(each.pk)))
        return {**approvals.serialize_approval(each), "asks": str(asks)}

    return page_of(held, each=item)


def get_held(approval_id: str, *, principal: Principal) -> HeldRequestRecord:
    """The held request ``principal`` asked for, by its id."""

    held = askers.own(ApprovalRequest, approval_id, principal=principal)
    if held is None:
        # The same answer for another caller's request as for none at all.
        raise RecordNotFound(approvals.OWN_REQUEST.missing)
    now, card = standing(held), approval_review.review(held, principal)
    return {
        **approvals.serialize_approval(held),
        "asks": card["asks"],
        "said": now.said,
        "done": now.answer is not None,
        "operation": str(now.work.first.pk) if now.work is not None else "",
        "answer": now.answer.envelope() if isinstance(now.answer, Refused) else now.answer or {},
        "instance": filed_in(held),
        "change": change_answer(held, card),
    }


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            HELD,
            "Held requests",
            "A change you asked for that waits for approval, by the `approval.id` its answer carried.",
            Capability.READ,
            listing=ListRead(list_held, EmptyQuery, HeldRequestItem),
            detail=DetailRead(get_held, example="77bf8f63-69bd-50fa-b54a-25a341609f18"),
            identifier="id",
            pass_principal=True,
            # Every held request is decided in the audit log's approval queue.
            web_route="core:audit_list",
        ),
    )


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        # A person's decision on a change a credential asked for. Held only in the
        # browser (security.HELD_ONLY_AT), so no credential decides one.
        CapabilitySpec(
            approvals.APPROVE,
            "Agree to a change an agent asked for, and apply exactly what it asked.",
            Effect.REMOTE_WRITE,
            Capability.DECIDE_APPROVALS,
            approvals.ApproveCommand,
            approvals.approve,
            addressed=approvals.HELD_REQUEST,
            needs=approvals.APPROVABLE,
            approves=True,
            execution_notes=(
                "Refuse one you asked for yourself.",
                "Refuse when what it changes moved on after it was asked for.",
                "Run the held call once, recorded under both the asker and the approver.",
            ),
            label="Approve a held change",
            verb="Approve",
            reached_from="action_items",
        ),
        CapabilitySpec(
            approvals.REJECT,
            "Refuse a change an agent asked for, so its request has an answer.",
            Effect.REMOTE_WRITE,
            Capability.DECIDE_APPROVALS,
            approvals.RejectCommand,
            approvals.reject,
            addressed=approvals.HELD_REQUEST,
            needs=approvals.DECIDABLE,
            execution_notes=("Record the refusal, who made it and the note, and apply nothing.",),
            label="Reject a held change",
            verb="Reject",
            reached_from="action_items",
        ),
        # The asker's own way out of a request it no longer wants. Its own
        # request only, so any caller that asked may: a person decides nothing here.
        CapabilitySpec(
            approvals.WITHDRAW,
            "Take back a change you asked for that still waits for approval, so no operator is asked to decide it.",
            Effect.REMOTE_WRITE,
            Capability.READ,
            approvals.WithdrawCommand,
            approvals.withdraw,
            addressed=approvals.OWN_REQUEST,
            needs=approvals.DECIDABLE,
            execution_notes=(
                "Find the request among the ones you asked for, and refuse any other.",
                "Mark it withdrawn, apply nothing, and stop counting it against how many you may hold.",
            ),
            label="Withdraw a held change",
            verb="Withdraw",
            subject_resource="approvals",
        ),
    )
