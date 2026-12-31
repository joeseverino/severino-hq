"""The ports of a machine or of one app there, and the paths a firewall lets out, as their pages draw them."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from hq.platform.application.action_links import Press
from hq.platform.application.display_words import Code
from hq.platform.application.entity_links import EntityLink, container_link, entity_link, port_anchor, way_out_anchor
from hq.platform.application.figured import Figure
from hq.platform.application.firewall_change import SET
from hq.platform.application.integration_specs import ADD
from hq.platform.application.labels import Listed, capfirst
from hq.platform.application.locate import machines_index
from hq.platform.application.machine_ports import (
    PortState,
    applied,
    firewall_of,
    listed_as,
    of_container,
    ports_and_ways_out,
)
from hq.platform.application.page_body import Section
from hq.platform.application.pages import PageAction
from hq.platform.application.policy_links import PolicyNames, names_said
from hq.platform.application.quoted import Quoted
from hq.platform.application.tables import Below, Cell, DataTable, Field, Group, Row, Said
from hq.platform.application.tone import Tone
lazy from hq.domains.control_plane.observations.firewall import FirewallList
lazy from hq.platform.application.answers.machine import FirewallPathPart, PathEndPart, PortPart
lazy from hq.platform.application.machines import Machine

_BLOCKED_FOLD, _HERE_FOLD = "ports-blocked", "ports-here"


class _Ends:
    """What each end of a machine's paths is called: a container or a machine
    by its page, else in the list's words, else by the list's name."""

    def __init__(self, machine: Machine) -> None:
        self.machine = machine.name
        self.watchers: Mapping[str, str] = {each.name: each.watcher for each in machine.containers}

    def container(self, name: str) -> EntityLink:
        return container_link(self.machine, name, self.watchers.get(name, ""))

    def of(self, end: PathEndPart) -> Said:
        if end["container"]:
            return self.container(end["container"])
        if machine := machines_index().named(end["said"] or end["name"]):
            return entity_link("machine", machine)
        return Quoted(capfirst(end["said"])) if end["said"] else Code(end["name"])

    def leading(self, end: PathEndPart, path: FirewallPathPart) -> Cell:
        """The end a path's row is told by: that HQ needs it beside, its name and reason in the opened row."""

        reason = Cell(Code(path["name"]), readout=True, parts=Listed(Cell(Quoted(path["reason"]))))
        said = Cell.saying(self._needed(end, path))
        return replace(said, role="prose" if path["fixed"] else "", below=(Below("", (reason,)),))

    def _needed(self, end: PathEndPart, path: FirewallPathPart) -> Listed[Said]:
        return Listed(self.of(end), Cell("Required by HQ", muted=True) if path["fixed"] else None)

    def held(self, port: PortPart) -> Cell:
        """``holding``, over whom its one rule lets in where the box has no room for that column."""

        holder = Cell.saying(self.holding(port))
        if len(port["paths"]) != 1:
            return holder
        (path,) = port["paths"]
        opened = Cell.saying(Listed(Cell("From"), self._needed(path["source"], path), join="spaced"))
        return replace(holder, lines=(replace(opened, muted=True, role="prose", shows="narrow"),))

    def holding(self, port: PortPart) -> Said:
        if port["containers"]:
            return _together(map(self.container, port["containers"]))
        targets = {path["target"]["name"]: path["target"] for path in port["paths"]}
        return _together(map(self.of, targets.values())) if targets else Quoted(port["serves"]) or None


def _together(said: Iterable[Said]) -> Said:
    """One thing as itself, several as a run."""

    each = tuple(said)
    return each[0] if len(each) == 1 else Listed(*each)


def _rules(ports: Iterable[PortPart]) -> tuple[PortPart, ...]:
    """Each rule of each port as a row of its own, one between two programs of
    the machine last and never the tailnet's. A port no rule opens to anyone
    outside keeps a row where it says something the rules do not."""

    rows: list[PortPart] = []
    for port in ports:
        between = [path for path in port["paths"] if path["leads"] == "between"]
        opening = [path for path in port["paths"] if path not in between]
        if not opening and not (between and port["state"] == PortState.HERE):
            rows.append({**port, "paths": [], "protocols": []})
        rows += ({**port, "paths": [path], "protocols": path["protocols"]} for path in opening)
        rows += (
            {**port, "paths": [path], "protocols": path["protocols"], "tailnet": [], "state": PortState.HERE}
            for path in between
        )
    return tuple(rows)


def _row(
    machine: str,
    columns: Iterable[Field[Any]],
    thing: Any,
    paths: Iterable[FirewallPathPart],
    folded: str = "",
    at: str = "",
) -> Row:
    edits = (PageAction.of(Press(SET, {"server": machine, "name": path["name"]})) for path in paths)
    actions = tuple(each for each in edits if each is not None)
    return Row(tuple(column.cell(thing) for column in columns), id=at, folded=folded, actions=actions)


def _add(machine: str, held: FirewallList | None, app: str = "") -> PageAction | None:
    """The press that adds a path to a list HQ can read, to ``app`` where one is named."""

    if held is None or held["fault"]:
        return None
    return PageAction.of(Press(SET, {"server": machine}, {"target": app} if app else {}, variant=ADD))


def _over(protocols: list[str]) -> Said:
    """What a port is open over, where that is more than TCP."""

    return Cell(" and ".join(each.upper() for each in protocols), muted=True) if "udp" in protocols else None


