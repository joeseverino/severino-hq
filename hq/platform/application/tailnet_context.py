"""Everything HQ derives about the tailnet, for every adapter.

The tailnet page, the HTTP API, MCP, the CLI and the SDK read this one
projection: the policy's settings, grants, shell rules, groups and tags with
the machines they stand for, services, app connectors and policy tests, the
findings raised about the tailnet, and each tailnet reading HQ could not read
with the reason. None of them derives a fact the others cannot return.
"""

from dataclasses import dataclass
from typing import Any

from hq.domains.control_plane.observations.tailscale import PolicyGrant, PolicySSHRule, PolicyTag
from hq.domains.control_plane.provider_adapters.tailscale import TAILNET_KIND, TAILNET_POLICY_KIND
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.application.url_query import with_query

from .answers.page import ResourceCollection
from .connections.answers import PolicyGrantPart
from .connections.credential_sight import PARTIAL, READABLE, REFUSED, UNREADABLE, Sight, credential_sight
from .entity_links import EntityLink, entity_link
from .findings.derived import estate_findings
from .findings.model import Finding
from .findings.told import FINDING, told
from .integration_specs import ListRead, ResourceSpec
from .json_schemas import as_written
from .labels import Listed
from .policy_links import PolicyName, PolicyNames, names_said, tagged
from .projection import page_of, projection_scope
from .resources import EmptyQuery
from .routes import reverse
from .security import Capability, Principal
from .tables import Cell, Fact
from .tailnet import (
    NEW_DEVICES,
    RESOLVES_THROUGH,
    SIGNING_DEVICES,
    TAILNET_LOCK,
    Policy,
    declaration,
    devices,
    policy,
)
from .tailnet_ports import grant_ports
from .tailnet_signers import Signer, signers
from .tone import Tone
from .topology import derive_topology
lazy from .connections.answers import PolicyRulePart, Tailnet, UnreadPart

TAILNET_KINDS = (TAILNET_KIND, TAILNET_POLICY_KIND)


def tailnet_providers() -> frozenset[str]:
    """The connection providers whose credentials read the tailnet."""

    return frozenset(provider for kind in TAILNET_KINDS for provider in PROVIDERS[kind].connection_providers)


@dataclass(frozen=True, slots=True)
class NamedRule[R: (PolicyGrant, PolicySSHRule)]:
    """A grant or shell rule, and the machines its sources and destinations name."""

    rule: R
    sources: tuple[PolicyName, ...]
    destinations: tuple[PolicyName, ...]
    # Each port entry a grant opens, with its name.
    ports: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class TagRow:
    tag: PolicyTag
    devices: tuple[EntityLink, ...]
    # Devices were read and none of them has this tag.
    unworn: bool = False


