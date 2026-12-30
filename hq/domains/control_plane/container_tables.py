"""The containers' tables: a machine's, every container, and each image
that needs acting on. A container's standing and its status are said by one
function each, so no table can say them its own way."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from django.utils.text import get_text_list, slugify

from hq.platform.application.app_updates import update_said, update_state
from hq.platform.application.containers.facts import IMAGE
from hq.platform.application.containers.running import VULNERABLE
from hq.platform.application.containers.state import ContainerState
from hq.platform.application.display_words import Code
from hq.platform.application.entity_links import EntityLink, declared_link, entity_link
from hq.platform.application.facts import stored_snapshot
from hq.platform.application.freshness import freshness
from hq.platform.application.labels import Listed, capfirst, say
from hq.platform.application.moments import when_day
from hq.platform.application.tables import Below, Cell, DataTable, Field, Row, quiet
from hq.platform.application.tone import Phrase, Severity, Tone
from hq.platform.application.ui import counted, cut_after, ended, measured
from hq.platform.application.web_addresses import web_url

from .cells import change
from .observations.portainer import CONTAINER_KIND

# The urgent findings an image's open line names; its page lists them all.
_URGENT_SHOWN = 3


def standing_cells(item: Any) -> tuple[Cell, Cell]:
    """What is known against the version ``item`` runs, and its update as
    its finding and every count say it (``app_updates.update_said``), each a
    status led by its mark. The version it moves to is its name alone, heard
    as available, over a later release of its line."""

    standing = item.standing
    if standing.state == VULNERABLE:
        known = Cell.toned(
            standing.vulnerabilities, standing.vulnerability_tone, icon="shield", tip=standing.vulnerabilities_note
        )
    else:
        known = Cell(capfirst(standing.vulnerabilities), muted=True, tip=standing.vulnerabilities_note)
    said = update_said(item)
    if said.tone == Tone.ATTENTION:
        update = Cell.toned(said, said.tone, icon="deploy")
    elif said.tone:
        update = Cell.toned(said, said.tone, icon="check-circle", ink="context")
    else:
        update = Cell(said, muted=True, tip=standing.update_note)
    state = update_state(item)
    if state is not None and state.target and str(said) == state.target:
        update = replace(update, aloud=f"{state.target} available", lines=_later(state))
    return known, update


def _later(state: Any) -> tuple[Cell, ...]:
    """A later release of its update's line, the second fact beside the version it moves to."""

    return (Cell(state.later_said, muted=True),) if state is not None and state.later else ()


def status_cell(container: Any, up: str) -> Cell:
    """Its state where it is not running, then how long it has been up and its
    health check. One not read now adds the state it was last read in where it
    was not running: when that was is its list's to say, once (``last_reads``)."""

    if container.was is not None:
        was: ContainerState = container.was.state
        known = not was.running and was is not ContainerState.UNKNOWN
        return replace(
            Cell.state(container.state),
            lines=(Cell(say(t"{Phrase(was.label)} when last read"), muted=True),) if known else (),
        )
    check = container.check
    up = up or container.status
    checked = Listed(Cell(str(check), muted=True) if check else None, join="spaced")
    said = Cell(up, after="," if check else "", parts=checked)
    return replace(Cell.state(container.state), lines=(said,)) if not container.state.running else said


def last_reads(found: Iterable[Any]) -> tuple[tuple[EntityLink, Cell], ...]:
    """Each connection some of ``found`` are known through only as last read,
    with that reading's age, so a list says it once and not on every row."""

    read: dict[str, datetime | None] = {}
    for each in found:
        if each.was is not None:
            read.setdefault(each.connection_ref, each.observed_at)
    snapshot = stored_snapshot(CONTAINER_KIND) if read else None
    return tuple(
        (
            entity_link("connection", ref),
            Cell.reading(
                reading=freshness(CONTAINER_KIND, at),
                tried=None if snapshot is None or snapshot.answered(ref) else snapshot.read_at,
            ),
        )
        for ref, at in sorted(read.items())
    )


