"""Findings from what the AdGuard readings say: protection, filtering, upstreams, unused names.

Read off the facts ``topology`` puts on each AdGuard connection node from
``ObservationSpec.facts``. ``RULES`` declares each rule beside the detector
that decides it.
"""

from datetime import timedelta

from hq.domains.control_plane.observations.adguard import (
    FILTERING_OFF,
    NAME_UNUSED,
    PLAIN_UPSTREAM,
    PROTECTION_OFF,
    UNUSED_AFTER_HOURS,
)

from ..entity_links import entity_link, node_link
from ..moments import Span
from ..reading_facts import OnEachConnection
from ..tone import Tone
from ..ui import counted
from .model import Finding, FindingEstate, FindingRule, Level, fact_values
from .steps import Do, Yours

_PROTECTION_OFF = OnEachConnection(PROTECTION_OFF, "Protection")
_FILTERING_OFF = OnEachConnection(FILTERING_OFF, "Filtering")
_PLAIN_UPSTREAM = OnEachConnection(
    PLAIN_UPSTREAM,
    "Unencrypted server",
    claim=lambda hosts: (
        f"Sends lookups to {', '.join(hosts) if len(hosts) <= 2 else counted(len(hosts), 'server')} unencrypted"
    ),
)


def unused_names(estate: FindingEstate) -> tuple[Finding, ...]:
    """A name AdGuard rewrites that no device looked up over the window.

    On the service's node when HQ lists the name as a service, else on the
    connection that read the log.
    """

    services = {node.label: node.id for node in estate.nodes() if node.kind == "service"}
    found = [
        Finding(
            subject=services.get(name, node.id),
            part_label=name,
            gist=f"Not looked up in {Span(timedelta(hours=UNUSED_AFTER_HOURS))} or more.",
            evidence=(
                ("Name", entity_link("service", name)),
                ("Read from", node_link(node)),
                ("Query log covers", f"{Span(timedelta(hours=UNUSED_AFTER_HOURS))} or more"),
            ),
        )
        for node in estate.nodes()
        if node.kind == "connection"
        for name in dict.fromkeys(fact_values(node, NAME_UNUSED))
    ]
    return tuple(sorted(found, key=lambda finding: finding.said))


RULES: tuple[FindingRule, ...] = (
    FindingRule(
        name="dns-protection-off",
        title="DNS protection is off",
        levels=(Level(Tone.ATTENTION, "AdGuard's protection is switched off"),),
        detect=_PROTECTION_OFF,
        claim="Protection is off",
        remedy=Yours(
            Do("Turn protection back on in AdGuard.", label="Turn on protection"),
            "HQ has no command that switches AdGuard's protection on.",
        ),
        tools=("adguard",),
    ),
    FindingRule(
        name="dns-filtering-off",
        title="DNS filtering is off",
        levels=(Level(Tone.ATTENTION, "AdGuard's filtering is switched off"),),
        detect=_FILTERING_OFF,
        claim="Filtering is off",
        remedy=Yours(
            Do("Turn filtering on under Filters, DNS blocklists in AdGuard.", label="Turn on filtering"),
            "HQ has no command that switches AdGuard's filtering on.",
        ),
        tools=("adguard",),
    ),
    FindingRule(
        name="dns-plain-upstream",
        title="DNS lookups sent unencrypted",
        levels=(Level(Tone.NEUTRAL, "an upstream server takes lookups unencrypted"),),
        detect=_PLAIN_UPSTREAM,
        remedy=Yours(
            Do(
                "Switch each to its DNS-over-TLS or DNS-over-HTTPS address in AdGuard.",
                label="Encrypt upstreams",
            ),
            "HQ has no command that changes AdGuard's upstream servers.",
        ),
        tools=("adguard",),
    ),
    FindingRule(
        name="dns-name-unused",
        title="Unused name",
        levels=(Level(Tone.NEUTRAL, "no device has looked up a name AdGuard answers for"),),
        detect=unused_names,
        claim="No device looked it up",
        remedy=Yours(
            Do(
                "Remove the service, or check its devices use AdGuard for DNS.",
                label="Check DNS",
            ),
            "HQ cannot tell whether anything still needs it.",
        ),
        unserved_names=True,
        tools=("adguard",),
    ),
)