def _port(port: PortPart) -> Said:
    refused = Cell.state(PortState.FIREWALL_BLOCKS) if port["state"] == PortState.FIREWALL_BLOCKS else None
    return Listed(Figure(str(port["port"]), port["port"]), _over(port["protocols"]), refused, join="spaced")


def _columns(ends: _Ends, machine: Machine, *, listed: bool, app: bool = False) -> tuple[Field[PortPart], ...]:
    """What each port says: on an ``app``'s own page no holder, and in a word where it stands, which no fold there heads."""

    names = PolicyNames()

    def opens(port: PortPart) -> Said:
        if not port["paths"]:
            state = PortState(port["state"])
            if state == PortState.OPEN:
                return Cell("Opened by the server's setup", muted=True)
            # The port's own mark says that its firewall blocks what the tailnet lets in.
            return Cell(capfirst(state.label), muted=True) if app and state != PortState.FIREWALL_BLOCKS else None
        (path,) = port["paths"]
        return ends.leading(path["source"], path)

    return (
        Field("Port", kind="identifier", value=_port),
        *(
            ()
            if app
            else (Field("Used by", kind="identifier", css="key-col", value=ends.held if listed else ends.holding),)
        ),
        *((Field("Allowed from", css="key-col" if app else "", value=opens),) if listed else ()),
        *(
            (Field("Tailscale", kind="identifier", drop=1, value=lambda port: names_said(names.of(port["tailnet"]))),)
            if machine.presence is not None
            else ()
        ),
    )


def _ports_table(machine: str, columns: tuple[Field[PortPart], ...], ports: Sequence[PortPart]) -> DataTable:
    """Each rule of each port, those the firewall blocks and those nothing outside
    the machine reaches each folded away under what they are."""

    ports = _rules(ports)
    # A port of several rows is linked to at its first.
    lands = {port["port"]: port for port in reversed(ports)}

    def rows(states: set[PortState], folded: str = "") -> tuple[Row, ...]:
        return tuple(
            _row(
                machine,
                columns,
                port,
                port["paths"],
                folded,
                port_anchor(port["port"]) if lands[port["port"]] is port else "",
            )
            for port in ports
            if port["state"] in states
        )

    # A port the tailnet opens for nothing stays in sight, though no fold's heading says it.
    first = rows({PortState.OPEN, PortState.FIREWALL_BLOCKS})
    folds = tuple(
        Group(label, held, counted=True, folds=fold)
        for label, state, fold in (
            (capfirst(PortState.BLOCKED), PortState.BLOCKED, _BLOCKED_FOLD),
            (capfirst(PortState.HERE), PortState.HERE, _HERE_FOLD),
        )
        if (held := rows({state}, fold))
    )
    if not folds:
        return DataTable("Ports", columns, first)
    return DataTable("Ports", columns, groups=(*((Group("", first),) if first else ()), *folds))


def _paths_table(label: str, ends: _Ends, paths: Sequence[FirewallPathPart], *, whose: bool) -> DataTable:
    """Each path to another place or program, from which app where ``whose``, at which ports."""

    columns = (
        *(
            (
                Field[FirewallPathPart](
                    "From", kind="identifier", value=lambda path: ends.leading(path["source"], path)
                ),
                Field[FirewallPathPart]("To", css="key-col", value=lambda path: ends.of(path["target"])),
            )
            if whose
            else (
                Field[FirewallPathPart]("To", kind="identifier", value=lambda path: ends.leading(path["target"], path)),
            )
        ),
        Field[FirewallPathPart](
            "Port",
            kind="identifier",
            css="key-col",
            value=lambda path: Listed(
                Listed(*map(str, path["ports"])) if path["ports"] else "Any",
                _over(path["protocols"]),
                join="spaced",
            ),
        ),
    )
    return DataTable(
        label,
        columns,
        tuple(_row(ends.machine, columns, path, (path,), at=way_out_anchor(path["name"])) for path in paths),
    )


def machine_ports(machine: Machine) -> tuple[Section, ...]:
    """Every port of a machine, and what its firewall lets out where it has a list."""

    ends, (ports, ways_out), held = _Ends(machine), ports_and_ways_out(machine), firewall_of(machine.name)
    fault = held["fault"] if held is not None else ""
    listed = held is not None and not fault
    unread = replace(Cell.toned("Firewall list has an error", Tone.ATTENTION), parts=Listed(Cell(Quoted(fault))))
    table = _ports_table(machine.name, _columns(ends, machine, listed=listed), ports)
    return (
        Section(
            "Firewall" if held is not None else "Ports",
            (unread, table) if fault else table,
            id="ports",
            aside=applied(machine.name) if listed else None,
            presses=(_add(machine.name, held),),
        ),
        Section("Outbound", _paths_table("Outbound", ends, ways_out, whose=True), folded=True),
    )


def container_ports(machine: Machine, name: str) -> tuple[Section, ...]:
    """The ports one container of a machine holds, and what its firewall lets it open."""

    ends, (ports, ways_out), held = _Ends(machine), of_container(machine, name), firewall_of(machine.name)
    columns = _columns(ends, machine, listed=held is not None and not held["fault"], app=True)
    return (
        Section(
            "Ports",
            DataTable(
                "Ports", columns, tuple(_row(machine.name, columns, port, port["paths"]) for port in _rules(ports))
            ),
            presses=(_add(machine.name, held, listed_as(machine, name)),),
        ),
        Section("Outbound", _paths_table("Outbound", ends, ways_out, whose=False)),
    )
