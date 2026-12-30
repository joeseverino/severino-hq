from datetime import timedelta

from ....findings.steps import ByHand, Why
from ....freshness import stale_after
from .. import NOW, Ago, Example, Examples, Raised, ago, on
from ..restart_flow import edge

KIND = "host.health"
EDGE = "example-edge"
# Past how long a reading of it stands.
OUT_OF_DATE = stale_after(KIND) + timedelta(minutes=10)


def health(**said) -> dict:
    """The edge as the host health playbook states it: up a week, its clock kept, nothing failed or waiting."""

    return {
        "machine": EDGE,
        "journal_errors": 0,
        "journal_errors_by_unit": {},
        "units_failed": [],
        "upgrades_waiting": 0,
        "security_upgrades": 0,
        "sources_disabled": [],
        "clock_synchronized": True,
        "ntp_enabled": True,
        "uptime_seconds": 7 * 86400,
        **said,
    }


def on_edge(*records: dict, raises=()) -> Example:
    return Example(readings={KIND: records}, given=edge, raises=raises)


EXAMPLES = (
    Examples(
        "package-source-disabled",
        fires=(
            # The file a release upgrade disabled, and how to read what it served.
            on_edge(
                health(sources_disabled=["example-agent.sources.disabled"]),
                raises=(
                    Raised(
                        on(EDGE, "Package source example-agent.sources disabled"),
                        gist="",
                        evidence=(("Source", "example-agent.sources.disabled"),),
                        steps=(
                            ByHand(
                                "Read source",
                                f'ssh {EDGE} "sudo cat /etc/apt/sources.list.d/example-agent.sources.disabled"',
                                Why.NOT_GRANTED,
                                EDGE,
                            ),
                        ),
                    ),
                ),
            ),
            on_edge(
                health(sources_disabled=["example-a.list.disabled", "example-b.sources.disabled"]),
                raises=(on(EDGE, "2 package sources disabled"),),
            ),
        ),
        quiet=(
            on_edge(health()),
            # A machine's own reading out of date is withheld, whenever another was read.
            on_edge(
                health(sources_disabled=["example-a.list.disabled"], read_at=Ago(OUT_OF_DATE)),
                health(machine="example-other", read_at=NOW),
            ),
        ),
    ),
    Examples(
        "security-upgrades-waiting",
        fires=(
            # Still waiting past two of the host's own daily installs.
            on_edge(
                health(
                    upgrades_waiting=12,
                    security_upgrades=3,
                    security_since=ago(days=2, hours=1).written(),
                    read_at=NOW.written(),
                ),
                raises=(
                    Raised(
                        on(EDGE, "3 security upgrades waiting"),
                        evidence=(("All upgrades waiting", "12"),),
                        steps=(
                            ByHand(
                                "Install upgrades",
                                f'ssh {EDGE} "sudo apt-get upgrade"',
                                Why.NOT_GRANTED,
                                EDGE,
                            ),
                        ),
                    ),
                ),
            ),
        ),
        quiet=(
            # Upgrades waiting that fix no flaw.
            on_edge(health(upgrades_waiting=12)),
            # Waiting two days, which a host's own daily install may yet end.
            on_edge(health(security_upgrades=3, security_since=ago(days=2).written(), read_at=NOW.written())),
        ),
    ),
)
