"""Findings about a machine's packages, from the host health reading a run of
the host health playbook states of it: a package source a release upgrade
disabled, and security upgrades waiting.

A release upgrade disables each outside source it cannot convert and says so
nowhere else, so the packages it served stop updating with no error.
"""

import shlex
from dataclasses import dataclass
from datetime import timedelta

from hq.domains.control_plane.observations.host import HEALTH_KIND, SystemdName

from ..moments import moment
from ..reading_facts import OnEachMachine, ReadingRow
from ..tone import Tone
from ..topology_model import TopologyNode
from ..ui import counted, ended
from .model import FindingRule, Level
from .steps import ByHand, Do, Plays, Why, Yours

SOURCES = "/etc/apt/sources.list.d"
# Two of the daily runs in which a host installs its own security upgrades.
INSTALLS_ITSELF = timedelta(days=2)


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
        """Whether security upgrades have waited longer than a host that
        installs its own, once a day, leaves one (``INSTALLS_ITSELF``)."""

        since, read = moment(self.security_since), moment(self.read_at)
        return self.security_upgrades > 0 and since is not None and read is not None and read - since > INSTALLS_ITSELF


def _read_source(node: TopologyNode, row: HostHealth) -> tuple[ByHand, ...]:
    return tuple(
        step
        for name in row.sources_disabled
        for step in ByHand.on(node.label, "Read source", f"cat {shlex.quote(f'{SOURCES}/{name}')}", Why.NOT_GRANTED)
    )


_sources_disabled = OnEachMachine(
    row=HostHealth,
    picked=lambda row: bool(row.sources_disabled),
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
    row=HostHealth,
    picked=lambda row: row.security_waited,
    claim=lambda rows: f"{counted(rows[0].security_upgrades, 'security upgrade', 'security upgrades')} waiting",
    gist=lambda rows: ended(f"{counted(rows[0].upgrades_waiting, 'upgrade waits', 'upgrades wait')} in all"),
    evidence=lambda row: (("All upgrades waiting", f"{row.upgrades_waiting:,}"),),
    fixes=lambda node, _row: ByHand.on(node.label, "Install upgrades", "apt-get upgrade", Why.NOT_GRANTED),
)


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "package-source-disabled",
        "Package source disabled",
        (Level(Tone.ATTENTION, "a package source is disabled, so its packages no longer update"),),
        _sources_disabled,
        gathered=True,
        reads=HEALTH_KIND,
        remedy=Yours(
            Do("Convert the source to the release's format and enable it again, or delete it.", label="Convert source")
        ),
    ),
    FindingRule(
        "security-upgrades-waiting",
        "Security upgrades waiting",
        (Level(Tone.ATTENTION, "security upgrades have waited over 2 days"),),
        _security_waiting,
        gathered=True,
        reads=HEALTH_KIND,
        remedy=Plays(Do("Install the waiting upgrades.", label="Install upgrades")),
    ),
)
