"""A run's own page, from its record: the command it is run through, what it
shows for itself, how long it has run and the chain of the audit log it ran in."""

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from django.utils import timezone

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest
from hq.domains.jobs.models import JobState

from .automation_runs import operation_registry
from .capabilities import capability_spec
from .command_routes import command_url
from .doors import NOBODY
from .entity_links import EntityLink, entity_link
from .history import ENTRIES, asked_by, chain_url, chains_made
from .instance_rows import may_read
from .labels import Listed
from .linked import Linked
from .moments import Span, moment
from .page_body import Body, History, Readout, Section
from .pages import offered
from .pieces import Partial
from .playbook_about import reading_words
from .quoted import Quoted
from .routes import reverse
from .run_preview import MachinePreview, Part
from .run_reads import evidence_of
from .security import web_principal
from .sequences import named
from .tables import Cell, Fact, Piece


def run_sections(record: Mapping[str, Any], *, workflow: EntityLink | None, user: Any) -> tuple[Section, ...]:
    """The run's page for ``user``, who may open Runs: what it was asked and
    how it went, what its playbook wrote of each machine's changes, its
    readings as stated, and the chain it ran in (the press, approval and merge
    that set it going) where they may read the audit log."""

    capability = record["kind"]
    work = OperationRequest(pk=record["id"])
    who = asked_by(OperationRequest, (work,)).get(str(work.pk), NOBODY)
    evidence, worked = evidence_of(record), _duration(record)
    steps = chains_made(work) if offered(user, reverse("core:audit_list")) else ()
    asked = (
        Fact("Workflow", workflow),
        # A playbook no longer adopted has no command to link to.
        Fact(
            "Playbook",
            Quoted(record["title"]) if record["playbook"] else None,
            url=command_url(capability) if capability_spec(capability) else "",
        ),
        # Who asked, its approval opening the approval's entry: read as the record's ``by`` was.
        Fact("Asked by", who.asker, Linked(who.approved, who.approval_url)),
        Fact("Asked", moment(record["created_at"])),
        Fact("Reason", Quoted(record["reason"])),
        Fact("Started", moment(record["started_at"])),
        Fact("Finished", moment(record["finished_at"])),
        Fact("Duration", None if worked is None else Span(timedelta(seconds=worked))),
        Fact("Result", Quoted(record["headline"])),
        _declared_reading(record),
        *(Fact(piece.words, Cell(piece=piece)) for piece in pieces(evidence)),
    )
    return (
        Section("Run", asked),
        *(
            _changes(each["host"], tuple(each["lines"]), named=evidence.names_each_machine)
            for each in record["preview"]
        ),
        Section("Raw data", Readout(evidence.raw_readings), folded=True),
        Section(ENTRIES, History(steps, whole=chain_url(steps[0].events[0].trace) if steps else ""), folded=True),
    )


def _changes(host: str, lines: tuple[str, ...], *, named: bool) -> Section:
    """What the run's playbook wrote of what it changes on ``host``, folded at each task."""

    machine = Cell(parts=Listed(Cell.of(entity_link("machine", host))), fit=True) if named else Cell()
    return Section("Changes", (machine, *map(_part, MachinePreview(host, lines).parts)))


def _part(part: Part) -> Body:
    wrote = Readout("\n".join(part.lines))
    if not part.name:
        return wrote
    return Section(part.name, wrote, aside=part.outcome, folded=True) if part.lines else Cell(part.name, name=True)


def workflow_for(work: OperationRequest | ApprovalRequest, *, user: Any) -> EntityLink | None:
    """The workflow ``work`` is a step of, as ``user`` may read it, linked to
    its page (``SequenceSpec.url``), whether or not it ended: what its own
    page's trail leads back to."""

    row = work.instance
    spec = named(row.workflow) if row is not None else None
    if row is None or spec is None or not may_read(row, web_principal(user)):
        return None
    return EntityLink(row.title, spec.url(row))


def _declared_reading(record: Mapping[str, Any]) -> Fact:
    """Each reading the run's playbook, as adopted now, declares it states
    that the run has not stated (yet), in words, and whether the run ended
    without it. It says nothing once each is stated, where the run's readings show
    it, and for a playbook that declares none or is no longer adopted."""

    manifest = operation_registry().get(record["playbook"]) if record["playbook"] else None
    stated = {str(each.get("kind")) for each in record["stated"]}
    missing = [kind for kind in (manifest.readings if manifest else ()) if kind not in stated]
    unstated = "Not stated" if missing and record["finished_at"] else None
    return Fact("Reading", "; ".join(map(reading_words, missing)), unstated)


def _duration(record: Mapping[str, Any]) -> float | None:
    """How long the run worked, or has worked so far while it runs; None before it starts."""

    if record["duration_seconds"] is not None:
        return float(record["duration_seconds"])
    started = moment(record["started_at"])
    if started is None or record["state"] != JobState.RUNNING:
        return None
    return max(0.0, (timezone.now() - started).total_seconds())


def pieces(evidence: Any) -> tuple[Piece, ...]:
    """What a piece of work shows for itself, piece by piece, from its
    ``RunEvidence`` or its record (``run_reads.RunRecord``), which names each alike."""

    if not evidence:
        return ()
    held = {
        "Machines": evidence.hosts and not evidence.machines_said,
        "Profile": evidence.profile,
        "Correlation": evidence.correlation,
        "Claimed by": evidence.worker,
        "Attempts": evidence.attempts > 1,
        "Now": evidence.under_way,
        "Tasks": evidence.events,
        "Readings": evidence.stated,
        "Certificate": evidence.affected or evidence.matched,
        "Raw result": evidence.raw,
    }
    return tuple(
        Piece(Partial.RUN_EVIDENCE, {"evidence": evidence, "shows": label}, words=label)
        for label, shown in held.items()
        if shown
    )
