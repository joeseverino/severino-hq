"""Findings about the tailnet's policy and settings."""

from collections import defaultdict

from django.utils.text import get_text_list

from hq.domains.control_plane.provider_adapters.tailscale import TAILNET_KIND
from hq.domains.control_plane.providers import PROVIDERS

from . import trusted_networks
from .action_links import Press
from .findings.model import (
    Finding,
    FindingEstate,
    FindingRule,
    Level,
)
from .findings.steps import Do, Runs, Yours
from .reading_facts import OnEachConnection
from .tailnet_loopback import GRANT_REACHES_ONLY_LOOPBACK, LoopbackGrant, loopback_grants
from .tone import Tone
from .ui import agreed, counted, ended
lazy from .adoption import ADOPT, unmanaged
lazy from .tailnet import POLICY_KIND, declaration


def _several(names: tuple[str, ...]) -> str:
    """The names a claim about several only counts; a claim about one says it."""

    return ended(", ".join(names)) if len(names) > 1 else ""


def _manages() -> tuple[Press, ...]:
    """The press that manages the policy HQ found, which a fix here then amends, while it can be."""

    return tuple(
        Press(ADOPT, {"kind": found.kind, "token": found.token})
        for found in unmanaged()
        if found.kind == POLICY_KIND and not found.observed_only
    )


# Device approval is off: any valid auth key adds a device with no review.
_DEVICES_JOIN_WITHOUT_APPROVAL = OnEachConnection("devices-join-unapproved")
# A group with no members that a grant or shell rule still names.
_EMPTY_GROUP_GRANTED = OnEachConnection(
    "empty-group-granted",
    "Empty group",
    claim=lambda groups: (
        f"{groups[0]} has no members but is still granted access"
        if len(groups) == 1
        else f"{counted(len(groups), 'group has', 'groups have')} no members but are still granted access"
    ),
    gist=_several,
    offers=_manages,
)
# A tag a grant names that no device carries: the policy and the devices disagree.
_TAG_GRANTED_TO_NOBODY = OnEachConnection(
    "tag-granted-to-nobody",
    "Tag",
    claim=lambda tags: (
        f"{tags[0]} is granted access but no device has it"
        if len(tags) == 1
        else f"{counted(len(tags), 'tag is', 'tags are')} granted access but no device has them"
    ),
    gist=_several,
    offers=_manages,
)
# A tailnet resolver that is the address of no tailnet device: clients reach it
# through a subnet router or the internet, so it sees one source address for
# all of them rather than each device.
_TAILNET_DNS_OFF_TAILNET = OnEachConnection(
    "tailnet-dns-off-tailnet",
    "DNS server",
    claim=lambda resolvers: (
        f"Tailnet DNS points at {', '.join(resolvers)}, which "
        f"{agreed(len(resolvers), 'is not a tailnet address', 'are not tailnet addresses')}"
    ),
)


def _managed_policy(_finding: Finding, _node: object) -> str:
    """The tailnet policy HQ declares, whose amendment its capabilities
    re-derive from the declaration and write through the gated policy kind,
    so a person still consents; "" where HQ declares none."""

    return declaration()


def _grant_reaches_only_loopback(estate: FindingEstate) -> tuple[Finding, ...]:
    """A grant opens a port on a machine where what HQ knows listens there binds only loopback.

    The port is open in the policy for nothing HQ knows of, and a policy test
    that accepts it keeps it so. What the card claims is only what HQ read.
    """

    grants = loopback_grants()
    if not grants:
        return ()
    providers = PROVIDERS[TAILNET_KIND].connection_providers
    return tuple(
        _loopback_finding(node, grants)
        for node in estate.nodes()
        if node.kind == "connection" and node.provider in providers
    )


