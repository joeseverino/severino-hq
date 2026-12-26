"""A call as a task of the MCP tasks extension, which a client waits on while a person decides it or HQ's work runs.

A task is the record its call made: the hold, by its id, for a call held for
a person, or the operation it queued, by its id, for a call that queued work.
Its state is read from that record at each ``tasks/get``, and from all the
work its call started (``call_work``), so a run held for approval is one
task across the hold and every step after it. ``tasks/cancel`` runs the
command the asker would: ``approval.withdraw`` while no person has decided,
``automation.run.cancel`` while no worker has started the run.
docs/API.md states the properties.
"""

from collections.abc import Callable, Mapping
from functools import partial
from typing import Any

from mcp import types
from mcp.shared.exceptions import MCPError
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import Field

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest
from hq.platform.application import approval_review, approvals, askers
from hq.platform.application.capabilities import run_capability
from hq.platform.application.held_reads import ran, standing
from hq.platform.application.record_errors import Refused
from hq.platform.application.run_cancel import cancellable
from hq.platform.application.security import Principal
from hq.platform.application.ui import ended
lazy from hq.platform.application.projection import iso
lazy from hq.platform.application.resource_operations import operation_asked
lazy from hq.platform.application.work_runs import CANCEL, CallWork, call_work

IDENTIFIER = "io.modelcontextprotocol/tasks"
# A person answers in minutes or hours, so a poll sooner than this only reads
# the same hold again. It is the longest interval Claude Code honors.
POLL_INTERVAL_MS = 30_000
# Work under way ends in seconds or minutes, so it is read again soon.
RUNNING_POLL_INTERVAL_MS = 2_000

# The field of an answer that carries the work its call queued (``OperationAsked``).
_QUEUED = "operation"

# The one answer for an id this caller did not ask for, whether or not it exists.
_UNKNOWN = "No task of this caller has that id."

type Record = ApprovalRequest | OperationRequest
# What a task's call answered once it is done: its answer, or its refusal.
type Answer = dict[str, Any] | Refused | None


class UpdateTaskRequestParams(types.GetTaskRequestParams):
    """``tasks/update``: answers to a task's input requests, which no task of HQ's makes."""

    input_responses: dict[str, Any] = Field(default_factory=dict)


def requested(context: Any) -> bool:
    """Whether this request's client takes a task in place of the call's answer.

    The extension's result is 2026-07-28 vocabulary, so only a client on that
    wire that declared it on this request is given one.
    """

    if context is None or context.protocol_version not in MODERN_PROTOCOL_VERSIONS:
        return False
    declared = context.session.client_capabilities
    return bool(declared and declared.extensions and IDENTIFIER in declared.extensions)


def follows(answer: object) -> bool:
    """Whether a tool's answer is one a task can follow: a call held for a person, or work it queued."""

    return isinstance(answer, dict) and (approvals.is_held(answer) or _queued(answer) is not None)


def created(answer: dict[str, Any], principal: Principal) -> dict[str, Any] | None:
    """The task for a call's answer, or None where the call keeps its answer.

    A repeat of another caller's request is answered with that request, which
    this caller could not read as a task, and work that already ended leaves
    nothing to wait on.
    """

    if approvals.is_held(answer):
        record: Record | None = askers.own(ApprovalRequest, str(answer["approval"]["id"]), principal=principal)
    else:
        record = askers.own(OperationRequest, _queued(answer) or "", principal=principal)
        if record is not None and not _started(record).standing.live:
            record = None
    if record is None:
        return None
    task, _ = _task(record)
    return {"resultType": "task", **task}


def state(task_id: str, principal: Principal) -> tuple[dict[str, Any], Answer]:
    """The task's fields as its record now stands, and the call's answer once it is done."""

    return _task(_own(task_id, principal))


def acknowledge(task_id: str, principal: Principal) -> dict[str, Any]:
    """``tasks/update``'s answer. No task asks for input, so there is never an
    outstanding request to fill, and each response is ignored, as the extension says."""

    _own(task_id, principal)
    return {}


