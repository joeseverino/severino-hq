"""What the domains raise in Notifications: the findings of their rules, and the held requests.

A domain, a host section or an extension, raises nothing of its own: an item
is a finding of a rule about its records (``FindingRule.domain``), or a change
an agent asked for that waits on a person. Each is a ``Finding`` and reaches a
reader through ``findings.told``.
"""

from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any, cast

from django.core.exceptions import ImproperlyConfigured

from hq.domains.control_plane.models import ApprovalRequest
from hq.platform.application.routes import reverse

from . import instances
from .action_links import Press
from .derivations import derivation
from .derived_inputs import NOTIFICATION_READS, composed_variant
from .findings.derived import finding_key, raised_findings
from .findings.fold import released
from .findings.model import Finding, FindingRule, Level, opens, written_fact
from .findings.rules import finding_rules, rule_for
from .freshness import last_read
from .infrastructure import ResourceState, declared_resources, resource_health
from .instance_rows import asker
from .json_schemas import as_written
from .labels import capfirst, say
from .projection import projected
from .references import Kind
from .security import Principal, cli_principal
from .tone import Phrase, Tone
from .ui import ended
lazy from .agent_access import agent_name, client_names
lazy from .agent_devices import APPROVE_AGENT_DEVICE, BLOCK_AGENT_DEVICE, awaiting, device_anchor, wants_to_act
lazy from .approval_review import asked
lazy from .approvals import Offer, offers
lazy from .domains import all_domains, domain_notifications
lazy from .entity_links import EntityLink
lazy from .findings.told import Kept, standing_rows, with_beneath
lazy from .held_answer import held_in, pending, request_url
lazy from .history import asked_by

# The section that raises a finding about a record, which its subject gates.
INFRASTRUCTURE = "hq.infrastructure"
# The section that raises each change an agent asked for, held for a person.
APPROVALS = "hq.approvals"
# What a device awaiting a person's approval is raised under.
APPROVAL = "approval"
# How a finding's severity reads before the bar its rule declares for it.
_RATED = {Tone.SERIOUS: "urgent once", Tone.ATTENTION: "needs attention once", Tone.NEUTRAL: "a note when"}


def finding_why(finding: Finding, rule: FindingRule | None) -> str:
    """What was read, then the bar it crossed: "56 MB of 29 GB free. Free
    space is under 512 MB and 3% of the disk." The one place a
    finding's reason is worded, from its gist and the bar of the level it
    stands at; one no rule raises says that bar alone. A gist that is only when
    its reading was taken is ``observed_at``'s to say, beside the reason."""

    # One more severe than its own level says too the bar of what follows from it and makes it so.
    worst = next(each.crossed for each in finding.every if each.own_severity == finding.severity)
    levels = dict.fromkeys(filter(None, (finding.crossed, worst)))
    bar = ". ".join(level.bar if not index else capfirst(level.bar) for index, level in enumerate(levels))
    if rule is None:
        return bar
    aged = finding.observed_at is not None and finding.gist == ended(last_read(finding.observed_at))
    gist = "" if aged else ended(finding.gist)
    if not bar:
        return gist
    crossed = ended(capfirst(bar))
    # Said, so a gist that quotes an age is worded afresh here too.
    return say(t"{cast(Phrase, gist)} {Phrase(crossed)}") if gist else crossed


def rated(level: Level) -> str:
    """A rule's ``level`` as the clause its severity reads in: "urgent once free space is under 512 MB"."""

    return f"{_RATED.get(level.severity, _RATED[Tone.ATTENTION])} {level.bar}"


def raising_domains() -> frozenset[str]:
    """Each domain that raises items in Notifications: Records for what no
    rule names a domain for, each one a rule names, and Approvals for the held
    requests."""

    named = frozenset({INFRASTRUCTURE, APPROVALS, *(rule.domain for rule in finding_rules() if rule.domain)})
    if unknown := named - {domain.id for domain in all_domains()}:
        raise ImproperlyConfigured(f"A finding rule names a section HQ does not have: {', '.join(sorted(unknown))}.")
    return named


def raised(domain: str) -> tuple[Finding, ...]:
    """What ``domain`` raises in Notifications: the findings of each rule about
    its records, and under Infrastructure, each other finding that HQ can speak for
    now."""

    return _raised().get(domain, ())


@projected
def _raised() -> dict[str, tuple[Finding, ...]]:
    found: dict[str, list[Finding]] = {}
    for cause in notifying_findings():
        for finding in released(cause, lambda each: bool(held_back(each))):
            found.setdefault(raising_section(finding), []).append(finding)
    return {domain: tuple(items) for domain, items in found.items()}


