"""What the domains raise on the queue: the findings of their rules, and the held requests.

A domain, a host section or an extension, raises nothing of its own: an item
is a finding of a rule about its records (``FindingRule.domain``), or a change
an agent asked for that waits on a person. Each is a ``Finding`` and reaches a
page worded by ``dashboard.finding_rows``.
"""

from collections.abc import Mapping
from dataclasses import asdict
from typing import Any, cast

from django.core.exceptions import ImproperlyConfigured

from hq.domains.control_plane.models import ApprovalRequest
from hq.platform.application.routes import reverse

from . import instances
from .findings.derived import estate_findings
from .findings.model import Finding, FindingRule, opens, written_fact
from .findings.rules import finding_rules, rule_for
from .infrastructure import ResourceState, declared_resources, resource_health
from .labels import capfirst, say
from .projection import projected
from .references import Kind
from .security import Principal, cli_principal, internal_principal
from .tone import Phrase, Tone
from .ui import ended
lazy from .agent_access import agent_name, client_names
lazy from .agent_devices import awaiting, device_anchor, wants_to_act
lazy from .approval_review import asked
lazy from .approvals import Offer, offers, pending, reads_every_hold
lazy from .domains import all_domains
lazy from .entity_links import EntityLink
lazy from .history import asked_by

# The section that raises a finding about the estate, which its subject gates.
INFRASTRUCTURE = "hq.infrastructure"
# The section that raises each change an agent asked for, held for a person.
APPROVALS = "hq.approvals"
# What a device awaiting a person's approval is raised under.
APPROVAL = "approval"
# How a finding's severity reads before the bar its rule declares for it.
_RATED = {Tone.SERIOUS: "urgent once", Tone.ATTENTION: "worth attention once", Tone.NEUTRAL: "a note when"}


def finding_why(finding: Finding, rule: FindingRule | None) -> str:
    """What was read, then the bar it crossed: "56 MB of 29 GB free. Free
    space is under 512 MB and 3% of the disk." The one place a
    finding's reason is worded: its own ``why`` where its detector words
    one, else from its gist and its rule's ``bars``."""

    if rule is None or finding.why:
        return finding.why
    bar = rule.bars.get(finding.severity, "")
    if not bar:
        return finding.gist
    crossed = ended(capfirst(bar))
    # Said, so a gist that quotes an age is worded afresh here too.
    return say(t"{cast(Phrase, finding.gist)} {Phrase(crossed)}") if finding.gist else crossed


def rated(severity: str, bar: str) -> str:
    """A rule's ``bar`` as the clause its severity reads in: "urgent once free space is under 512 MB"."""

    return f"{_RATED.get(Tone(severity), _RATED[Tone.ATTENTION])} {bar}"


def raising_domains() -> frozenset[str]:
    """Each domain that raises items on the queue: Infrastructure for the
    estate's findings, each one a rule names for its records, and Approvals
    for the held requests."""

    named = frozenset({INFRASTRUCTURE, APPROVALS, *(rule.domain for rule in finding_rules() if rule.domain)})
    if unknown := named - {domain.id for domain in all_domains()}:
        raise ImproperlyConfigured(f"A finding rule names a section HQ does not have: {', '.join(sorted(unknown))}.")
    return named


def raised(domain: str) -> tuple[Finding, ...]:
    """What ``domain`` raises on the queue: the findings of each rule about
    its records, and under Infrastructure, each finding about the estate that
    HQ can speak for now."""

    return _raised().get(domain, ())


def infrastructure() -> tuple[Finding, ...]:
    """What Infrastructure raises: ``raised`` for the section of the estate's findings."""

    return raised(INFRASTRUCTURE)


@projected
def _raised() -> dict[str, tuple[Finding, ...]]:
    found: dict[str, list[Finding]] = {}
    for finding in queue_findings():
        if not held_back(finding):
            found.setdefault(raising_section(finding), []).append(finding)
    return {domain: tuple(items) for domain, items in found.items()}


def raising_section(finding: Finding) -> str:
    """The domain that raises ``finding``: its rule's, else Infrastructure.
    Its queue item's key starts with it, wherever the finding is drawn."""

    rule = rule_for(finding.rule)
    return (rule.domain if rule is not None else "") or INFRASTRUCTURE


# Why a finding that asks waits off the queue, by the state of the record it
# is about: one whose change waits to apply (the normal state between its
# declaration and its apply, ``resource_health``) may speak of what that apply
# replaces, and one switched off is applied and checked by nothing. Every
# other state, a record nothing converges or reads back included, is one the
# queue speaks for, since it is where it stays.
_HELD_BY = {ResourceState.PENDING: "Once its change applies", ResourceState.OFF: "Not while switched off"}
# Why a finding about a kind waits: HQ checks none of its records, each one
# waiting to apply, switched off, or of a kind it only records, so a claim
# about reading the kind is one nobody can act on.
_UNCHECKED = frozenset({*_HELD_BY, ResourceState.DECLARED})
_KIND_HELD = "No record of its type is checked"


def held_back(finding: Finding) -> str:
    """Why ``finding``, which asks someone to act, is not on Needs you, ""
    where nothing holds it back: the one answer the queue raises by and
    every other page that draws the finding says on its row. A note asks
    nothing, so it is never listed, as its mark says (``Finding.asks``)."""

    # A workflow's step says its work, and its way raises it only while it
    # stands there, whatever state its record is in, so the step that is the
    # person's always has a row.
    if not finding.asks or finding.says_its_work:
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