def cancel(task_id: str, principal: Principal) -> dict[str, Any]:
    """``tasks/cancel``: the asker takes back what it still may.

    A hold no person has decided is withdrawn. Each step of its work that
    ``automation.run.cancel`` would still call off is cancelled. Cancellation
    is cooperative in the extension, so anything else goes on as it was and
    the request is acknowledged all the same, with the empty result the
    specification requires.
    """

    record = _own(task_id, principal)
    if isinstance(record, ApprovalRequest):
        held = record
        if approvals.outcome(held) is None:
            _as_asker(approvals.WITHDRAW, "approval_id", held, principal, lambda: approvals.outcome(held) is None)
            return {}
    work = call_work(record)
    for step in work.steps if work is not None else ():
        if cancellable(step):
            _as_asker(CANCEL, "operation_id", step, principal, partial(cancellable, step))
    return {}


def _started(operation: OperationRequest) -> CallWork:
    work = call_work(operation)
    assert work is not None  # noqa: S101 - a call that queued an operation started that one
    return work


def _as_asker(name: str, field: str, record: Record, principal: Principal, unsettled: Callable[[], bool]) -> None:
    """Run the command ``name`` on ``record`` as the asker would, under that
    command's rules and audit, keyed by the record so a resent cancel acts once.

    Something else that settled it first is what a cooperative cancel accepts;
    any other refusal is the caller's to read.
    """

    ran_now = run_capability(
        name, {field: str(record.pk)}, principal=principal, idempotency_key=f"tasks-cancel:{record.pk}"
    )
    record.refresh_from_db()
    if isinstance(ran_now, Refused) and unsettled():
        raise MCPError(types.INTERNAL_ERROR, ran_now.said)


def _queued(answer: Mapping[str, Any]) -> str | None:
    work = answer.get(_QUEUED)
    return str(work["id"]) if isinstance(work, dict) and work.get("id") else None


def _own(task_id: str, principal: Principal) -> Record:
    held = askers.own(ApprovalRequest, task_id, principal=principal)
    found = held or askers.own(OperationRequest, task_id, principal=principal)
    if found is None:
        raise MCPError(types.INVALID_PARAMS, _UNKNOWN)
    return found


def _task(record: Record) -> tuple[dict[str, Any], Answer]:
    """The task, and the call's answer once it is done. A cancelled task
    carries no result (the extension's ``CancelledTask``)."""

    task, answer = _held(record) if isinstance(record, ApprovalRequest) else _run(record)
    return task, None if task["status"] == "cancelled" else answer


def _held(held: ApprovalRequest) -> tuple[dict[str, Any], Answer]:
    """A hold's task: decided, and then all the work its approved call started, until that ends."""

    approval = approvals.serialize_approval(held)
    settled = approvals.outcome(held)
    now = standing(held)
    cancelled = held.state == ApprovalRequest.State.WITHDRAWN or (now.work is not None and now.work.cancelled)
    moved = (held, *(now.work.steps if now.work is not None else ()))
    return {
        "taskId": approval["id"],
        "status": _status(cancelled, now.answer),
        "createdAt": approval["requested_at"],
        "lastUpdatedAt": iso(max(each.updated_at for each in moved)),
        # Until a person decides, the request lapses at its expiry. HQ keeps a
        # settled hold, so its task stays readable however long applying takes.
        "ttlMs": None if settled else int((held.expires_at - held.created_at).total_seconds() * 1000),
        "pollIntervalMs": RUNNING_POLL_INTERVAL_MS if settled else POLL_INTERVAL_MS,
        # On every answer, since a client shows the last one it was sent.
        "statusMessage": f"{approval_review.asked(held)}. {now.said}",
    }, now.answer


def _run(operation: OperationRequest) -> tuple[dict[str, Any], Answer]:
    """The task of a call that queued ``operation``, until all the work it started ends."""

    work = _started(operation)
    answer = ran(operation_asked(operation, queued=True), work, failed=ended(work.said))
    return {
        "taskId": str(operation.pk),
        "status": _status(work.cancelled, answer),
        "createdAt": iso(operation.created_at),
        "lastUpdatedAt": iso(max(step.updated_at for step in work.steps)),
        # HQ keeps every operation as long as the record it acts on.
        "ttlMs": None,
        "pollIntervalMs": RUNNING_POLL_INTERVAL_MS,
        "statusMessage": work.said,
    }, answer


def _status(cancelled: bool, answer: Answer) -> str:
    if cancelled:
        return "cancelled"
    return "working" if answer is None else "completed"
