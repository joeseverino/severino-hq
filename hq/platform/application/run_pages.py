"""A run's own page, from its record: the command it is run through, what it
shows for itself, how long it has run and the chain of the audit log it ran in."""

import json
from collections.abc import Mapping
from typing import Any

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest
from hq.domains.jobs.models import JobState

from .acts import asked_by
from .app_update_approval import reach_fact
from .automation_adoption import operation_registry
from .automation_heads import acted
from .capabilities import capability_spec
from .command_routes import command_url
from .doors import NOBODY
from .entity_links import EntityLink, entity_link
from .head_rejection import rejection
from .history import ENTRIES, chain_url, chains_made
from .host_recap import few_parts, plays
from .instance_rows import handed, way
from .labels import Listed
from .linked import Linked
from .linked_accounts import merger
from .moments import moment
from .page_body import Body, History, Readout, Section
from .pages import offered
from .pieces import Partial
from .playbook_about import change_facts, reading_words
from .quoted import Quoted
from .references import Kind
from .resource_context import untold_keys
from .routes import reverse
from .run_evidence import CHECK, RunEvidence, TaskOutcome
from .run_outcome import LEFT_OUT
from .run_preview import MachinePreview, Play, Step
from .run_reads import evidence_of
from .security import web_principal
from .sequences import named, with_setup
from .tables import Below, Cell, DataTable, Fact, Field, Group, Piece, Row, names
from .work_runs import ENDED_BADLY, shown_result, worked_for
lazy from .instances import workflow_of


def _weighed(work: OperationRequest, record: Mapping[str, Any]) -> tuple[Fact, ...]:
    """What a preview's reader weighs before they apply it, as its open workflow says it now."""

    row = work.instance if record["check"] else None
    spec = named(row.workflow) if row is not None else None
    now = spec.carried_now(spec.being(row)) if spec is not None and row is not None and row.ended_at is None else None
    return tuple(reach_fact(each.label, each.answer) for each in now.weighed) if now is not None else ()


# The pieces of its evidence a run's page says outright: what it does now, and what it found served.
_SAID_OUTRIGHT = frozenset({"Now", "Certificate"})


def run_sections(
    work: OperationRequest, record: Mapping[str, Any], *, workflow: EntityLink | None, user: Any
) -> tuple[Section, ...]:
    """The page of the run ``work`` for ``user``, who may open Runs: what it
    changed, who asked and how it ended, then folded what its playbook wrote,
    how its worker went about it, the chain it ran in (the press, approval
    and merge that set it going) where they may read the audit log, and what
    its worker answered, whole."""

    who = asked_by(OperationRequest, (work,)).get(str(work.pk), NOBODY)
    result = shown_result(work.result or {})
    steps = chains_made(work) if offered(user, reverse("core:audit_list")) else ()
    changed = change_facts(work)
    shown = [Fact(piece.words, Cell(piece=piece)) for piece in pieces(evidence_of(record))]
    # What it changed is its result, once it ended well.
    said = result.get(LEFT_OUT) if changed and record["state"] == JobState.SUCCEEDED else record["headline"]
    acts_on = [entity_link("machine", host) for host in record["hosts"]]
    if record["resource"] and not record["playbook"]:
        told = record["resource"] not in untold_keys(web_principal(user))
        acts_on = [entity_link(Kind.RESOURCE, record["resource"])] if told else []
    asked = (
        Fact("Result", Quoted(said or "")),
        *_weighed(work, record),
        Fact("Rejected", rejected.why if (rejected := rejection(work) if record["check"] else None) else None),
        *(each for each in shown if each.label in _SAID_OUTRIGHT),
        Fact("Target", Listed(*acts_on)),
        Fact("Workflow", workflow),
        # Who asked, its approval opening the approval's entry: read as the record's ``by`` was.
        Fact("Requested by", who.asker, Linked(who.approved, who.approval_url)),
        merger(result.get("made_as")),
        Fact("Reason", Quoted(record["reason"])),
        Fact("Requested", moment(record["created_at"])),
        Fact("Finished", moment(record["finished_at"])),
        Fact("Duration", worked_for(record["duration_seconds"])),
    )
    capability = record["kind"]
    details = (
        # A playbook no longer adopted has no command to link to.
        Fact(
            "Playbook",
            Quoted(record["title"]) if record["playbook"] else None,
            url=command_url(capability) if capability_spec(capability) else "",
        ),
        # Each part it played, where its title only counts them.
        Fact("Parts", Listed(*map(Quoted, () if few_parts(work) else plays(work) or ()))),
        Fact("Started", moment(record["started_at"])),
        _declared_reading(record),
        *(each for each in shown if each.label not in _SAID_OUTRIGHT),
    )
    return (
        Section("Changes", changed),
        Section("Run", asked),
        *diffs(tuple((each["host"], tuple(each["lines"])) for each in record["preview"]), _with(work)),
        # Why it failed is among its tasks.
        Section("Details", details, folded=True, opened=record["state"] in ENDED_BADLY),
        Section(ENTRIES, History(steps, whole=chain_url(steps[0].events[0].trace) if steps else ""), folded=True),
        Section("Raw data", Readout(json.dumps(result, indent=2, sort_keys=True) if result else ""), folded=True),
    )