def _loopback_finding(node, grants: tuple[LoopbackGrant, ...]) -> Finding:
    held = {(port.machine, port.number): port for item in grants for entry in item.ports for port in entry.held}
    names = defaultdict(list)
    for port in held.values():
        names[port.machine].append(port.label)
    where = get_text_list([f"{get_text_list(served, 'and')} on {machine}" for machine, served in names.items()], "and")
    entries = {entry.entry for item in grants for entry in item.ports}
    return Finding(
        subject=node.id,
        claim=f"Policy allows {next(iter(entries)) if len(entries) == 1 else counted(len(entries), 'port')}, "
        f"which only {agreed(len(entries), 'listens', 'listen')} on the machine itself",
        gist=f"{where} {agreed(len(held), 'answers', 'answer')} only on the machine itself.",
        offers=_manages(),
        evidence=tuple(
            evidence
            for item in grants
            for evidence in (
                ("Grant", _whom(item)),
                *(
                    (
                        "Port",
                        f"{port.machine} {entry.entry}, {port.label} at {get_text_list(list(port.bound_at), 'and')}",
                    )
                    for entry in item.ports
                    for port in entry.held
                ),
            )
        ),
    )


def _whom(item: LoopbackGrant) -> str:
    return f"{', '.join(item.grant.get('src') or ())} to {', '.join(item.grant.get('dst') or ())}"


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "tag-granted-to-nobody",
        "Tag no device has",
        (Level(Tone.NEUTRAL, "the policy grants a tag that no device carries"),),
        _TAG_GRANTED_TO_NOBODY,
        remedy=Runs(
            "infrastructure.resource.update",
            target_of=_managed_policy,
            otherwise=Yours(Do("Remove the tag from its rules, or tag its devices.", label="Fix tag")),
        ),
        tools=("tailscale",),
    ),
    FindingRule(
        "tailnet-dns-off-tailnet",
        "Tailnet DNS is not a tailnet address",
        (Level(Tone.ATTENTION, "the tailnet's nameserver is not a tailnet address"),),
        _TAILNET_DNS_OFF_TAILNET,
        remedy=Yours(
            Do(
                "In Tailscale's DNS settings, set the nameserver to the DNS server's tailnet address.",
                label="Set nameserver",
            )
        ),
        tools=("tailscale",),
    ),
    FindingRule(
        "devices-join-without-approval",
        "New devices join without approval",
        (Level(Tone.ATTENTION, "a new device can join the tailnet without anyone approving it"),),
        _DEVICES_JOIN_WITHOUT_APPROVAL,
        claim="New devices join the tailnet without approval",
        remedy=Yours(
            Do("In Tailscale's device management settings, turn on Device approval.", label="Turn on Device approval")
        ),
        tools=("tailscale",),
    ),
    FindingRule(
        "empty-group-granted",
        "Empty group still granted access",
        (Level(Tone.NEUTRAL, "the policy grants access to a group with no members"),),
        _EMPTY_GROUP_GRANTED,
        remedy=Runs(
            "tailnet.policy.remove_empty_groups",
            target_of=_managed_policy,
            otherwise=Yours(Do("Remove the group from the policy, or add its members.", label="Fix group")),
        ),
        tools=("tailscale",),
    ),
    FindingRule(
        GRANT_REACHES_ONLY_LOOPBACK,
        "Grant to a loopback port",
        (Level(Tone.NEUTRAL, "a grant opens a port that only answers on the machine itself"),),
        _grant_reaches_only_loopback,
        gathered=True,
        remedy=Runs(
            "tailnet.policy.loopback_ports.remove",
            target_of=_managed_policy,
            otherwise=Yours(Do("Remove the port from the grant, and deny it in its policy test.", label="Remove port")),
        ),
        tools=("tailscale",),
    ),
    FindingRule(
        "trusted-wider-than-tailnet",
        "Trusted networks wider than the tailnet",
        (Level(Tone.NEUTRAL, "HQ trusts addresses beyond the tailnet's"),),
        trusted_networks.wider_than_tailnet,
        remedy=Yours(
            Do(
                "Narrow HQ's trusted networks to the tailnet's addresses and routes, then restart HQ.",
                label="Narrow trusted networks",
            )
        ),
        tools=("tailscale",),
    ),
)