def raising_section(finding: Finding) -> str:
    """The domain that raises ``finding``: its rule's, else Infrastructure.
    Its notification's key starts with it, wherever the finding is drawn."""

    rule = rule_for(finding.rule)
    return (rule.domain if rule is not None else "") or INFRASTRUCTURE


# Why a finding that asks waits outside Notifications, by the state of the record it
# is about: one whose change waits to apply (the normal state between its
# declaration and its apply, ``resource_health``) may speak of what that apply
# replaces, and one switched off is applied and checked by nothing. Every
# other state, a record nothing converges or reads back included, is one the
# list speaks for, since it is where it stays.
_HELD_BY = {ResourceState.PENDING: "After its change applies", ResourceState.OFF: "Not while disabled"}
# Why a finding about a kind waits: HQ checks none of its records, each one
# waiting to apply, switched off, or of a kind it only records, so a claim
# about reading the kind is one nobody can act on.
_UNCHECKED = frozenset({*_HELD_BY, ResourceState.DECLARED})
_KIND_HELD = "No record of its type is checked"


def held_back(finding: Finding) -> str:
    """Why ``finding``, which asks someone to act, is not in Notifications, ""
    where nothing holds it back: the one answer Notifications raises by and
    every other page that draws the finding says on its row. A note asks
    nothing, so it is never listed, as its mark says (``Finding.asks``)."""

    # A workflow's step is raised only while it stands there.
    if not finding.asks or finding.instance:
        return ""
    states = _record_states()
    if key := Kind.RESOURCE.identity_in(finding.subject):
        return _HELD_BY.get(states[key][1], "") if key in states else ""
    if finding.subject or not finding.scope:
        return ""
    spoken = {kind for (kind, state) in states.values() if state not in _UNCHECKED}
    return "" if finding.scope in spoken else _KIND_HELD


@projected
def _record_states() -> dict[str, tuple[str, ResourceState]]:
    """Each record's kind and the state its health reads, by its key."""

    return {
        resource.key: (resource.kind, ResourceState(resource_health(resource)["state"]))
        for resource in declared_resources()
    }


def notifying_findings() -> tuple[Finding, ...]:
    """The estate's findings Notifications is raised from, as HQ itself reads
    them. A page that draws Notifications asks these, never a reader's own, so
    they are derived once in its request, asked at its top level, where they
    may be served while refreshed."""

    return raised_findings(principal=cli_principal())


@derivation("notifications.standings", reads=NOTIFICATION_READS, vary=composed_variant)
def standings() -> dict[str, instances.Stands]:
    """How each finding the estate raises and each in Notifications stands, by its key, derived once per change."""

    return _standing((*notifying_findings(), *(entry["finding"] for entry in domain_notifications())), {})


def standings_of(findings: Iterable[Finding]) -> dict[str, instances.Stands]:
    """How each of ``findings``, and what follows from each, stands wherever a page draws a problem, by its
    key: as ``standings`` holds it, else, for one only that page raises, asked now of that one alone."""

    return _standing(findings, standings())


def _standing(findings: Iterable[Finding], kept: Mapping[str, instances.Stands]) -> dict[str, instances.Stands]:
    every = {finding_key(each): each for finding in findings for each in reversed(finding.every)}
    return {
        key: kept.get(key) or replace(instances.stands(each), held_back=held_back(each)) for key, each in every.items()
    }


def rows() -> tuple[Finding, ...]:
    """The row of each listed instance no domain's finding is the row of,
    and the ask of each held request no row is decided on
    (``instances.stands``), one of several that wait in one instance among
    them, so every open instance and every held request is in Notifications once."""

    raised = [(finding, instances.names_of(finding)) for found in _raised().values() for finding in found]
    spoken = {name for _finding, names in raised for name in names}
    held, listed = held_in(instances.composer()), instances.instances()
    # One change filed in two workflows has the row of the one that says it whole.
    shared = instances.beside(listed)
    whole = {step.within for _name, step in shared if step.alone} - spoken
    spoken |= whole | {name for name, step in shared if step.within in {*spoken, *listed} - whole}
    drawn = [
        row
        for name, each in listed.items()
        if name not in spoken and len(held.get(name, ())) < 2 and (row := instances.row(each))
    ]
    deciding = [*drawn, *(finding for finding, names in raised if not held.keys().isdisjoint(names))]
    asked = {instances.stands(row, queued=True).asked for row in deciding}
    for name, waiting in sorted(held.items()):
        for each in waiting:
            if str(each.pk) not in asked:
                asked.add(str(each.pk))
                drawn.append(instances.asked_row(each, name, among=len(waiting) > 1))
    return tuple(drawn)