def run_diffs(run: OperationRequest) -> tuple[Section, ...]:
    """What the playbook of ``run`` wrote of what it changes, folded, a section
    for each machine it ran on, the first led by what goes with it (``_with``)."""

    written = run.hosts.exclude(preview="").order_by("host").values_list("host", "preview")
    return diffs(tuple((host, tuple(text.splitlines())) for host, text in written), _with(run))


def _with(run: OperationRequest) -> tuple[Group, ...]:
    """The files of each server that applying ``run``, a preview, lets
    through, or that it did, itself the apply or the preview of one (``WithSetup.shows``)."""

    rider, apply = with_setup(), run
    if CHECK in (run.input or {}):
        apply = acted(run) or run
    named = handed(apply).get("caddyfiles") or rider.waits(run)

    def row(file: str, diff: str) -> Row:
        return Row((Cell(Quoted(file), name=True, below=(Below("", readout=diff),)), Cell()))

    shown = ((each.partition(" ")[0], rider.shows(each)) for each in named)
    return tuple(Group(server, tuple(row(*file) for file in files), counted=True) for server, files in shown if files)


def diffs(written: tuple[tuple[str, tuple[str, ...]], ...], beside: tuple[Group, ...] = ()) -> tuple[Section, ...]:
    wrote = [(host, MachinePreview(lines)) for host, lines in written]
    first = next((host for host, each in wrote if each.plays or each.recap), None)
    found = tuple(_diff(host, each, beside if host == first else (), named=len(wrote) > 1) for host, each in wrote)
    return (
        found
        if first or not beside
        else (_fold(beside, tuple(row for group in beside for row in group.rows), Cell()), *found)
    )


def _diff(host: str, wrote: MachinePreview, beside: tuple[Group, ...], *, named: bool) -> Section:
    """What the run's playbook wrote on ``host``: a row for each step that
    changes something or failed, then the rest it wrote and its recap. A run
    that stopped before either wrote why, so that is drawn open."""

    around = Readout(wrote.around)
    if not (wrote.plays or wrote.recap):
        return Section("Output", (_machine(host, named=named), around))
    whole = (Section("Other output", around, folded=True), Section("Recap", Readout(wrote.recap), folded=True))
    several = len(wrote.machines) > 1
    plays = (*beside, *(_play(play, several=several) for play in wrote.plays))
    changed = (*(row for group in beside for row in group.rows), *(step for step in wrote.steps if step.changes))
    return _fold(plays, changed, _machine(host, named=named), *whole)


def _machine(host: str, *, named: bool) -> Cell:
    return Cell(parts=Listed(Cell.of(entity_link("machine", host))), fit=True) if named else Cell()


def _fold(groups: tuple[Group, ...], changed: tuple[object, ...], of: Body, *also: Body) -> Section:
    """A row for each file that goes with the run, then each step that changes
    something or failed, by the play it is of, then ``also``; how many ``changed``."""

    table = DataTable(
        "Diff",
        (Field("Step"), Field("Outcome", kind="status")),
        groups=groups,
        headed=False,
        region={"empty": "No changes."},
    )
    return Section("Diff", (of, table, *also), counted=changed, folded=True)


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
    return EntityLink(found.about, link.url, kind_label="Workflow") if found is not None and link is not None else None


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
    # Each by what the template draws it from, a field of the evidence, and its label, which only a reader reads.
    held = {
        "hosts": ("Machines", evidence.hosts and not evidence.machines_said),
        "profile": ("Profile", evidence.profile),
        "correlation": ("Correlation ID", evidence.correlation),
        "worker": ("Worker", evidence.worker),
        "attempts": ("Attempts", evidence.attempts > 1),
        "under_way": ("Now", evidence.under_way),
        "events": ("Tasks", evidence.events),
        "stated": ("Readings", evidence.stated),
        "consumers": ("Certificate", evidence.affected or evidence.matched),
    }
    return tuple(
        Piece(Partial.RUN_EVIDENCE, {"evidence": evidence, "shows": field}, words=label)
        for field, (label, shown) in held.items()
        if shown
    )