MACHINE_COLUMNS = (
    Field("Container", kind="identifier"),
    Field("Image", kind="identifier", drop=4),
    Field("Vulnerabilities", kind="status", drop=3),
    Field("Update", kind="status", drop=2),
    Field("Status", kind="status", css="key-col"),
)


def machine_containers(label: str, found: Sequence[Any], items: Mapping[str, Any]) -> DataTable:
    """One machine's containers, each addressed by name so a moment in the history links to its row. A
    container HQ watches leads to its own page; its compose project shows
    only when it is not its own name."""

    def cells(container: Any) -> tuple[Cell, ...]:
        item = items.get(container.name)
        standing = item.standing if item else None
        name = (
            Cell.of(entity_link("resource", container.watcher, label=container.name))
            if container.watcher
            else Cell(container.name)
        )
        stack = container.stack if container.stack and container.stack != container.name else ""
        image = (
            Cell(
                Code(standing.image.short),
                readout=True,
                tip=Code(container.image),
                parts=Listed(*quiet(standing.tag), join="spaced"),
            )
            if standing
            else Cell(Code(container.image_label), readout=True)
        )
        return (
            replace(name, lines=quiet(stack)),
            image,
            *(standing_cells(item) if item else (Cell(), Cell())),
            status_cell(container, (item.uptime if item else "") or container.uptime),
        )

    return DataTable(
        label,
        MACHINE_COLUMNS,
        tuple(Row(cells(container), id=f"container-{slugify(container.name)}") for container in found),
    )


EVERY_COLUMNS = (
    Field("Container", kind="identifier"),
    IMAGE,
    Field("Vulnerabilities", kind="status", drop=4),
    Field("Update", kind="status", drop=3),
    Field("Hardening", kind="status", css="optional-col", drop=2),
    Field("Serves", kind="identifier", css="optional-col", drop=1),
    Field("Status", kind="status", css="key-col"),
)


def every_container(found: Sequence[Any]) -> DataTable:
    """Every container, one row each: where it runs, what it runs and how it
    is pinned, its standing, how it is hardened, what it serves and its status."""

    return DataTable(
        "All containers",
        EVERY_COLUMNS,
        tuple(
            Row(
                (
                    Cell(
                        item.running.name,
                        item.url,
                        lines=(Cell("on", muted=True, parts=Listed(Cell.of(item.machine.link), join="spaced")),),
                    ),
                    IMAGE.cell(item.standing),
                    *standing_cells(item),
                    _hardening(item.hardening),
                    Cell(lines=tuple(Cell.of(entity_link("service", hostname)) for hostname in item.serves)),
                    status_cell(item.running, item.uptime),
                )
            )
            for item in found
        ),
    )


def _hardening(hardening: Any) -> Cell:
    """What its hardening checks found: the one that lets it control its
    machine, else how many pass, with what the rest would add in its tip."""

    if hardening.serious:
        return Cell.toned("Can control its machine", "serious", tip=hardening.serious_unmet)
    if hardening.measured:
        passing = measured(hardening.measured, "pass")
        every = hardening.met == hardening.measured
        said = f"All {passing}" if every else f"{hardening.met} of {passing}"
        if hardening.unread:
            said = f"{passing if every else said}, {hardening.unread} not read"
        tip = "\n".join(result.check.unmet for result in hardening.unmet)
        return Cell(said, muted=True, tip=tip, sort=str(hardening.met))
    return Cell()


NEED_COLUMNS = (
    Field("Image", kind="identifier"),
    Field("Change", drop=2),
    Field("Vulnerabilities", kind="status", drop=1),
    Field("Runs as", css="key-col"),
)


