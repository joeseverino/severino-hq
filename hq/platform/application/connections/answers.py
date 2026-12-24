"""The shapes the connection, credential and tailnet resources answer in:
their rows and records, and each part of them HQ builds."""

from typing import Annotated, Any, TypedDict

from pydantic import ConfigDict, with_config

from hq.domains.control_plane.provider_adapters.contracts import REFUSALS
from hq.domains.control_plane.reading_parts import RefusedPart

from ..answer_fields import AsRead, DateTime, ObservedAt
from ..answers.page import ResourceCollection
from ..answers.parts import CheckPart, MeasurementPart, WrittenLink
from ..answers.reading import Aged
from ..describe import Describe, listed
from ..findings import steps as finding_steps
from ..findings.told import FINDING, Told
from ..json_schemas import Written
from ..policy_links import PolicyName
from ..tone import Tone
from ..ui import ended
from ..workflows import WrittenAction
from .catalog import AUTHORITY_LABELS, EVIDENCE_LABELS
from .contracts import GRANT_MODELS, ConnectionFact, ConnectionLink
from .credential_sight import SightState
from .lifecycle import Lifecycle
from .reach import NETWORK_LABELS


class TallyPart(TypedDict):
    count: Annotated[int, Describe("How many readings and records are in this state.")]
    state: Annotated[str, Describe(ended(f"The state, in words: {listed(state.label for state in SightState)}"))]


class CredentialRow(TypedDict):
    provider: Annotated[str, Describe("The credential's service, such as `adguard`, the key to read one by.")]
    label: Annotated[str, Describe("The service's name, as a page heads it.")]
    credential_refusal: Annotated[
        str, Describe("Why the service refused the credential itself; empty when it did not.")
    ]
    credential_refusal_detail: Annotated[
        str, Describe("The service's own words for refusing it; empty when it gave none.")
    ]
    tally: Annotated[list[TallyPart], Describe("The readings and records it reads, counted by access state.")]


class SightPart(TypedDict):
    kind: Annotated[str, Describe("The reading or record type it could read.")]
    label: Annotated[str, Describe("The type it could read, in words.")]
    source: Annotated[
        str, Describe(ended(f"Whether it is a reading's type or a record's: {listed(('reading', 'resource'))}"))
    ]
    state: Annotated[str, Describe(ended(f"Whether the credential could read it: {listed(SightState)}"))]
    state_label: Annotated[str, Describe("The state, as its row words it.")]
    records: Annotated[int, Describe("How many records its last read stored.")]
    observed_at: ObservedAt | None
    error: Annotated[str, Describe("Why its last read failed, as the service said; empty when it did not.")]
    requires: Annotated[
        str, Describe("The permissions it needs, as the service names them in one line; empty for none.")
    ]
    refusal: Annotated[str, Describe(f"How the service refused the read, {listed(REFUSALS)}; empty when it did not.")]
    permissions: Annotated[list[str], Describe("The permissions `requires` names, one each.")]
    parts: Annotated[
        list[Annotated[dict[str, Any], Written(RefusedPart)]],
        Describe("The parts refused while the rest read."),
    ]
    remedy: Annotated[str, Describe("What would let HQ read all of it; empty when nothing is missing.")]


class CredentialRecord(CredentialRow):
    """What one service's credential reads, each reading or listing it sees."""

    manages: Annotated[list[str], Describe("The types of record its credential changes, in words.")]
    sights: Annotated[list[SightPart], Describe("Each reading or record type it could read.")]


class PolicyCounts(TypedDict):
    """How many grants, groups, tags and tests the policy holds."""

    grants: Annotated[int, Describe("How many grants the policy holds.")]
    groups: Annotated[int, Describe("How many groups the policy holds.")]
    tags: Annotated[int, Describe("How many tags the policy holds.")]
    tests: Annotated[int, Describe("How many tests the policy holds.")]


# A name in the tailnet policy, as ``PolicyName`` says it.
WrittenName = Annotated[dict[str, Any], Written(PolicyName)]


class SettingPart(TypedDict):
    label: Annotated[str, Describe("The setting, in words.")]
    value: Annotated[str, Describe("Its value, as a page shows it.")]
    machines: Annotated[
        list[WrittenName] | None, Describe("The machines its value names; null for a value that names none.")
    ]


# Each entry of the policy as written, beside what HQ makes of its sources and
# destinations; any other key is the policy's own.
@with_config(ConfigDict(extra="allow"))
class PolicyRulePart(TypedDict):
    src: Annotated[list[str], Describe("Its sources, as the policy writes them.")]
    dst: Annotated[list[str], Describe("Its destinations, as the policy writes them.")]
    sources: Annotated[list[WrittenName], Describe("Each of its sources, with the machine it stands for.")]
    destinations: Annotated[list[WrittenName], Describe("Each of its destinations, with the machine it stands for.")]


