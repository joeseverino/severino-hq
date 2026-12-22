"""What a workflow instance's own page shows beside the read of it
(``jobs/workflow_detail.html``, ``sequence_reads.get_sequence``): its way as
its reader may read it, what it changes and where, who asked for it and when
it ended, the press its row offers, and every audit entry of its chain."""

from typing import Any

from hq.domains.control_plane.models import WorkflowInstance

from .asks import Held
from .dashboard import readable_queue
from .decisions import Doing, decision, doing
from .entity_links import EntityLink, declared_link, entity_link, record_link
from .history import ENTRIES, HistoryGroup, chains_made
from .instance_rows import Carried, asker, by_id, carried, newest, reads, way
from .labels import Listed
from .pages import PageAction, offered
from .projection import projection_scope
from .routes import reverse
from .security import web_principal
from .sequences import named
from .tables import Fact


def workflow_context(row: WorkflowInstance | None, name: str, url: str, *, user: Any) -> dict[str, Any]:
    """The context of the page at ``url`` of the instance ``row``, or, before
    any work is filed in it, of the subject ``name``, for ``user``, who may
    read it: the resource layer answered its read first."""

    principal = web_principal(user)
    workflow, _, key = name.partition(":")
    with projection_scope():
        if (spec := named(workflow)) is None:
            return {}
        if row is not None:
            sequence, held = way(spec, row, principal), carried(row)
        else:
            found = spec.subject_of(key, principal)
            subject = found[1] if found is not None else spec.past(key, (), principal) if spec.past else None
            sequence = spec.of(subject, key) if subject is not None else None
            held = (spec.carries(subject) if spec.carries and subject is not None else None) or Carried()
        if sequence is None:
            return {}
        item = next(iter(readable_queue(principal, only=lambda row: row["instance"] == name)), None)
        listed = decision(item) if item is not None else None
        asks = Held.NEEDS_APPROVAL if item is not None and doing(item) == Doing.APPROVE else None
        at = sequence.at or next(iter(sequence.steps[-1:]), None)
        shown = {
            "workflow": sequence,
            "state": (at.standing.mark if at else None) or asks,
            "facts": _facts(held, row, asker(row, principal) if row else ""),
            "actions": tuple(
                PageAction.of(each) for each in listed["actions"] if each.url != url and offered(user, each.url)
            )
            if listed and (row is None or row.ended_at is None)
            else (),
        }
        if row is None:
            return shown
        # Of its requests, those its reader may read.
        asked = [each for each in row.requests if reads(str(each.pk), principal)]
        log = chains_made(*asked, *row.runs) if offered(user, reverse("core:audit_list")) else ()
    return {
        **shown,
        "row": row,
        "entries": (HistoryGroup(log),) if log else (),
        "entries_heading": ENTRIES,
    }


def _facts(held: Any, row: Any, asked_by: str) -> tuple[Fact, ...]:
    """What it changes and acts on, and who asked; none before it is asked with nothing of its own to say."""

    changes, on = _changes(held), _acts_on(held, row)
    if not (row or changes or on):
        return ()
    return (
        Fact("Changes", tuple(changes)),
        *(Fact(each.label, each.answer) for each in held.weighed),
        Fact("Acts on", Listed(*on)),
        Fact("Asked", Listed(asked_by or None, row.opened_at) if row else None),
    )


def _changes(held: Carried) -> tuple[EntityLink, ...]:
    """What it moves, linked to the release it moves to, each named where it moves several, as its title names one."""

    named = len(held.moves) > 1
    return tuple(
        declared_link(f"{each.what} {each.said}" if named else each.said, each.url) for each in held.moves if each.said
    )


def _acts_on(held: Carried, row: WorkflowInstance | None) -> tuple[EntityLink, ...]:
    """What the instance acts on, by its page: what it was opened with, else
    the machines its runs were asked of, and the record of work asked of none."""

    if held.on:
        return tuple(declared_link(each.name, each.url) for each in held.on)
    runs = row.runs if row is not None else ()
    asked = [((run.input or {}).get("hosts") or (), run.resource) for run in runs]
    hosts = dict.fromkeys(host for named, _record in asked for host in named)
    records = {record.pk: record for named, record in asked if record is not None and not named}
    return (*map(record_link, records.values()), *(entity_link("machine", host) for host in hosts))


def instance_of(address: str) -> WorkflowInstance | None:
    """The instance at ``address``: by its id, or by ``<workflow>:<key>`` the open one, else the last that ended."""

    workflow, _, key = address.partition(":")
    return newest(workflow, key) if key else by_id(address)