def need_table(heading: str, groups: Sequence[Mapping[str, Any]]) -> DataTable:
    """Each image a reason holds, once however many containers run it: the
    change to make and its risk, what is known against it, and where it
    runs, and the step its update stands on, else how the work HQ holds on
    it stands. Its open line says what the change takes and what it fixes."""

    return DataTable(
        heading,
        NEED_COLUMNS,
        tuple(Row(_need_cells(group), actions=(act,) if (act := group.get("act")) else ()) for group in groups),
    )


def _need_cells(group: Mapping[str, Any]) -> tuple[Cell, ...]:
    # An update no plan weighs (one its host builds) is its update's words.
    standing, plan, said, state = group["standing"], group["plan"], group.get("said"), group.get("state")
    release = plan.release if plan else None
    changes = Cell.toned(said, said.tone) if said else Cell("No newer release", muted=True)
    image = (
        replace(
            change(standing.label, state.target, url=release.url if release else "", code=True), lines=_later(state)
        )
        if state is not None and state.target
        # A version it moves to stands beside its label; any other change is its line in a narrow box.
        else Cell(standing.label, readout=True, lines=(replace(changes, shows="narrow"),) if said else ())
    )
    known = Cell.toned("Vulnerable", standing.vulnerability_tone)
    if plan and plan.fixes:
        fixes = f"the change fixes {len(plan.fixes)} of {len(standing.known_vulnerabilities)}"
        known = replace(known, lines=(Cell(fixes, muted=True),))
    elif standing.state != VULNERABLE:
        known = Cell()
    runs = tuple(
        Cell(item.running.name, item.url, muted=True, parts=Listed(Cell("on"), Cell(item.machine.name), join="spaced"))
        for item in group["containers"]
    )
    if (working := group.get("working")) and (worked := Cell.standing(working)):
        runs = (*runs, worked)
    if unoffered := group.get("unoffered"):
        runs = (*runs, Cell(unoffered, muted=True))
    return (
        replace(image, below=(Below("", _need_lines(standing, plan, said)),)),
        Cell(plan.change_label, lines=(Cell(f"risk {plan.risk}", muted=True),)) if plan else changes,
        known,
        Cell(lines=runs),
    )


def _need_lines(standing: Any, plan: Any, update: Any) -> tuple[Cell, ...]:
    """What the change takes, the tag that moved, and each advisory and urgent finding."""

    if plan:
        said = plan.risk_said
        said += f" Snapshot {counted(len(plan.data), 'mount')} first." if plan.stateful else ""
        said += f" {ended(f'Checked afterwards by {plan.verified_by[0]}')}" if plan.verified_by else ""
    else:
        said = (
            "" if update else ended(capfirst(f"{standing.summary}, and {standing.held_back or 'no newer release yet'}"))
        )
    if plan and plan.release and (published := plan.release.published_at):
        said += f" Released {when_day(published)}."
    moved = (
        (Cell.toned(f"Its tag {standing.tag} now points to a newer image than the one running.", "attention"),)
        if standing.moved_to
        else ()
    )
    advisories = tuple(
        replace(
            Cell.state(Severity.of(advisory.severity)),
            role="prose" if advisory.summary else "",
            parts=Listed(
                Cell.of(declared_link(advisory.id, web_url(advisory.url), kind="dependency")),
                Cell(advisory.summary) if advisory.summary else None,
                join="spaced",
            ),
        )
        for advisory in standing.advisories
    )
    shown, rest = cut_after(standing.urgent, _URGENT_SHOWN)
    urgent = tuple(
        replace(
            Cell.toned(Severity.of(finding.severity), "serious"),
            parts=Listed(
                Cell.of(declared_link(finding.id, web_url(finding.url), kind="dependency")),
                Cell(finding.package, readout=True),
                change(finding.installed, get_text_list(list(finding.fixed), "or")),
                join="spaced",
            ),
        )
        for finding in shown
    )
    more = quiet(measured(len(rest), "more") if rest else "")
    return (*((Cell(said, role="prose"),) if said else ()), *moved, *advisories, *urgent, *more)
