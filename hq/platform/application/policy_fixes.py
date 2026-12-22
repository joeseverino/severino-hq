"""Policy amendments, each a derivation of the declared policy document that ``amend`` proposes.

A derivation reads only HQ's declared policy and its readings (the record a
capability targets, where that record justifies the change), never the
caller's input, so the only amendment it can produce is the one its finding
describes. The write is the ordinary declaration write: the tailnet policy is
a gated kind, so a person consents before anything reaches the tailnet, and
the controller applies it only through a connection that manages.
"""

import json
from collections.abc import Callable
from typing import Annotated, Any, Final

from django.utils.text import get_text_list

lazy from hq.domains.control_plane.models import ManagedResource

from .describe import Describe
from .record_errors import PolicyError
from .records.saves import held
from .resource_operations import ResourceSaved
from .ui import counted
lazy from . import tailnet
lazy from .approval_subjects import COMPARED, ApprovalSubject
lazy from .approvals import baseline_of
lazy from .capabilities import Consented
lazy from .infrastructure import ManagedResourceCommand, save_managed_resource
lazy from .resource_operations import OperationCommand, refuse_while_drifted
lazy from .tailnet import POLICY_KIND
lazy from .tailnet_loopback import loopback_grants, moved_tests

# The declared policy document to the amended one, and what moved, in a
# clause; it raises ``PolicyError`` where it has nothing to change.
type Derivation = Callable[[str], tuple[str, str]]
# The derivation the record a capability targets justifies.
type Reads = Callable[[ManagedResource], Derivation]

UNREADABLE: Final = "HQ cannot read the policy as a JSON object, so it cannot edit it. Edit it in Tailscale."

# Where a rule names who it admits and what it admits to.
_RULE_SIDES = ("src", "dst")


def empty_granted_groups(parsed: dict[str, Any]) -> tuple[str, ...]:
    """Groups with no members that a grant or shell rule names."""

    groups = parsed.get("groups") or {}
    named = {
        name
        for rule in (*(parsed.get("grants") or ()), *(parsed.get("ssh") or ()))
        for side in _RULE_SIDES
        for name in rule.get(side) or ()
    }
    return tuple(sorted(name for name, members in groups.items() if not members and name in named))


def _names(value: Any) -> set[str]:
    """Every string in a policy section, keys included."""

    if isinstance(value, str):
        return {value}
    if isinstance(value, dict):
        return {*value, *(name for item in value.values() for name in _names(item))}
    if isinstance(value, list):
        return {name for item in value for name in _names(item)}
    return set()


def _referenced_outside_rules(parsed: dict[str, Any], group: str) -> list[str]:
    """Top-level sections other than groups, grants and ssh that name ``group``."""

    return sorted(
        key for key, value in parsed.items() if key not in {"groups", "grants", "ssh"} and group in _names(value)
    )


def _without(rules: list[dict[str, Any]], groups: set[str]) -> tuple[list[dict[str, Any]], int]:
    """Rules with ``groups`` struck from each side; a rule left with an empty side
    admitted nobody, and is dropped. Returns the rules and how many were dropped."""

    kept: list[dict[str, Any]] = []
    dropped = 0
    for rule in rules:
        amended = dict(rule)
        for side in _RULE_SIDES:
            if side in amended:
                amended[side] = [name for name in amended[side] or () if name not in groups]
        if any(side in rule and not amended[side] for side in _RULE_SIDES):
            dropped += 1
            continue
        kept.append(amended)
    return kept, dropped


def _parsed(document: str) -> dict[str, Any]:
    try:
        parsed = json.loads(document)
    except ValueError as exc:
        raise PolicyError(UNREADABLE) from exc
    if not isinstance(parsed, dict):
        raise PolicyError(UNREADABLE)
    return parsed


def policy_without_empty_groups(document: str) -> tuple[str, str]:
    """Remove the empty groups the policy still grants, and the rules left admitting nobody.

    Refuses a group also named somewhere this does not edit (a tag owner, an
    auto-approver, a test), because removing it there changes what the policy
    means.
    """

    parsed = _parsed(document)
    empty = set(empty_granted_groups(parsed))
    if not empty:
        raise PolicyError("The policy grants no empty group.")
    if any(_referenced_outside_rules(parsed, group) for group in empty):
        raise PolicyError(
            "A granted group is also named outside the rules, such as by a tag owner, auto-approver or test. "
            "Edit the policy in Tailscale."
        )
    parsed["groups"] = {name: members for name, members in (parsed.get("groups") or {}).items() if name not in empty}
    dropped = 0
    for section in ("grants", "ssh"):
        if section in parsed:
            parsed[section], count = _without(list(parsed[section] or ()), empty)
            dropped += count
    summary = f"removed {', '.join(sorted(empty))}"
    if dropped:
        summary += f" and {counted(dropped, 'rule')} that admitted only them"
    return json.dumps(parsed), summary


