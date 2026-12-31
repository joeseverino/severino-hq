"""The table of history: audit events and the moments other sources dated,
each line drawn by the one row the audit log draws."""

from typing import Annotated, Any
from uuid import UUID
lazy from datetime import timedelta

from django import template

from hq.platform.application.describe import Describe
from hq.platform.core.template_parts import Example, Part, Purpose, slotted
lazy from hq.platform.application import history
lazy from hq.platform.application.held_answer import request_url
lazy from hq.platform.application.pages import offered_now
lazy from hq.platform.application.routes import reverse
lazy from hq.platform.core.models import AuditLog
lazy from hq.platform.core.part_examples.moment import DRAWN_AT

register = template.Library()

# The held request and the run of the example chain, by id.
_APPROVAL = UUID("00000000-0000-4000-8000-00000000a001")
_RUN = UUID("00000000-0000-4000-8000-00000000a002")


def _example() -> dict[str, Any]:
    """A deploy, and a run of container starts read as one line."""

    started = ("container", "containers", "started on example-host-01")
    found = [
        history.Moment(DRAWN_AT - timedelta(minutes=5), "Deploy", "Deployed example-app 1.2.0", url="/example/1/"),
        *(
            history.Moment(
                DRAWN_AT - timedelta(hours=2, minutes=step), "Container", f"example-{step} started", like=started
            )
            for step in range(4)
        ),
    ]
    return {"groups": (history.HistoryGroup(tuple(history.runs(found))),)}


def _chain() -> dict[str, Any]:
    """An agent's held run as a run's page draws its chain: the person's
    approval with the run it queued beneath it, each row naming who did it,
    the queued run "approved by" opening the approval's entry, then the
    controller's end, said as how long after the approval it came."""

    decided = DRAWN_AT - timedelta(minutes=3)
    approval, run = str(_APPROVAL), str(_RUN)
    agent = {"actor": "example-agent", "interface": "mcp", "approved_by": "example-person", "approval": approval}
    rows = (
        AuditLog(
            pk=2,
            action=AuditLog.Action.CREATED,
            object_type="example.run",
            object_id=run,
            object_repr="Example run",
            operation_id=approval,
            created_at=decided,
            metadata=agent,
        ),
        AuditLog(
            pk=1,
            action=AuditLog.Action.UPDATED,
            object_type="example.approval",
            object_id=approval,
            object_repr="Example run on example-host-01",
            operation_id=approval,
            message="State from pending to approved",
            created_at=decided,
            metadata={"actor": "example-person", "interface": "web"},
        ),
    )
    ended = AuditLog(
        pk=3,
        action=AuditLog.Action.DONE,
        object_type="example.run",
        object_id=run,
        object_repr="Example run",
        operation_id=run,
        message="The example ran.",
        created_at=decided + timedelta(seconds=52),
        metadata={"actor": "example-worker", "interface": "controller"},
    )
    approving = history.HistoryLine(decided, events=rows, opens=request_url(approval))
    finished = history.HistoryLine(ended.created_at, events=(ended,), opens="/example/run/", later="+52 seconds")
    return {"groups": (history.HistoryGroup((approving, finished)),)}


def history_table(
    context: Any,
    label: Annotated[str, Describe("What the history is of, the name its table is a stop by.")],
    groups: Annotated[Any, Describe("Its lines under their headings, each a `history.HistoryGroup`.")],
    *,
    hide_who: Annotated[
        bool, Describe("Who did each left out for every reader; one who may not read the audit log is never told.")
    ] = False,
) -> dict[str, Any]:
    """A table of audit events (``HISTORY_TABLE``'s rules)."""

    request = context.get("request")
    here = request.path if request is not None else ""
    hidden = hide_who or not offered_now(reverse("core:audit_list"))
    return {"table": history.table(label, groups, history.columns(hide_who=hidden), here=here)}


HISTORY_TABLE = Part(
    purpose=Purpose.RECORDS,
    name="history_table",
    about="A table of history: audit events and dated moments, each line with what it changed folded beneath it.",
    rules="""
    Every table of audit events is this part, its rows `history.table`'s: the audit log, a record's
    recent changes, a run's chain.

    - A group (`history.HistoryGroup`) that starts folded says so with `folds`.
    - An event carries at most `history.SHOWN` of what it changed, and a last row links to them all.
    - A chain is titled by its first step and runs oldest first, each later step saying how long after
      the first it came.
    - Its headings are `history.COLUMNS`, without the User where `hide_who` is set or the reader may not
      read the audit log.
    """,
    partial="partials/_history_table.html",
    function=history_table,
    example=Example('{% history_table "Example history" groups %}', _example),
    states={"chain": Example('{% history_table "Example events" groups %}', _chain)},
)
slotted(HISTORY_TABLE, library=register)