def devices_awaiting(principal: Principal) -> tuple[Finding, ...]:
    """One item per device whose agent waits for ``principal``'s approval
    (``agent_devices.awaiting``). Its calls do nothing until a person
    approves or blocks it, so it is decided, never dismissed."""

    page = reverse("agent_policy")
    names = client_names()
    return tuple(
        Finding(
            rule=APPROVAL,
            subject=device_anchor(device.pk),
            crossed=Level(Tone.ATTENTION, "An agent called from a device no person has approved. " + DEVICE_HELD),
            claim=wants_to_act(agent_name(device.identity, names), device),
            primary=opens("", f"{page}#{device_anchor(device.pk)}"),
            steps=(
                Press(APPROVE_AGENT_DEVICE, sends={"approved": "1", "__target": str(device.pk)}, variant="on"),
                Press(BLOCK_AGENT_DEVICE, sends={"blocked": "1", "__target": str(device.pk)}, variant="on"),
            ),
            since=device.first_seen,
            held=True,
        )
        for device in awaiting(principal)
    )


# What a device awaiting approval means, said by its item.
DEVICE_HELD = "The agent can't use this device until you approve it."


def readable_by[Item: Mapping[str, Any]](principal: Principal, items: list[Item]) -> list[Item]:
    """The composed notifications as ``principal`` may read it.

    Notifications is composed once at the operator's authority, so each door to one
    reader takes out here what that reader may not be told, and adds the
    decisions ``approvals.offers`` offers it on each row a held request is
    evidence on (``held_answer.held_in``): a request's own row, which it may
    not read, goes.
    """

    items = [cast(Item, told) for item in items for told in _told(principal, item)]
    asks = {pk for item in items if (pk := item.get("asked"))}
    if not asks:
        return items
    seen = {pk: row for row in pending(principal=principal, limit=None) if (pk := str(row.pk)) in asks}
    offered = offers(principal, seen.values())
    askers = asked_by(ApprovalRequest, list(seen.values()))
    shown = []
    for item in items:
        if not (pk := item.get("asked")):
            shown.append(item)
        elif (row := seen.get(pk)) is not None:
            shown.append(_offering(item, row, offered[row.pk], askers.get(pk)))
        elif not item.get("held"):
            shown.append(cast(Item, {**item, "asked": "", "asked_by": "", "standing": None}))
    return shown


def _told(principal: Principal, item: Mapping[str, Any]) -> list[Kept]:
    """``item`` as ``principal`` may read it: without what follows from it
    that it may not read, or, where it may not read the item, each thing that
    follows from it that it may, so no reader loses one."""

    if (
        item.get("asked_by")
        and not item["held"]
        and (listed := instances.instances().get(item["instance"])) is not None
    ):
        item = {**item, "asked_by": asker(listed.row, principal)}
    beneath = [told for each in item["consequences"] for told in _told(principal, each)]
    if not principal.permits(*item["finding"].read_capabilities):
        return standing_rows(beneath)
    return [dict(item) if beneath == item["consequences"] else with_beneath(dict(item), beneath)]


def _offering[Item: Mapping[str, Any]](item: Item, row: ApprovalRequest, offer: Offer, asker: Any) -> Item:
    """``item`` with the decisions its reader may take on the held request
    it carries, and why any other is withheld; on a row the request is
    evidence on, what was asked too, in place of the press it asked; a row
    that is a held request (``held``) says that itself."""

    presses = [*map(as_written, offer.actions)]
    withheld = (written_fact("Blocked", offer.withheld),) if offer.withheld else ()
    evidence = [*item["evidence"], *withheld]
    if item.get("held"):
        return cast(Item, {**item, "presses": presses, "evidence": evidence})
    entry = EntityLink(str(asked(row, who=asker)), url=request_url(row.id))
    # Held in the instance the finding is of, it is the step that waits, whichever command it asks.
    own = item["finding"].instance == instances.filed_in(row)
    return cast(
        Item,
        {
            **item,
            "held": True,
            "instance": item["instance"] or instances.filed_in(row),
            "presses": presses,
            "finding": replace(
                finding := item["finding"],
                steps=tuple(
                    step
                    for step in finding.steps
                    if not (isinstance(step, Press) and (own or step.capability == row.capability))
                ),
            ),
            "evidence": [*evidence, written_fact("Requested", entry)],
        },
    )
