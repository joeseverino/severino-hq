"""A person's decision on a held request, for a test that calls its handler: the
request is found and held to what deciding it needs, as the runner does first."""

from typing import Any

from .. import approvals
from ..checks import require
from ..record_errors import RecordNotFound
from ..security import Principal


def _decidable(approval_id: str) -> approvals.ApprovalRequest:
    held = approvals.HELD_REQUEST.record({"approval_id": approval_id})
    if held is None:
        raise RecordNotFound(approvals.HELD_REQUEST.missing)
    require(approvals.DECIDABLE, held)
    return held


def approve(command: approvals.ApproveCommand, *, principal: Principal) -> Any:
    return approvals.approve(command, principal=principal, current=_decidable(command.approval_id))


def reject(command: approvals.RejectCommand, *, principal: Principal) -> Any:
    return approvals.reject(command, principal=principal, current=_decidable(command.approval_id))
