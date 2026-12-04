from datetime import timedelta

from ....findings.steps import ByHand, Why
from ....freshness import stale_after
from .. import NOW, Example, Examples, Raised, ago, on, stored
from .reboot import edge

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
                        explanation="Its packages no longer update.",
                        evidence=(("Source", "example-agent.sources.disabled"),),
                        steps=(
                            ByHand(
                                "Read the disabled source",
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
            # A reading out of date is withheld.
            Example(
                readings={KIND: stored(health(sources_disabled=["example-a.list.disabled"]), age=OUT_OF_DATE)},
                given=edge,
            ),
        ),
    ),
    Examples(
        "security-upgrades-waiting",
        fires=(
            # Still waiting a daily reading after one first stated them.
            on_edge(
                health(
                    upgrades_waiting=12,
                    security_upgrades=3,
                    security_since=ago(days=1).written(),
                    read_at=NOW.written(),
                ),
                raises=(
                    Raised(
                        on(EDGE, "3 security upgrades waiting"),
                        presses=("Install the waiting upgrades",),
                        evidence=(("All upgrades waiting", "12"),),
                        steps=(
                            ByHand(
                                "Install the waiting upgrades",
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
            # First stated by this reading: a host installs them itself by the next.
            on_edge(health(security_upgrades=3, security_since=NOW.written(), read_at=NOW.written())),
        ),
    ),
)
