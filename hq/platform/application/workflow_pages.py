"""What a workflow instance's own page shows beside the read of it
(``sequence_reads.get_sequence``): its way as
its reader may read it, what it changes and where, who asked for it and when,
the press its row offers, and every audit entry of its chain."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from hq.domains.control_plane.models import ApprovalState, OperationRequest, WorkflowInstance

from .action_links import READ_NOW_CAPABILITY, Press, offer
from .app_update_approval import reach_fact
from .approval_review import check_first, review, title
from .decisions import decision
from .entity_links import EntityLink, declared_link, entity_link, record_link
from .held_answer import stands
from .history import ENTRIES, chains_made
from .host_recap import changed_on, states_recap
from .instance_rows import Carried, Move, asker, carried, reads
from .labels import Listed
from .linked_accounts import merger
from .page_body import Body, Change, History, Notice, Section, Steps
from .pages import PageAction, offered
from .playbook_about import change_facts
from .projection import projection_scope
from .quoted import Quoted
from .routes import reverse
from .run_pages import run_diffs
from .security import web_principal
from .sequence_reads import addressed, state_word
from .sequence_steps import Step
from .tables import Fact
from .tone import Toned


@dataclass(frozen=True, slots=True)
class WorkflowPage:
    """What the page of an instance shows, and the read set it is read again from while it may move."""

    sections: tuple[Section | Notice, ...]
    state: Toned | None
    actions: tuple[PageAction, ...]
    follows: str


def workflow_page(address: str, url: str, *, user: Any) -> WorkflowPage:
    """The page at ``url`` of what ``address`` names (``sequence_reads.addressed``),
    for ``user``, who may read it: the resource layer answered its read first."""

    principal = web_principal(user)
    with projection_scope():
        found = addressed(address, principal)
        spec, row, sequence, item = found.spec, found.row, found.way, found.item
        subject = found.subject[1] if found.subject is not None else None
        held = spec.carried_now(subject) or (carried(row) if row is not None else Carried())
        # Of its requests, those its reader may read, and those of them that wait, the first asked first.
        asked = [each for each in row.requests if reads(str(each.pk), principal)] if row else []
        waits = [review(each, principal) for each in reversed(asked) if stands(each) == ApprovalState.PENDING]
        # Each of several is decided beside what it asks, never in the head, which would not say which.
        lone = waits[0] if len(waits) == 1 else None
        listed = decision(item) if item is not None and not (len(waits) > 1 and item["asked"]) else None
        # What is moved by name says what it changes already.
        changed = _changed(row.runs) if row is not None and row.runs and not held.moves else None
        actions = (
            tuple(PageAction.of(each) for each in listed["actions"] if each.url != url and offered(user, each.url))
            if listed and (row is None or row.ended_at is None)
            else ()
        )
        if sequence.unread and (read := offer(Press(READ_NOW_CAPABILITY), principal)) is not None:
            actions = (PageAction.of(read),)
        # Undo takes no step, so it stands for none of their words.
        takes = actions
        over = row is not None and (row.ended_at is not None or sequence.stopped)
        back = row is not None and not over and spec.takes_back is not None and spec.takes_back(row) is not None
        if spec.once_ended and row is not None and (over or back) and (again := spec.once_ended(row)) is not None:
            actions = (*actions, PageAction.of(again))
        log = chains_made(*asked, *row.runs) if row and offered(user, reverse("core:audit_list")) else ()
        steps = replace(sequence, steps=tuple(map(_decided_here, sequence.steps)))
        facts = _facts(held, changed, row, asker(row, principal) if row else "")
        if lone and row:
            facts = _with(lone, facts, opens=not row.runs)
        titles = {step.title for step in steps.steps}
        return WorkflowPage(
            (
                *(_weighed(lone) if lone else ()),
                Section("Steps", Steps(steps, takes)),
                *((Section("Requested change", Change(lone["preview"])),) if lone else map(_request, waits)),
                # What a step of the page says is said there.
                Section("Details", tuple(fact for fact in facts if fact.label not in titles)),
                *(run_diffs(changed or row.runs[0]) if row is not None and row.runs and not held.moves else ()),
                Section(ENTRIES, History(log), folded=True),
            ),
            state_word(spec, sequence, row) if sequence.steps else None,
            actions,
            sequence.follows,
        )


def _decided_here(step: Step) -> Step:
    """``step`` as the page its request is decided on draws it: no link to
    itself, and what one that waits asks left to the change under it."""

    if not step.held:
        return step
    note = "" if step.standing.word is ApprovalState.PENDING else step.standing.note
    return replace(step, standing=replace(step.standing, url="", note=note))


def _weighed(card: Mapping[str, Any]) -> tuple[Notice, ...]:
    """What the reader of ``card`` (``approval_review.review``) weighs before
    they decide, and why they may not."""

    withheld = card["offer"].withheld
    return (*check_first(card["warnings"]), *((Notice("", withheld),) if withheld else ()))


def _request(card: Mapping[str, Any]) -> Section:
    """One of several requests that wait here, whole, with its own presses."""

    body: tuple[Body, ...] = (*_weighed(card), Change(card["preview"]), card["facts"])
    return Section(title(card["held"]), body, presses=tuple(map(PageAction.of, card["offer"].actions)))


def _with(card: Mapping[str, Any], facts: tuple[Fact, ...], *, opens: bool) -> tuple[Fact, ...]:
    """``facts`` with those of the one request that waits, each said once: what
    its change says is left out, and when the instance was opened where that is when it was asked."""

    said = {fact.label for fact in card["facts"] if not fact.said.says_nothing}
    said |= {row.label for row in card["preview"].changes} | ({"Opened"} if opens else set())
    return (*(fact for fact in facts if fact.label not in said), *card["facts"])


def _changed(runs: tuple[OperationRequest, ...]) -> OperationRequest | None:
    """The newest of ``runs``, newest first, to state what it changes, None
    where that is nothing. Only of the playbook the first was of: what
    follows it, as a release, is weighed on its own."""

    own = (run for run in runs if run.resource_id == runs[-1].resource_id)
    told = next((run for run in own if states_recap(run) or changed_on(run)), None)
    return told if told is not None and changed_on(told) else None


def _facts(held: Any, changed: OperationRequest | None, row: Any, asked_by: str) -> tuple[Fact, ...]:
    """What it changes and acts on, and who asked; none before it is asked with nothing of its own to say."""

    on = _acts_on(held, row)
    if not (row or held.moves or on):
        return ()
    return (
        *(Fact(each.what, Quoted(each.after)) for each in held.moves if _new(each)),
        Fact("Changes", _changes(held)),
        *(change_facts(changed) if changed is not None else ()),
        *(reach_fact(each.label, each.answer) for each in held.weighed),
        Fact("Target", Listed(*on)),
        Fact("Requested by", Quoted(asked_by)),
        merger(next(filter(None, ((run.result or {}).get("made_as") for run in row.runs)), None) if row else None),
        Fact("Opened", row.opened_at if row else None),
    )


def _new(move: Move) -> bool:
    """Whether it is a field that is given what it had nothing of, a fact of what is new."""

    return move.field and bool(move.after) and not move.before


def _changes(held: Carried) -> tuple[EntityLink | str, ...]:
    """Each version it moves, linked to the release it moves to, and named
    where it moves several, as its title names one, or where it is a field of that."""

    moves = [each for each in held.moves if not _new(each)]
    several = len(moves) > 1
    said = (
        (f"{each.what} {each.versions}" if several or each.field else each.versions, each.url)
        for each in moves
        if each.versions
    )
    return tuple(declared_link(words, url) if url else words for words, url in said)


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
