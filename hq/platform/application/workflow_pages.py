"""What a workflow instance's own page shows beside the read of it
(``sequence_reads.get_sequence``): its way as
its reader may read it, what it changes and where, who asked for it and when
it ended, the press its row offers, and every audit entry of its chain."""

from dataclasses import dataclass
from typing import Any

from hq.domains.control_plane.models import ApprovalState, OperationRequest, WorkflowInstance
from hq.domains.jobs.models import JobState

from .action_links import READ_NOW_CAPABILITY, Press, offer
from .app_update_approval import reach_fact
from .decisions import Doing, decision, doing
from .entity_links import EntityLink, declared_link, entity_link, record_link
from .history import ENTRIES, chains_made
from .host_recap import RECAP, names_every_change
from .instance_rows import Carried, asker, carried, reads
from .labels import Listed
from .moments import Span
from .page_body import History, Section, Steps
from .pages import PageAction, offered
from .playbook_about import change_lines
from .projection import projection_scope
from .quoted import Quoted
from .routes import reverse
from .run_evidence import stated
from .run_pages import steps_changed
from .security import web_principal
from .sequence_reads import addressed
from .tables import Fact, Said
from .tone import Toned
from .work_runs import NEEDS_YOU


@dataclass(frozen=True, slots=True)
class WorkflowPage:
    """What the page of an instance shows, and whether and how it is read again."""

    sections: tuple[Section, ...]
    state: Toned | None
    actions: tuple[PageAction, ...]
    follows: str
    live: bool


def workflow_page(address: str, url: str, *, user: Any) -> WorkflowPage:
    """The page at ``url`` of what ``address`` names (``sequence_reads.addressed``),
    for ``user``, who may read it: the resource layer answered its read first."""

    principal = web_principal(user)
    with projection_scope():
        found = addressed(address, principal)
        spec, row, sequence, item = found.spec, found.row, found.way, found.item
        subject = found.subject[1] if found.subject is not None else None
        held = spec.carried_now(subject) or (carried(row) if row is not None else Carried())
        listed = decision(item) if item is not None else None
        asks = ApprovalState.PENDING if item is not None and doing(item) == Doing.APPROVE else None
        named, steps = _stated(row.runs if row is not None else (), moved=bool(held.moves))
        left = any(step.standing.mark is NEEDS_YOU for step in sequence.steps)
        done = NEEDS_YOU if left else JobState.SUCCEEDED if sequence.steps else None
        actions = (
            tuple(PageAction.of(each) for each in listed["actions"] if each.url != url and offered(user, each.url))
            if listed and (row is None or row.ended_at is None)
            else ()
        )
        if sequence.unread and (read := offer(Press(READ_NOW_CAPABILITY), principal)) is not None:
            actions = (PageAction.of(read),)
        if spec.once_ended is not None and row is not None and row.ended_at is not None:
            again = spec.once_ended(row)
            actions = tuple(filter(None, (PageAction.of(again) if again is not None else None,)))
        # Of its requests, those its reader may read.
        asked = [each for each in row.requests if reads(str(each.pk), principal)] if row else []
        log = chains_made(*asked, *row.runs) if row and offered(user, reverse("core:audit_list")) else ()
        return WorkflowPage(
            (
                Section("Workflow", _facts(held, named, row, asker(row, principal) if row else "")),
                *steps,
                Section("Steps", Steps(sequence, actions)),
                Section(ENTRIES, History(log), folded=True),
            ),
            (sequence.at.standing.mark if sequence.at else done) or asks,
            actions,
            sequence.follows or "estate",
            sequence.live,
        )


def _stated(runs: tuple[OperationRequest, ...], *, moved: bool) -> tuple[tuple[Said, ...], tuple[Section, ...]]:
    """What the newest of ``runs``, newest first, to state what it changes
    says of it: each change its playbook names, and where it leaves any
    unnamed, the steps that change something; no steps for what is ``moved``
    by name already. Only runs of the playbook the first was of: what follows
    it, as a release, is weighed on its own."""

    own = [run for run in runs if run.resource_id == runs[-1].resource_id]
    for run in own:
        recaps = [each for each in stated(run.result or {}) if each["kind"] == RECAP]
        if recaps:
            lines = change_lines(run)
            if names_every_change(recaps):
                return lines or ("None",), ()
            return lines, () if moved else steps_changed((run,))
    return (), () if moved else steps_changed(own)


def _facts(held: Any, named: tuple[Said, ...], row: Any, asked_by: str) -> tuple[Fact, ...]:
    """What it changes and acts on, and who asked; none before it is asked with nothing of its own to say."""

    on = _acts_on(held, row)
    if not (row or held.moves or on):
        return ()
    return (
        Fact("Changes", _changes(held), named),
        *(reach_fact(each.label, each.answer) for each in held.weighed),
        Fact("Acts on", Listed(*on)),
        Fact("Asked by", Quoted(asked_by)),
        Fact("Opened", row.opened_at if row else None),
        Fact("Took", Span(row.ended_at - row.opened_at) if row and row.ended_at else None),
    )


def _changes(held: Carried) -> tuple[EntityLink | str, ...]:
    """What it moves, linked to the release it moves to, each named where it moves several, as its title names one."""

    named = len(held.moves) > 1
    return tuple(
        declared_link(f"{each.what} {each.said}" if named else each.said, each.url) if each.url else each.said
        for each in held.moves
        if each.said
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