@dataclass(frozen=True, slots=True)
class TailnetContext:
    policy: Policy
    declaration: str
    # Each setting's value by its label, the names it holds when they stand for machines.
    settings: dict[str, str | tuple[PolicyName, ...]]
    # The findings page filtered to the rule a setting breaks, by its label.
    problems: dict[str, str]
    grants: tuple[NamedRule[PolicyGrant], ...]
    ssh_rules: tuple[NamedRule[PolicySSHRule], ...]
    tags: tuple[TagRow, ...]
    findings: tuple[Finding, ...]
    # Each key tailnet lock trusts to sign, and the machine holding it.
    signers: tuple[Signer, ...]
    # Tailnet readings the credential could not read, and why.
    unread: tuple[Sight, ...]
    credential_refusal: str
    credential_refusal_detail: str

    @property
    def known(self) -> bool:
        return self.policy.known

    @property
    def band(self) -> tuple[Fact, ...]:
        """The policy counted, its ACL rules only where it still has any."""

        held = self.policy
        return (
            Fact("Grants", len(held.grants)),
            Fact("ACL rules", len(held.acls) or None),
            Fact("Groups", len(held.groups)),
            Fact("Tags", len(held.tags)),
            Fact("Policy tests", len(held.tests)),
        )

    @property
    def setting_facts(self) -> tuple[Fact, ...]:
        """Each setting, one that breaks a rule leading to its finding."""

        return tuple(
            Fact(
                label,
                Listed(
                    value if isinstance(value, str) else names_said(value),
                    Cell.toned("Problem", Tone.ATTENTION, self.problems.get(label, ""))
                    if label in self.problems
                    else None,
                    join="spaced",
                ),
            )
            for label, value in self.settings.items()
        )

    @property
    def unreadable(self) -> tuple[str, ...]:
        """What a read was tried of and refused, or failed: each part of a
        reading where the rest was read, else the reading."""

        return tuple(
            dict.fromkeys(
                label
                for sight in self.unread
                if sight.state in (PARTIAL, REFUSED, UNREADABLE)
                for label in [part.part.label for part in sight.parts] or [sight.label]
            )
        )

    def as_dict(self, reader: Principal) -> Tailnet:
        """The derived facts, for the API, MCP, CLI and SDK."""

        found = self.policy
        return {
            "known": self.known,
            "declaration": self.declaration or None,
            "counts": {
                "grants": len(found.grants),
                "groups": len(found.groups),
                "tags": len(found.tags),
                "tests": len(found.tests),
            },
            "settings": [
                {
                    "label": label,
                    "value": value if isinstance(value, str) else ", ".join(name.text for name in value),
                    "machines": _names(value) if value and not isinstance(value, str) else None,
                }
                for label, value in self.settings.items()
            ],
            "grants": [_grant(item) for item in self.grants],
            "ssh_rules": [_rule(item) for item in self.ssh_rules],
            "groups": [{"name": group.name, "members": list(group.members)} for group in found.groups],
            "tags": [
                {
                    "name": row.tag.name,
                    "owners": list(row.tag.owners),
                    "machines": [as_written(link) for link in row.devices],
                }
                for row in self.tags
            ],
            "services": [service.stored() for service in found.services],
            "app_connectors": [connector.stored() for connector in found.app_connectors],
            "funnel": list(found.funnel) if found.funnel is not None else None,
            "tests": [test.stored() for test in found.tests],
            "locked_out": [device.label for device in found.locked_out],
            "signers": [
                {"key": signer.key, "votes": signer.votes, "machine": signer.machine or None} for signer in self.signers
            ],
            "findings": told(self.findings, reader, FINDING),
            "unread": [_unread(sight) for sight in self.unread],
            "credential_refusal": self.credential_refusal or None,
            "credential_refusal_detail": self.credential_refusal_detail or None,
        }


def _names(names: tuple[PolicyName, ...]) -> list[dict[str, Any]]:
    return [as_written(name) for name in names]


def _grant(item: NamedRule[PolicyGrant]) -> PolicyGrantPart:
    return {
        **_rule(item),
        "ports": [{"entry": entry, "name": name} for entry, name in item.ports],
    }


def _rule(item: NamedRule[PolicyGrant] | NamedRule[PolicySSHRule]) -> PolicyRulePart:
    written: dict[Any, Any] = item.rule.stored()
    return {
        **written,
        "src": list(item.rule.src),
        "dst": list(item.rule.dst),
        "sources": _names(item.sources),
        "destinations": _names(item.destinations),
    }


def _unread(sight: Sight) -> UnreadPart:
    return {
        "kind": sight.kind,
        "label": sight.label,
        "state": sight.state,
        "state_label": sight.state_label,
        "refusal": sight.refusal or None,
        "error": sight.error or None,
        "remedy": sight.remedy or None,
        "requires": sight.requires or None,
    }


