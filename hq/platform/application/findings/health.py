"""Findings about a machine's packages, from the host health reading a run of
the host health playbook states of it: a package source a release upgrade
disabled, and security upgrades waiting.

A release upgrade disables each outside source it cannot convert and says so
nowhere else, so the packages it served stop updating with no error.
"""

import shlex
from dataclasses import dataclass

from hq.domains.control_plane.observations.host import HEALTH_KIND, SystemdName

from ..moments import moment
from ..reading_facts import OnEachMachine, ReadingRow
from ..tone import Tone
from ..topology_model import TopologyNode
from ..ui import counted, ended
from .model import FindingRule
from .steps import ByHand, Do, Plays, Why, Yours

SOURCES = "/etc/apt/sources.list.d"


@dataclass(frozen=True, slots=True)
class HostHealth(ReadingRow):
    """One machine's health as its record says it, about the machine the run named."""

    KIND = HEALTH_KIND

    machine: str = ""
    units_failed: tuple[str, ...] = ()
    upgrades_waiting: int = 0
    security_upgrades: int = 0
    sources_disabled: tuple[str, ...] = ()
    read_at: str | None = None
    security_since: str | None = None

    @property
    def through(self) -> str:
        return self.machine

    @property
    def failed(self) -> tuple[SystemdName, ...]:
        return tuple(map(SystemdName, self.units_failed))

    @property
    def security_waited(self) -> bool:
        """Whether security upgrades a reading before this one stated still
        wait: one a host installs itself on its own clock is gone by the
        next daily reading."""

        since, read = moment(self.security_since), moment(self.read_at)
        return self.security_upgrades > 0 and since is not None and read is not None and since < read


def _read_source(node: TopologyNode, row: HostHealth) -> tuple[ByHand, ...]:
    return tuple(
        step
        for name in row.sources_disabled
        for step in ByHand.on(
            node.label, "Read the disabled source", f"cat {shlex.quote(f'{SOURCES}/{name}')}", Why.NOT_GRANTED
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
    # A title for several counts them, so its gist names them.
    gist=lambda rows: ended(", ".join(rows[0].sources_disabled)) if len(rows[0].sources_disabled) > 1 else "",
    evidence=lambda row: tuple(("Source", name) for name in row.sources_disabled),
    fixes=_read_source,
)

_security_waiting = OnEachMachine(
    rule="security-upgrades-waiting",
    row=HostHealth,
    picked=lambda row: row.security_waited,
    severity=lambda _rows: Tone.ATTENTION,
    claim=lambda rows: f"{counted(rows[0].security_upgrades, 'security upgrade', 'security upgrades')} waiting",
    gist=lambda rows: ended(f"{counted(rows[0].upgrades_waiting, 'upgrade waits', 'upgrades wait')} in all"),
    evidence=lambda row: (("All upgrades waiting", f"{row.upgrades_waiting:,}"),),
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
        remedy=Yours(
            Do(
                "Convert the source to the release's format and enable it again, or delete it.",
                label="Convert the source, or delete it",
            ),
            "Whether to turn the source back on is yours to judge.",
        ),
        bars={Tone.ATTENTION: "a package source is disabled, so its packages no longer update"},
    ),
    FindingRule(
        "security-upgrades-waiting",
        "Security upgrades waiting",
        Tone.ATTENTION,
        _security_waiting,
        gathered=True,
        remedy=Plays(Do("Install the waiting upgrades.", label="Install the waiting upgrades")),
        bars={Tone.ATTENTION: "security upgrades still wait a reading after one first stated them"},
    ),
)