class GrantPortPart(TypedDict):
    entry: Annotated[str, Describe("A port entry, as the grant writes it.")]
    name: Annotated[str, Describe("What the port is for, such as `HTTPS`; empty when not known.")]


@with_config(ConfigDict(extra="allow"))
class PolicyGrantPart(PolicyRulePart):
    ports: Annotated[list[GrantPortPart], Describe("The ports it opens, each with what it is for.")]


class GroupPart(TypedDict):
    name: Annotated[str, Describe("The group's name, as the policy writes it, such as `group:admins`.")]
    members: Annotated[list[str], Describe("Its members, as the policy writes them.")]


class TagPart(TypedDict):
    name: Annotated[str, Describe("The tag's name, as the policy writes it, such as `tag:server`.")]
    owners: Annotated[list[str], Describe("Who may apply it, as the policy writes them.")]
    machines: Annotated[list[WrittenLink], Describe("The machines that carry it.")]


class UnreadPart(TypedDict):
    kind: Annotated[str, Describe("The tailnet reading's type.")]
    label: Annotated[str, Describe("The tailnet reading, in words.")]
    state: Annotated[str, Describe(ended(f"Why it was not read: {listed(SightState)}"))]
    state_label: Annotated[str, Describe("Why, in the words its row shows.")]
    refusal: Annotated[str | None, Describe(f"How the service refused it, {listed(REFUSALS)}; null when it did not.")]
    error: Annotated[str | None, Describe("The service's words for the failure; null for none.")]
    remedy: Annotated[str | None, Describe("What would let HQ read it; null when nothing would.")]
    requires: Annotated[str | None, Describe("The permissions needed to read it. Null for none.")]


class SignerPart(TypedDict):
    key: Annotated[str, Describe("The tailnet lock public key, as `tailscale lock remove` takes it.")]
    votes: Annotated[int, Describe("The votes tailnet lock gives the key.")]
    machine: Annotated[str | None, Describe("The machine whose tailnet device holds the key; null when none does.")]


class Tailnet(TypedDict):
    """The tailnet's policy and what HQ makes of it."""

    known: Annotated[bool, Describe("Whether the policy has been read: true once it holds a group, tag or grant.")]
    declaration: Annotated[
        str | None, Describe("The key of HQ's record of the policy, which a change to it edits; null when none.")
    ]
    counts: PolicyCounts
    settings: Annotated[list[SettingPart], Describe("The tailnet's settings.")]
    grants: Annotated[list[PolicyGrantPart], Describe("The policy's grants as written.")]
    ssh_rules: Annotated[list[PolicyRulePart], Describe("The policy's SSH rules as written.")]
    groups: Annotated[list[GroupPart], Describe("The policy's groups.")]
    tags: Annotated[list[TagPart], Describe("The policy's tags.")]
    services: Annotated[list[AsRead], Describe("The tailnet's services, as read.")]
    app_connectors: Annotated[list[AsRead], Describe("The tailnet's app connectors, as read.")]
    funnel: Annotated[
        list[str] | None,
        Describe(
            "The targets of node attributes that grant funnel, which a node needs to publish to the internet. "
            "Empty when none does; null when the reading does not say."
        ),
    ]
    tests: Annotated[list[AsRead], Describe("The policy's tests, as written.")]
    locked_out: Annotated[list[str], Describe("The machines tailnet lock keeps off the tailnet.")]
    signers: Annotated[
        list[SignerPart], Describe("Each key tailnet lock trusts to sign; empty while tailnet lock is off.")
    ]
    findings: Annotated[
        list[Annotated[Told, FINDING]], Describe("The open problems about the tailnet that the reader may see.")
    ]
    unread: Annotated[list[UnreadPart], Describe("Each tailnet reading that could not be read.")]
    credential_refusal: Annotated[
        str | None, Describe("Why the service refused the tailnet's credential; null when it did not.")
    ]
    credential_refusal_detail: Annotated[
        str | None, Describe("The service's own words for refusing it; null when it gave none.")
    ]


class ConnectionStandingRow(TypedDict):
    id: Annotated[str, Describe("The connection's id across HQ, the key to read one by.")]
    connection_ref: Annotated[
        str | None,
        Describe("The ref the controller and HQ's audit log name it by, also a key to read one by. Null for none."),
    ]
    label: Annotated[str, Describe("The connection's name, as its row heads it.")]
    kind: Annotated[str, Describe("What it connects to, such as the service a controller's connection reads.")]
    family: Annotated[
        str,
        Describe("The connection type's name, such as `infrastructure.controllers`; `family_label` says it in words."),
    ]
    status: Annotated[str, Describe(ended(f"The connection's health: {listed(Tone)}"))]
    status_label: Annotated[str, Describe("The health, as its row words it.")]
    detail: Annotated[
        str, Describe("A line on what it last reported, such as how much it holds; empty when there is nothing to add.")
    ]
    observed_at: ObservedAt | None
    open_problems: Annotated[int, Describe("How many open problems about the connection the reader may see.")]