def _findings(principal: Principal) -> tuple[Finding, ...]:
    """Findings whose subject is a tailnet connection or declaration, or a
    tailnet kind, and those a setting row is about."""

    topology = derive_topology(principal=principal)
    providers = tailnet_providers()
    subjects = {
        node.id
        for node in topology.nodes
        if (node.kind == "connection" and node.provider in providers) or node.kind_key in TAILNET_KINDS
    }
    return tuple(
        finding
        for finding in estate_findings(principal=principal)
        if finding.subject in subjects or finding.scope in TAILNET_KINDS or finding.rule in _SETTING_RULES
    )


# The setting row each rule is about.
_SETTING_RULES = {"devices-join-without-approval": NEW_DEVICES, "tailnet-lock-server-signs": SIGNING_DEVICES}


def _settings(facts, names: PolicyNames, held: tuple[Signer, ...]):
    """The settings, with the devices that can sign after tailnet lock's."""

    for label, value in facts:
        yield label, names.addresses(value.split(", ")) if label == RESOLVES_THROUGH else value
        if label == TAILNET_LOCK and held:
            yield (
                SIGNING_DEVICES,
                tuple(
                    PolicyName(signer.label, entity_link("machine", signer.machine) if signer.machine else None)
                    for signer in held
                ),
            )


def _setting_problems(findings: tuple[Finding, ...]) -> dict[str, str]:
    """Each setting row an open finding is about, and the findings page for that rule."""

    found: dict[str, str] = {}
    for finding in findings:
        label = _SETTING_RULES.get(finding.rule)
        if label:
            found[label] = with_query(reverse("control_plane:findings"), {"rule": finding.rule})
    return found


def _sight() -> tuple[tuple[Sight, ...], tuple[str, str]]:
    """Tailnet readings not read, and the refusal of the credential with the provider's words behind it."""

    providers = tailnet_providers()
    unread: list[Sight] = []
    refusal = ("", "")
    for found in credential_sight():
        if found.provider not in providers:
            continue
        if found.credential_refusal and not refusal[0]:
            refusal = found.credential_refusal, found.credential_refusal_detail
        unread.extend(item for item in found.sights if item.state != READABLE)
    return tuple(unread), refusal


def tailnet_context(*, principal: Principal) -> TailnetContext:
    """Every fact HQ derives about the tailnet, derived once."""

    with projection_scope():
        found = policy()
        names = PolicyNames(hosts=found.hosts)
        known = devices()
        carried = tagged(known, names)
        worn = {tag for device in known.values() for tag in device.tags or ()}
        unread, (refusal, refusal_detail) = _sight()
        findings = _findings(principal)
        # A key nobody is seen to hold is an unknown signer only once every device's key was read.
        keys_read = all(device.lock_key is not None for device in known.values())
        held = tuple(signer for signer in signers() if signer.machine or keys_read)
        return TailnetContext(
            policy=found,
            declaration=declaration(),
            settings=dict(_settings(found.facts, names, held)),
            problems=_setting_problems(findings),
            signers=signers(),
            grants=tuple(
                NamedRule(grant, names.of(grant.src), names.of(grant.dst), ports)
                for grant, ports in grant_ports(found.grants)
            ),
            ssh_rules=tuple(NamedRule(rule, names.of(rule.src), names.of(rule.dst)) for rule in found.ssh_rules),
            tags=tuple(
                TagRow(
                    tag,
                    carried.get(tag.name, ()),
                    unworn=bool(known) and tag.name not in worn,
                )
                for tag in found.tags
            ),
            findings=findings,
            unread=unread,
            credential_refusal=refusal,
            credential_refusal_detail=refusal_detail,
        )


def get_tailnet(*, principal: Principal) -> ResourceCollection:
    """The tailnet as one item, for the registered read."""

    found = tailnet_context(principal=principal).as_dict(principal)
    return page_of([found])


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "tailnet",
            "Tailnet",
            "The tailnet policy: settings, grants, shell rules, groups, tags and their machines, "
            "services, app connectors, tests, problems and read failures.",
            Capability.READ,
            listing=ListRead(get_tailnet, EmptyQuery, Tailnet),
            web_route="control_plane:tailnet",
            pass_principal=True,
        ),
    )
