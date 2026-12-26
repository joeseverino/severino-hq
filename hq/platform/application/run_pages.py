"""A run's own page, from its record: the command it is run through, what it
shows for itself, how long it has run and the chain of the audit log it ran in."""

import json
from collections.abc import Iterable, Mapping
from typing import Any

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest

from .automation_adoption import operation_registry
from .capabilities import capability_spec
from .command_routes import command_url
from .doors import NOBODY
from .entity_links import EntityLink, entity_link
from .history import ENTRIES, asked_by, chain_url, chains_made
from .instance_rows import way
from .labels import Listed
from .linked import Linked
from .moments import moment
from .page_body import Body, History, Readout, Section
from .pages import offered
from .pieces import Partial
from .playbook_about import reading_words
from .quoted import Quoted
from .references import Kind
from .routes import reverse
from .run_evidence import RunEvidence, TaskOutcome
from .run_preview import MachinePreview, Play, Step
from .run_reads import evidence_of
from .security import web_principal
from .sequences import named
from .tables import Below, Cell, DataTable, Fact, Field, Group, Piece, Row, names
from .work_runs import shown_result, worked_for
lazy from .instances import workflow_of


def _weighed(work: OperationRequest, record: Mapping[str, Any]) -> tuple[Fact, ...]:
    """What a preview's reader weighs before they apply it, as its open workflow says it now."""

    row = work.instance if record["check"] else None
    spec = named(row.workflow) if row is not None else None
    now = spec.carried_now(spec.being(row)) if spec is not None and row is not None and row.ended_at is None else None
    return tuple(Fact(each.label, each.answer) for each in now.weighed) if now is not None else ()


def run_sections(
    work: OperationRequest, record: Mapping[str, Any], *, workflow: EntityLink | None, user: Any
) -> tuple[Section, ...]:
    """The page of the run ``work`` for ``user``, who may open Runs: what it was asked and
    how it went, what its playbook wrote of each machine's changes, its
    readings, the chain it ran in (the press, approval and merge that set it
    going) where they may read the audit log, and what its worker answered, whole."""

    capability = record["kind"]
    who = asked_by(OperationRequest, (work,)).get(str(work.pk), NOBODY)
    evidence, result = evidence_of(record), shown_result(work.result or {})
    steps = chains_made(work) if offered(user, reverse("core:audit_list")) else ()
    asked = (
        Fact("Workflow", workflow),
        # A playbook no longer adopted has no command to link to.
        Fact(
            "Playbook",
            Quoted(record["title"]) if record["playbook"] else None,
            url=command_url(capability) if capability_spec(capability) else "",
        ),
        # A playbook's run is named by its playbook above.
        Fact(
            "Acts on",
            Cell.of(entity_link(Kind.RESOURCE, record["resource"]))
            if record["resource"] and not record["playbook"]
            else None,
        ),
        # Who asked, its approval opening the approval's entry: read as the record's ``by`` was.
        Fact("Asked by", who.asker, Linked(who.approved, who.approval_url)),
        Fact("Asked", moment(record["created_at"])),
        Fact("Reason", Quoted(record["reason"])),
        Fact("Started", moment(record["started_at"])),
        Fact("Finished", moment(record["finished_at"])),
        Fact("Duration", worked_for(record["duration_seconds"])),
        Fact("Result", Quoted(record["headline"])),
        _declared_reading(record),
        *_weighed(work, record),
        *(Fact(piece.words, Cell(piece=piece)) for piece in pieces(evidence)),
    )
    return (
        Section("Run", asked),
        *changes(record),
        Section(ENTRIES, History(steps, whole=chain_url(steps[0].events[0].trace) if steps else ""), folded=True),
        Section("Raw data", Readout(json.dumps(result, indent=2, sort_keys=True) if result else ""), folded=True),
    )


def changes(record: Mapping[str, Any]) -> tuple[Section, ...]:
    """What the playbook of the run ``record`` wrote of what it changes, a section for each machine."""

    named = evidence_of(record).names_each_machine
    return tuple(_changes(each["host"], tuple(each["lines"]), named=named) for each in record["preview"])


def _changes(host: str, lines: tuple[str, ...], *, named: bool) -> Section:
    """What the run's playbook wrote of what it changes on ``host``: a row for
    each step that changes something or failed, then the rest it wrote, folded
    but where no step did and it wrote no recap: it stopped before it had one,
    and the rest says why."""

    wrote = MachinePreview(lines)
    around = Readout(wrote.around)
    if not (wrote.plays or wrote.recap):
        return Section("Changes", (_machine(host, named=named), around))
    whole = (Section("Other output", around, folded=True), Section("Recap", Readout(wrote.recap), folded=True))
    return _steps(host, wrote, *whole, named=named)


def steps_changed(runs: Iterable[OperationRequest]) -> tuple[Section, ...]:
    """The steps that change something or failed in what the first of ``runs``
    whose playbook wrote any wrote, a section for each machine; the rest it
    wrote is on that run's page (``changes``)."""

    for run in runs:
        written = run.hosts.exclude(preview="").order_by("host").values_list("host", "preview")
        wrote = {host: MachinePreview(tuple(text.splitlines())) for host, text in written}
        if wrote:
            return tuple(_steps(host, each, named=len(wrote) > 1) for host, each in wrote.items() if each.plays)
    return ()


def _machine(host: str, *, named: bool) -> Cell:
    return Cell(parts=Listed(Cell.of(entity_link("machine", host))), fit=True) if named else Cell()


def _steps(host: str, wrote: MachinePreview, *also: Body, named: bool) -> Section:
    """A row for each step of ``wrote`` that changes something on ``host`` or failed, then ``also``."""

    several = len(wrote.machines) > 1
    return Section(
        "Changes",
        (
            _machine(host, named=named),
            DataTable(
                "Changes",
                (Field("Step"), Field("Outcome", kind="status")),
                groups=tuple(_play(play, several=several) for play in wrote.plays),
                headed=False,
                region={"empty": "No changes."},
            ),
            *also,
        ),
        counted=tuple(step for step in wrote.steps if step.changes),
    )


def _play(play: Play, *, several: bool) -> Group:
    """The steps of ``play`` under its name, how many beside
    it. Of ``several`` machines, those its steps change alike are said there
    too, and a step's own only where they are others."""

    def row(step: Step) -> Row:
        machines = names(step.machines) if several and step.machines != play.machines else None
        name = Cell(Quoted(step.name), name=True, parts=Listed(machines), below=(Below("", readout=step.text),))
        return Row((name, Cell() if step.outcome is TaskOutcome.CHANGED else Cell.state(step.outcome)))

    return Group(
        play.name,
        tuple(map(row, play.steps)),
        counted=True,
        shares=names(play.machines) if several else Listed(),
    )


def workflow_for(work: OperationRequest | ApprovalRequest, *, user: Any) -> EntityLink | None:
    """The workflow ``work`` is a step of, as ``user`` may read it, linked to
    its page (``instances.workflow_of``), whether or not it ended: what its own
    page's trail leads back to."""

    row = work.instance
    spec = named(row.workflow) if row is not None else None
    found = way(spec, row, web_principal(user)) if spec is not None and row is not None else None
    link = workflow_of(work)
    return EntityLink(found.about, link.url) if found is not None and link is not None else None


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


def pieces(evidence: RunEvidence | None) -> tuple[Piece, ...]:
    """What a piece of work shows for itself, piece by piece."""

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
    }
    return tuple(
        Piece(Partial.RUN_EVIDENCE, {"evidence": evidence, "shows": label}, words=label)
        for label, shown in held.items()
        if shown
    )
