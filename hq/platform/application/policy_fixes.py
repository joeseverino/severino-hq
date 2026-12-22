"""Policy amendments, each a derivation of the declared policy document.

A derivation reads only HQ's declared policy and its readings (the record a
capability targets, where that record justifies the change), never the
caller's input, so the only amendment it can produce is the one its finding
describes. The write is the ordinary declaration write: the tailnet policy is
a gated kind, so a person consents before anything reaches the tailnet, and
the controller applies it only through a connection that manages.
"""

import json
from collections.abc import Callable
from typing import Any, Final

lazy from hq.domains.control_plane.models import ManagedResource

from .approval_subjects import Change, Declaration, Declares
from .conditions import DRIFTED, holding
from .record_errors import PolicyError
from .tailnet import POLICY_KIND
lazy from . import tailnet
lazy from .certificates import served
lazy from .tailnet_loopback import loopback_grants, moved_tests

# The declared policy document amended, as the record a command targets
# justifies it; it raises ``PolicyError`` where that is nothing.
type Derivation = Callable[[str, ManagedResource], str]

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


def _without(rules: list[dict[str, Any]], groups: set[str]) -> list[dict[str, Any]]:
    """Rules with ``groups`` struck from each side; a rule left with an empty side
    admitted nobody, and is dropped."""

    kept: list[dict[str, Any]] = []
    for rule in rules:
        amended = dict(rule)
        for side in _RULE_SIDES:
            if side in amended:
                amended[side] = [name for name in amended[side] or () if name not in groups]
        if any(side in rule and not amended[side] for side in _RULE_SIDES):
            continue
        kept.append(amended)
    return kept


def _parsed(document: str) -> dict[str, Any]:
    try:
        parsed = json.loads(document)
    except ValueError as exc:
        raise PolicyError(UNREADABLE) from exc
    if not isinstance(parsed, dict):
        raise PolicyError(UNREADABLE)
    return parsed


def without_empty_groups(document: str, _policy: ManagedResource) -> str:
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
    for section in ("grants", "ssh"):
        if section in parsed:
            parsed[section] = _without(list(parsed[section] or ()), empty)
    return json.dumps(parsed)


def without_loopback_ports(document: str, _policy: ManagedResource) -> str:
    """Remove the grant ports only loopback listens on, and deny them in the policy's tests.

    A grant left with no port is removed, and each test is moved once
    whatever number of grants it crosses.
    """

    parsed = _parsed(document)
    found = loopback_grants()
    grants: list[Any] = []
    for grant in parsed.get("grants") or ():
        item = next((item for item in found if item.grant == grant), None)
        if item is None:
            grants.append(grant)
            continue
        if fragment := item.fragment:
            grants.append(fragment)
    if grants == list(parsed.get("grants") or ()):
        raise PolicyError("No grant in the policy opens a port only loopback listens on.")
    parsed["grants"] = grants
    tests = list(parsed.get("tests") or ())
    moved = moved_tests(found, tests)
    if moved:
        parsed["tests"] = [moved.get(index, test) for index, test in enumerate(tests)]
    return json.dumps(parsed)


def amends(derive: Derivation) -> Declares:
    """The change that writes the tailnet policy as ``derive`` amends it, for
    a command on the policy or on a record that justifies it."""

    def change(target: ManagedResource) -> Change:
        on = target if target.kind == POLICY_KIND else ManagedResource.objects.filter(kind=POLICY_KIND).first()
        if on is None:
            raise PolicyError("The tailnet policy is not managed in HQ.")
        # Applying it pushes HQ's whole copy, over whatever else changed there.
        if holding(on.conditions, DRIFTED):
            raise PolicyError("This record differs from what is live. Keep the live version or restore HQ's first.")
        spec = {**on.spec, "document": derive(str(on.spec.get("document", "")), target)}
        return Change(
            kind=on.kind, key=on.key, declares=(Declaration(key=on.key, spec=spec, enabled=on.enabled, was=on),)
        )

    return Declares(POLICY_KIND, change)


def opened_paths(document: str, resource: ManagedResource) -> str:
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
    for item in found.unreachable_consumers if (found := served(resource)) else ():
        target = tailnet.device_at(item.endpoint, known)
        try:
            port = int(item.port or 0)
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

    opened = document
    for target_name, port in sorted(shut):
        opened = tailnet.policy_allowing(opened, source=watcher.name, target=target_name, port=port)
    if opened == document:
        raise PolicyError("The tailnet policy already allows every needed path.")
    return opened