# What a connection depends on or points at, as ``ConnectionLink`` says it.
WrittenConnectionLink = Annotated[dict[str, Any], Written(ConnectionLink)]


class AbilityPart(TypedDict):
    name: Annotated[str, Describe("What it lets HQ do, by its stable name.")]
    label: Annotated[str, Describe("What it lets HQ do, in words.")]
    effect: Annotated[str, Describe("What using it does, such as `read` or `remote_write`.")]
    required_scopes: Annotated[list[str], Describe("The permissions it needs, as the service names them.")]
    grant: Annotated[str, Describe(ended(f"How the service grants it: {listed(GRANT_MODELS)}"))]
    evidence: Annotated[str, Describe(ended(f"How HQ knows whether access holds: {listed(EVIDENCE_LABELS)}"))]
    available: Annotated[
        bool | None, Describe("Whether the credential holds every permission it needs; null when not known.")
    ]
    missing_scopes: Annotated[list[str], Describe("The permissions it needs that the credential lacks.")]
    capability: Annotated[str | None, Describe("The command it lets HQ run; null for none.")]
    subject_resource: Annotated[str | None, Describe("The list of records it governs; null for none.")]
    action: WrittenAction | None


class SeenPart(SightPart, Aged):
    """What the last sweep found of one thing a connection reads, and how current it is."""


class ReadPart(TypedDict):
    label: Annotated[str, Describe("What it reads, in words.")]
    sight: Annotated[SeenPart | None, Describe("What was last read of it; null when nothing reads it yet.")]
    ability: Annotated[AbilityPart | None, Describe("The permissions behind it; null when none are named.")]
    newest: Annotated[
        WrittenLink | None,
        Describe("The newest record, for a reading whose records link to no subject. Null otherwise."),
    ]
    newest_at: Annotated[
        str | None,
        DateTime(),
        Describe("When the recorded event happened, an ISO 8601 date-time. Null without one."),
    ]


class ReachMachinePart(TypedDict):
    name: Annotated[str, Describe("The machine's name.")]
    url: Annotated[str, Describe("The machine's page in HQ; empty for none.")]


class ReachPart(TypedDict):
    network: Annotated[
        str | None, Describe(f"The network it is reached over: {listed(NETWORK_LABELS)}; null when not known.")
    ]
    label: Annotated[str | None, Describe("That network, in words; null when not known.")]
    summary: Annotated[str | None, Describe("How it is reached, in one line; null when not known.")]
    host: Annotated[str, Describe("The host its address names.")]
    address: Annotated[str | None, Describe("The address that host answers at; null when not read.")]
    machine: Annotated[ReachMachinePart | None, Describe("The machine it is reached at; null when not known.")]
    peer_path: Annotated[
        str | None, Describe("`direct`, `relayed` or `negotiating` over the tailnet; null off the tailnet.")
    ]
    direct_endpoint: Annotated[str | None, Describe("The endpoint a direct tailnet path uses; null for none.")]
    relay: Annotated[str | None, Describe("The relay a tailnet path goes through; null for none.")]
    handshake: Annotated[str | None, Describe("The tailnet peers' last handshake. Null when not read.")]
    rx_bytes: Annotated[int | None, Describe("The bytes received from it over the tailnet; null when not read.")]
    tx_bytes: Annotated[int | None, Describe("The bytes sent to it over the tailnet; null when not read.")]


# Closed as `Findings` is, so the operator steps it holds are written as the
# same component there and here.
@with_config(ConfigDict(extra="forbid"))
class CredentialFixPart(TypedDict):
    missing: Annotated[list[str], Describe("The permissions the service refused while the credential is valid.")]
    unseen: Annotated[list[str], Describe("What those permissions would let HQ see.")]
    refused: Annotated[
        str | None, Describe("The service's words when it refused the credential; null when it did not.")
    ]
    expires_at: Annotated[str | None, Describe("When the credential runs out, an ISO 8601 date-time; null for never.")]
    expiring: Annotated[bool, Describe("Whether it runs out soon enough to replace now.")]
    expired: Annotated[bool, Describe("Whether it has run out.")]
    permissions: Annotated[list[str], Describe("Every permission the replacement is issued with.")]
    steps: Annotated[
        list[Annotated[dict[str, Any], Written(finding_steps.ByHand | finding_steps.Do)]],
        Describe("What you do to replace it, in order."),
    ]


class LastActivityPart(TypedDict):
    summary: Annotated[str, Describe("What the entry records, in a line.")]
    created_at: Annotated[str, Describe("When it was recorded, an ISO 8601 date-time.")]
    audit_id: Annotated[int, Describe("The entry's id in HQ's audit log.")]


