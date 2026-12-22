"""The containers' tables: a machine's, every container, and each image
that needs acting on. A container's standing and its status are said by one
function each, so no table can say them its own way."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from django.utils.text import get_text_list, slugify

from hq.platform.application.app_updates import update_said, update_state
from hq.platform.application.containers.running import VULNERABLE
from hq.platform.application.display_words import Code
from hq.platform.application.entity_links import declared_link, entity_link
from hq.platform.application.figured import Figure
from hq.platform.application.labels import Listed, capfirst
from hq.platform.application.moments import moment, when_day
from hq.platform.application.tables import Below, Cell, DataTable, Row, TableColumn, quiet
from hq.platform.application.tone import Severity, Tone
from hq.platform.application.ui import counted, ended, measured
from hq.platform.application.web_addresses import web_url

from .cells import change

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
    health check."""

    check = container.check
    up = up or container.status
    # How long it has been up orders the column, where HQ counted it (``up_for``).
    lasted = str(up.figure) if isinstance(up, Figure) else ""
    checked = Listed(Cell(str(check), muted=True, title=capfirst(check.said)) if check else None, join="spaced")
    said = Cell(f"{up},", parts=checked, sort=lasted) if check else Cell(up)
    return replace(Cell.state(container.state), lines=(said,)) if not container.state.running else said


MACHINE_COLUMNS = (
    TableColumn("Container", kind="identifier"),
    TableColumn("Image", kind="identifier", drop=4),
    TableColumn("Vulnerabilities", kind="status", drop=3),
    TableColumn("Update", kind="status", drop=2),
    TableColumn("Ports", kind="identifier", css="optional-col", drop=1),
    TableColumn("Status", kind="status", css="key-col"),
)


def machine_containers(label: str, found: Sequence[Any], items: Mapping[str, Any]) -> DataTable:
    """One machine's containers, those on show or those folded away, each
    addressed by name so a moment in the history links to its row. A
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
            Cell(container.published),
            status_cell(container, (item.uptime if item else "") or container.uptime),
        )

    return DataTable(
        label,
        MACHINE_COLUMNS,
        tuple(Row(cells(container), id=f"container-{slugify(container.name)}") for container in found),
    )


EVERY_COLUMNS = (
    TableColumn("Container", kind="identifier"),
    TableColumn("Image", kind="identifier", drop=5),
    TableColumn("Vulnerabilities", kind="status", drop=4),
    TableColumn("Update", kind="status", drop=3),
    TableColumn("Hardening", kind="status", css="optional-col", drop=2),
    TableColumn("Serves", kind="identifier", css="optional-col", drop=1),
    TableColumn("Status", kind="status", css="key-col"),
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
                    _image(item.standing),
                    *standing_cells(item),
                    _hardening(item.posture),
                    Cell(lines=tuple(Cell.of(entity_link("service", hostname)) for hostname in item.serves)),
                    status_cell(item.running, item.uptime),
                )
            )
            for item in found
        ),
    )


def _image(standing: Any) -> Cell:
    """The image by its short name, then its tag, how it is pinned and when it was built."""

    if standing.pinned:
        pinned = Cell("locked", tip="Pinned to its digest, so a moved tag does not change it.")
    elif standing.built_here:
        pinned = Cell("built on its host")
    else:
        pinned = Cell("tag only", tip="It runs whatever the tag pointed at when it was pulled.")
    built = Cell(f"built {when_day(standing.built)}") if standing.built else None
    return Cell(
        Code(standing.image.short),
        readout=True,
        lines=(Cell(standing.tag or "no version tag", muted=True, parts=Listed(pinned, built)),),
    )


def _hardening(posture: Any) -> Cell:
    """What its hardening checks found: the one that lets it control its
    machine, else how many are left to fix, else how many pass."""

    if posture.serious:
        return Cell.toned("Can control its machine", "serious", tip=posture.serious_unmet)
    if posture.unmet:
        return Cell(
            f"{len(posture.unmet)} to fix",
            tip="\n".join(result.check.unmet for result in posture.unmet),
            sort=str(posture.met),
        )
    if posture.measured:
        passing = measured(posture.measured, "pass")
        said = f"All {passing}" if posture.met == posture.measured else f"{posture.met} of {passing}"
        return Cell(said, muted=True, sort=str(posture.met))
    return Cell()


NEED_COLUMNS = (
    TableColumn("Image", kind="identifier"),
    TableColumn("Change", drop=2),
    TableColumn("Known", kind="status", drop=1),
    TableColumn("Runs as", css="key-col"),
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
    release = (plan.release if plan else None) or {}
    image = (
        replace(change(standing.label, state.target, url=release.get("url", ""), code=True), lines=_later(state))
        if state is not None and state.target
        else Cell(standing.label, readout=True)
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
        Cell(plan.change_label, lines=(Cell(f"risk {plan.risk}", muted=True),))
        if plan
        else Cell.toned(said, said.tone)
        if said
        else Cell("No newer release", muted=True),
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
    if plan and plan.release and (published := moment(plan.release.get("published"))):
        said += f" Released {when_day(published)}."
    moved = (
        (Cell.toned(f"Its tag {standing.tag} now points to a newer image than the one running.", "attention"),)
        if standing.moved_to
        else ()
    )
    advisories = tuple(
        replace(
            Cell.state(Severity.of(advisory["severity"])),
            role="prose" if advisory.get("summary") else "",
            parts=Listed(
                Cell.of(declared_link(advisory["id"], web_url(advisory.get("url", "")), kind="dependency")),
                Cell(advisory["summary"]) if advisory.get("summary") else None,
                join="spaced",
            ),
        )
        for advisory in standing.advisories
    )
    urgent = tuple(
        replace(
            Cell.toned(Severity.of(finding["severity"]), "serious"),
            parts=Listed(
                Cell.of(declared_link(finding["id"], web_url(finding.get("url", "")), kind="dependency")),
                Cell(finding["package"], readout=True),
                change(finding["installed"], get_text_list(list(finding["fixed"]), "or")),
                join="spaced",
            ),
        )
        for finding in standing.urgent[:_URGENT_SHOWN]
    )
    return (*((Cell(said, role="prose"),) if said else ()), *moved, *advisories, *urgent)
