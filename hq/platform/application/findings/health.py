"""Findings about a machine's packages, from the host health reading a run of
the host health playbook states of it: a package source a release upgrade
disabled, and security upgrades waiting.

A release upgrade disables each outside source it cannot convert and says so
nowhere else, so the packages it served stop updating with no error.
"""

import shlex
from dataclasses import dataclass
from typing import Any

from hq.domains.control_plane.observations.host import HEALTH_KIND, SystemdName

from ..reading_facts import OnEachMachine, ReadingRow
from ..tone import Tone
from ..topology_model import TopologyNode
from ..ui import agreed, counted
from .model import FindingRule, cannot_run_commands
from .steps import ByHand, Why

SOURCES = "/etc/apt/sources.list.d"


@dataclass(frozen=True, slots=True)
class HostHealth(ReadingRow):
    """One machine's health as its record says it, about the machine the run named."""

    KIND = HEALTH_KIND

    machine: str = ""
    units_failed: tuple[SystemdName, ...] = ()
    upgrades_waiting: int = 0
    security_upgrades: int = 0
    sources_disabled: tuple[str, ...] = ()

    @classmethod
    def record(cls, record: dict[str, Any], snapshot: Any) -> HostHealth:
        return cls(
            machine=str(record.get("machine") or ""),
            units_failed=tuple(SystemdName(name) for name in record.get("units_failed") or ()),
            upgrades_waiting=int(record.get("upgrades_waiting") or 0),
            security_upgrades=int(record.get("security_upgrades") or 0),
            sources_disabled=tuple(str(name) for name in record.get("sources_disabled") or ()),
        )

    @property
    def through(self) -> str:
        return self.machine


def _read_source(node: TopologyNode, row: HostHealth) -> tuple[ByHand, ...]:
    return tuple(
        step
        for name in row.sources_disabled
        for step in ByHand.on(
            node.label, f"Read what {name} served", f"cat {shlex.quote(f'{SOURCES}/{name}')}", Why.NOT_GRANTED
        )
    )


_sources_disabled = OnEachMachine(
    rule="package-source-disabled",
    row=HostHealth,
    picked=lambda row: bool(row.sources_disabled),
    severity=lambda _rows: Tone.ATTENTION,
    claim=lambda rows: (
        # The upgrade renames the file with this suffix; the source is the name before it.
        f"Package source {rows[0].sources_disabled[0].removesuffix('.disabled')} disabled"
        if len(rows[0].sources_disabled) == 1
        else f"{counted(len(rows[0].sources_disabled), 'package source', 'package sources')} disabled"
    ),
    explanation=lambda rows: agreed(
        len(rows[0].sources_disabled), "Its packages no longer update.", "Their packages no longer update."
    ),
    evidence=lambda row: tuple(("Source", name) for name in row.sources_disabled),
    fixes=_read_source,
)

_security_waiting = OnEachMachine(
    rule="security-upgrades-waiting",
    row=HostHealth,
    picked=lambda row: row.security_upgrades > 0,
    severity=lambda _rows: Tone.ATTENTION,
    claim=lambda rows: f"{counted(rows[0].security_upgrades, 'security upgrade', 'security upgrades')} waiting",
    explanation=lambda rows: agreed(rows[0].security_upgrades, "It fixes a known flaw.", "Each fixes a known flaw."),
    evidence=lambda row: (("Upgrades waiting", f"{row.upgrades_waiting:,}"),),
    fixes=lambda node, _row: ByHand.on(node.label, "Install the waiting upgrades", "apt-get upgrade", Why.NOT_GRANTED),
)


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "package-source-disabled",
        "Package source disabled",
        Tone.ATTENTION,
        _sources_disabled,
        gathered=True,
        operator_action="Convert the source to the release's format and enable it again, or delete it.",
        no_help_reason=cannot_run_commands(),
        bars={Tone.ATTENTION: "a package source is disabled, so its packages no longer update"},
    ),
    FindingRule(
        "security-upgrades-waiting",
        "Security upgrades waiting",
        Tone.ATTENTION,
        _security_waiting,
        gathered=True,
        operator_action="Install the waiting upgrades.",
        no_help_reason=cannot_run_commands(),
        bars={Tone.ATTENTION: "a security upgrade waits to be installed"},
    ),
)