def policy_without_loopback_ports(document: str) -> tuple[str, str]:
    """Remove the grant ports only loopback listens on, and deny them in the policy's tests.

    A grant left with no port is removed, and each test is moved once
    whatever number of grants it crosses.
    """

    parsed = _parsed(document)
    found = loopback_grants()
    grants: list[Any] = []
    struck: set[str] = set()
    dropped = 0
    for grant in parsed.get("grants") or ():
        item = next((item for item in found if item.grant == grant), None)
        if item is None:
            grants.append(grant)
            continue
        struck.update(port.entry for port in item.ports)
        if fragment := item.fragment:
            grants.append(fragment)
        else:
            dropped += 1
    if not struck:
        raise PolicyError("No grant in the policy opens a port only loopback listens on.")
    parsed["grants"] = grants
    tests = list(parsed.get("tests") or ())
    moved = moved_tests(found, tests)
    if moved:
        parsed["tests"] = [moved.get(index, test) for index, test in enumerate(tests)]
    summary = f"removed {get_text_list(sorted(struck), 'and')} from the grants"
    if dropped:
        summary += f", dropped {counted(dropped, 'grant')} left with none"
    if moved:
        summary += f" and denied them in {counted(len(moved), 'policy test', 'policy tests')}"
    return json.dumps(parsed), summary


class PolicyAmended(ResourceSaved):
    """The tailnet policy as saved with an amendment, and what that changes."""

    change: Annotated[str, Describe("What the amendment changes, in a clause.")]


def _amended(reads: Reads, target: ManagedResource) -> tuple[ManagedResource, dict[str, Any], str]:
    """The declared policy, its spec with the derived document, and what moved."""

    if target.kind == POLICY_KIND:
        policy = target
    elif (policy := ManagedResource.objects.filter(kind=POLICY_KIND).first()) is None:
        raise PolicyError("The tailnet policy is not managed in HQ.")
    derive = reads(target)
    refuse_while_drifted(policy)
    document, summary = derive(str(policy.spec.get("document", "")))
    return policy, {**policy.spec, "document": document}, summary


def amend(
    command: OperationCommand,
    *,
    consented: Consented,
    current: ManagedResource,
    expected_updated_at: str | None = None,
    reads: Reads,
) -> PolicyAmended:
    """Propose the amendment ``reads`` derives from the record targeted, as its
    caller last read it, refused while the live policy differs from HQ's copy."""

    del command
    policy, spec, summary = _amended(reads, held(current, expected_updated_at))
    result = save_managed_resource(
        ManagedResourceCommand(key=policy.key, kind=policy.kind, spec=spec, enabled=policy.enabled),
        consented=consented,
        current=policy,
    )
    return {**result, "change": summary}


def amended(_command: OperationCommand, current: ManagedResource, *, reads: Reads) -> ApprovalSubject:
    """What a held amendment is measured against: the policy before and after."""

    policy, spec, _summary = _amended(reads, current)
    return ApprovalSubject(
        policy.kind, policy.key, {**baseline_of(policy), COMPARED: {"before": policy.spec, "after": spec}}
    )


def paths_shut_for(resource: ManagedResource) -> Derivation:
    """Open the paths a reading proved shut, where the tailnet is what shut them.

    Given a resource, never a policy, so the only change this can produce is
    one an observation already justified: the addresses and ports the
    controller could not reach, so a caller cannot name one.
    """

    known = tailnet.devices()
    watcher = tailnet.observer(known)
    if watcher is None:
        raise PolicyError(
            "HQ does not know which tailnet device the controller runs on, so there is nothing to allow access from."
        )
    shut: set[tuple[str, int]] = set()
    for item in (resource.status or {}).get("unreachable_consumers") or []:
        if not isinstance(item, dict):
            continue
        target = tailnet.device_at(str(item.get("endpoint", "")), known)
        try:
            port = int(str(item.get("port", "")) or 0)
        except ValueError:  # noqa: S112 - a consumer with no port number has no port to open
            continue
        if target is None or not port:
            continue
        verdict = tailnet.may_reach(watcher.name, target.name, port, known)
        if verdict.known and not verdict.allowed:
            shut.add((target.name, port))
    if not shut:
        raise PolicyError(
            "The tailnet policy blocks none of the places that failed, so allowing more will not fix this."
        )

    def allowing(document: str) -> tuple[str, str]:
        moved: list[str] = []
        for target_name, port in sorted(shut):
            amended, summary = tailnet.policy_allowing(document, source=watcher.name, target=target_name, port=port)
            if amended:
                document = amended
                moved.append(summary)
        if not moved:
            raise PolicyError("The tailnet policy already allows every needed path.")
        return document, "; ".join(moved)

    return allowing


def empty_groups(_policy: ManagedResource) -> Derivation:
    return policy_without_empty_groups


def loopback_ports(_policy: ManagedResource) -> Derivation:
    return policy_without_loopback_ports