def queue_findings() -> tuple[Finding, ...]:
    """The estate's findings the queue is raised from, as HQ itself reads
    them. A page that draws the queue asks these, never a reader's own, so
    they are derived once in its request, asked at its top level, where they
    may be served while refreshed."""

    return estate_findings(principal=cli_principal())


def approval_queue() -> str:
    """The audit log narrowed to the changes still waiting for a person."""

    return f"{reverse('core:audit_list')}?awaiting=1"


def rows() -> tuple[Finding, ...]:
    """The row of each listed instance no domain's finding is the row of,
    and, for each held request filed only in instances none of which has a
    row, its ask as the row of the first, so every open instance and every
    held request is on the queue once."""

    raised = {name for found in _raised().values() for finding in found for name in instances.names_of(finding)}
    listed = instances.instances()
    held = instances.held_in()
    covered = {pk for name in listed.keys() | raised for pk in held.get(name, ())}
    drawn = [row for name, each in listed.items() if name not in raised and (row := instances.row(each))]
    waiting = {str(row.pk): row for row in pending(principal=internal_principal("action-queue"), limit=None)}
    for name, ids in sorted(held.items()):
        if (orphan := next((pk for pk in ids if pk not in covered), None)) is not None:
            covered.update(ids)
            drawn.append(instances.asked_row(waiting[orphan], name))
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
            severity=Tone.ATTENTION,
            claim=wants_to_act(agent_name(device.identity, names), device),
            why="An agent called from a device no person has approved. " + DEVICE_HELD,
            primary=opens("Open agents", f"{page}#{device_anchor(device.pk)}"),
            since=device.first_seen,
            held=True,
        )
        for device in awaiting(principal)
    )


# What a device awaiting approval means, said by its item.
DEVICE_HELD = "Its agent's calls from it do nothing until you approve or block it."


def readable_by[Item: Mapping[str, Any]](principal: Principal, items: list[Item]) -> list[Item]:
    """The composed queue as ``principal`` may read it.

    The queue is composed once at the operator's authority, so each door to one
    reader takes out here what that reader may not be told, and adds the
    decisions ``approvals.offers`` offers it on each row a held request is
    evidence on (``instances.held_in``): a request's own row, which it may
    not read, goes.
    """

    items = [told for item in items for told in _told(principal, item)]
    asks = {pk for item in items for pk in item.get("asked", ())}
    if not asks:
        return items
    held = {str(row.pk): row for row in pending(principal=internal_principal("action-queue"), limit=None)}
    if not reads_every_hold(principal):
        own = {str(row.pk) for row in pending(principal=principal, limit=None)}
        held = {pk: row for pk, row in held.items() if pk in own}
    seen = {pk: held[pk] for pk in asks if pk in held}
    offered = offers(principal, seen.values())
    askers = asked_by(ApprovalRequest, list(seen.values()))
    shown = []
    for item in items:
        rows = [seen[pk] for pk in item.get("asked", ()) if pk in seen]
        if rows:
            shown.append(_offering(item, rows, offered, askers))
        elif not (item.get("held") and item.get("asked")):
            # A row that is a held request is the reader's only where they may read the request.
            shown.append(item)
    return shown


def _told[Item: Mapping[str, Any]](principal: Principal, item: Item) -> list[Item]:
    """``item`` as ``principal`` may read it: without the lines of what
    follows from it that it may not read, or, where it may not read the item,
    each thing that follows from it that it may, so no reader loses one."""

    consequences = item.get("consequences", ())
    told = [each for each in consequences if principal.permits(*each.get("read_capabilities", ()))]
    if not principal.permits(*item.get("read_capabilities", ())):
        return told
    if len(told) == len(consequences):
        return [item]
    untold = [fact for each in consequences if each not in told for fact in each["beneath"]]
    return [cast(Item, {**item, "facts": [fact for fact in item["facts"] if fact not in untold], "consequences": told})]


def _offering[Item: Mapping[str, Any]](
    item: Item, rows: list[ApprovalRequest], offered: Mapping[Any, Offer], askers: Mapping[str, Any]
) -> Item:
    """``item`` with the decisions its reader may take on each held request
    it carries, and why any other is withheld; on a row the request is
    evidence on, what was asked too, in place of the press it asked. A row
    that is a held request (``held``) says what was asked itself: no press
    is filed in a step that waits for a person on its page."""

    actions, facts = [*item.get("actions", ())], [*item.get("facts", ())]
    for row in rows:
        offer = offered[row.pk]
        actions.extend(map(asdict, offer.actions))
        if offer.withheld:
            withheld = EntityLink(offer.withheld, url=offer.href) if offer.href else offer.withheld
            facts.append(written_fact("Decision", withheld))
    if item.get("held"):
        return cast(Item, {**item, "actions": actions, "facts": facts})
    pressed = {row.capability for row in rows}
    entries = [
        written_fact(
            "Asked",
            EntityLink(
                str(asked(row, who=askers.get(str(row.pk)))),
                url=reverse("core:approval_entry", kwargs={"approval_id": row.id}),
            ),
        )
        for row in rows
    ]
    return cast(
        Item,
        {
            **item,
            "held": True,
            "action": "",
            "actions": actions,
            "steps": [
                step
                for step in item.get("steps", ())
                if not (step["kind"] == "press" and step["link"]["capability"] in pressed)
            ],
            "facts": [*facts, *entries],
        },
    )