class ConnectionStandingRecord(ConnectionStandingRow):
    """One connection whole: what its credential sees and changes, how it is reached, and the fix."""

    controller_id: Annotated[str | None, Describe("The controller that reported it; null for one read without one.")]
    lifecycle: Annotated[str, Describe(ended(f"The credential's lifecycle state: {listed(Lifecycle)}"))]
    endpoint: Annotated[str | None, Describe("The address HQ reaches the service at; null when none is shown.")]
    authority: Annotated[
        str, Describe(ended(f"What HQ knows of the credential's permissions: {listed(AUTHORITY_LABELS)}"))
    ]
    credential_model: Annotated[
        str | None,
        Describe(f"What sort of credential it is, {listed(GRANT_MODELS)}; null when that is not known."),
    ]
    scopes_known: Annotated[
        bool,
        Describe("Whether the service reported the credential's permissions, so an empty `granted_scopes` means none."),
    ]
    granted_scopes: Annotated[list[str], Describe("The permissions the credential carries, as the service names them.")]
    facts: Annotated[
        list[Annotated[dict[str, Any], Written(ConnectionFact)]], Describe("What the connection reported of itself.")
    ]
    actions: Annotated[
        list[WrittenAction],
        Describe("Actions the reader may take on the connection, already checked against their permissions."),
    ]
    dependencies: Annotated[list[WrittenConnectionLink], Describe("What the connection depends on.")]
    targets: Annotated[list[WrittenConnectionLink], Describe("What the connection points at.")]
    reads: Annotated[list[ReadPart], Describe("What its credential reads.")]
    changes: Annotated[list[AbilityPart], Describe("What its credential may change.")]
    family_label: Annotated[str, Describe("The connection type's name, in words.")]
    used_for: Annotated[str | None, Describe("The part of HQ that uses it, as the navigation names it; null for none.")]
    secret_store: Annotated[str | None, Describe("Where its credential is kept; null when its type names no place.")]
    reach: Annotated[ReachPart | None, Describe("How HQ reaches its address; null when that was not worked out.")]
    sight: Annotated[
        CredentialRow | None, Describe("What its credential can read; null when nothing reads through it.")
    ]
    would_also_see: Annotated[
        list[str],
        Describe("What the credential would also read with more permissions, each with the permissions it needs."),
    ]
    credential_fix: Annotated[
        CredentialFixPart | None, Describe("How to fix its credential; null when it needs no fix.")
    ]
    last_activity: Annotated[LastActivityPart | None, Describe("The latest audit entry about it; null for none.")]
    read_now: WrittenAction | None
    read_requested_at: Annotated[
        str | None,
        Describe("When the pending refresh was asked for, an ISO 8601 date-time. Null when none is pending."),
    ]


class OldestReading(TypedDict):
    label: Annotated[str, Describe("The connection's name.")]
    connection_ref: Annotated[str | None, Describe("Its ref; null for one no controller reports.")]
    observed_at: ObservedAt


class ConnectionCounts(TypedDict):
    """How many connections stand well, and the one read longest ago."""

    attention: Annotated[int, Describe("How many need an operator to act.")]
    healthy: Annotated[int, Describe("How many work.")]
    unverified: Annotated[int, Describe("How many HQ cannot say either of.")]
    oldest: Annotated[OldestReading | None, Describe("The one read longest ago; null when none has been read.")]


class PostureStandard(MeasurementPart):
    """HQ measured against its own security standard."""

    advanced: Annotated[
        bool, Describe("Whether advanced posture is on, which counts a check that is not met as a problem.")
    ]


class ConnectionChecks(TypedDict):
    """What every connection is held to beside `standard`."""

    checks: Annotated[
        list[CheckPart],
        Describe("Whether each credential is kept in a vault, and whether every connection has a current reading."),
    ]


class UnconnectedPart(TypedDict):
    family: Annotated[str, Describe("The type of connection, by its name in `describe_connections`.")]
    detail: Annotated[str, Describe("Why it has none, in a sentence.")]


class ConnectionsPage(ResourceCollection):
    """Every connection, beside how they stand together."""

    summary: ConnectionCounts
    standard: PostureStandard
    posture: ConnectionChecks
    not_connected: Annotated[
        list[UnconnectedPart],
        Describe("Each type of connection the reader may see that has none; `credentials` says it of each service."),
    ]
    reading_everything_since: Annotated[
        str | None,
        Describe("When a refresh of every connection was asked for, an ISO 8601 date-time. Null when none is pending."),
    ]


__all__ = [
    "ConnectionStandingRecord",
    "ConnectionStandingRow",
    "ConnectionsPage",
    "CredentialRecord",
    "CredentialRow",
    "Tailnet",
]
