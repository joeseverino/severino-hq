"""Findings about whether a machine the estate depends on is there at all.

A machine Tailscale has not seen for ``OFFLINE_AFTER`` that holds something
(a declaration, a name it serves, a container, a role) is offline. A person's
laptop asleep or phone away is normal, not an outage, so a personal device is
never raised. Read from the estate (``estate.estate_reading``) and raised under
Estate, about the machine's own node.
"""

from datetime import timedelta

from .answer_clock import reached
from .findings.model import Finding, FindingEstate, FindingRule, opens
from .findings.steps import Do, Yours
from .moments import Span, moment, when
from .references import Kind
from .tone import Tone
from .ui import counted, ended
lazy from .estate import estate_reading
lazy from .service_list import served_on

OFFLINE = "machine-offline"
# A machine that holds something for the estate and has been offline this long
# is a finding. Shorter gaps are restarts.
OFFLINE_AFTER = timedelta(hours=1)


def _holds_something(machine) -> bool:
    return bool(
        machine.declaration or served_on(machine.name) or machine.containers or machine.roles or machine.runs_hq
    )


def _offline(_estate: FindingEstate) -> tuple[Finding, ...]:
    found = []
    for machine in estate_reading().machines:
        presence = machine.presence
        if presence is None or presence.online or presence.personal or not _holds_something(machine):
            continue
        seen = moment(presence.last_seen)
        if seen is None or seen.year < 2000 or not reached(seen + OFFLINE_AFTER):
            continue
        what = ", ".join(role.label for role in machine.roles)
        serves = served_on(machine.name)
        found.append(
            Finding(
                rule=OFFLINE,
                subject=Kind.MACHINE.of(machine.name),
                claim="Offline",
                severity=Tone.SERIOUS if serves or machine.roles or machine.runs_hq else Tone.ATTENTION,
                gist=ended(
                    f"Last seen {when(seen)}" + (f"; it serves {counted(len(serves), 'name')}" if serves else "")
                ),
                evidence=(("Last seen by Tailscale", when(seen)), *((("Role", what),) if what else ())),
                primary=opens("Open machine", machine.url),
            )
        )
    return tuple(found)


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        OFFLINE,
        "Machines offline",
        Tone.ATTENTION,
        _offline,
        remedy=Yours(
            Do("Bring it back at the machine: power, network, then Tailscale.", label="Bring the machine back"),
            "HQ has no power or console access to machines.",
        ),
        bars={
            Tone.SERIOUS: f"a machine that serves a name or a role has been away for {Span(OFFLINE_AFTER)}",
            Tone.ATTENTION: f"a machine that serves no name or role has been away for {Span(OFFLINE_AFTER)}",
        },
        clears="Tailscale sees the machine again",
        domain="hq.estate",
        gathered=True,
    ),
)
