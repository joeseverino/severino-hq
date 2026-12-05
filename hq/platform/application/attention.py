"""What the host's sections raise on the queue: the findings of their rules, and the held requests.

A section raises nothing of its own: an item is a finding of a rule about its
records (``FindingRule.domain``), or a change an agent asked for that waits on
a person. Each is a ``Finding``, as an extension's are, and reaches a page
worded by ``dashboard.finding_rows``.
"""

from collections.abc import Mapping
from dataclasses import asdict, replace
from datetime import timedelta
from typing import Any, cast

from django.core.exceptions import ImproperlyConfigured
from django.utils.text import capfirst

from hq.domains.control_plane.models import ApprovalRequest
from hq.platform.application.routes import reverse
from hq.platform.core.lapses import Lapse

from .derivations import as_of, reached
from .display_words import written_by_machine
from .findings.derived import estate_findings
from .findings.model import Fact, Finding, FindingRule, opens, written_fact
from .findings.rules import finding_rules, rule_for
from .infrastructure import ResourceState, enabled_resources, resource_health
from .labels import lower_first
from .moments import Reworded
from .projection import read_once
from .references import Kind
from .security import cli_principal, internal_principal
from .tone import Tone
from .ui import counted, ended
lazy from .agent_devices import awaiting, device_anchor
lazy from .approval_review import ENDS_ON, asked, ends, preview, work
lazy from .approvals import Offer, decided_since, offers, pending, reads_every_hold
lazy from .asks import FAILED
lazy from .domains import host_domains
lazy from .history import asked_by

# The section that raises a finding about the estate, which its subject gates.
INFRASTRUCTURE = "hq.infrastructure"
# The section that raises each change an agent asked for, held for a person.
APPROVALS = "hq.approvals"
# How a finding's severity reads before the bar its rule declares for it.
_RATED = {Tone.SERIOUS: "urgent once", Tone.ATTENTION: "worth attention once", Tone.NEUTRAL: "a note when"}
# The labels a row's line says, and the values of each, before it counts
# the rest; the open row's facts hold them all.
_LINE_LABELS = 2
_LINE_VALUES = 3


def finding_line(finding: Finding) -> str:
    """The line under a finding's title: what HQ read of this one, its
    evidence by label, "Not read: Containers, DNS records; Last read: 3 days
    ago". The one place a row's line is worded, so it says only what was
    read and never what its title names, and a finding with nothing more
    draws its title alone."""

    # Reworded, so an age among the evidence never holds what quotes it.
    return Reworded(_line, finding.evidence, finding.said)


def _line(evidence: tuple[Fact, ...], said: str) -> str:
    # A fact naming what the title already names (its machine, its
    # container) says nothing the row does not, and what a machine wrote (a
    # digest) is read exactly in the open row, drawn as code.
    title = said.casefold()
    by_label: dict[str, list[str]] = {}
    for label, value in evidence:
        if not written_by_machine(str(value)) and str(value).casefold() not in title:
            by_label.setdefault(label, []).append(str(value))
    said = [_values(label, values) for label, values in list(by_label.items())[:_LINE_LABELS]]
    more = len(by_label) - len(said)
    return "; ".join(said) + (f", and {more} more" if more > 0 else "")


def _values(label: str, values: list[str]) -> str:
    shown = values[:_LINE_VALUES]
    more = len(values) - len(shown)
    return f"{label}: {', '.join(shown)}" + (f", and {more} more" if more > 0 else "")


def finding_why(finding: Finding, rule: FindingRule | None) -> str:
    """Why a finding matters, then the bar it crossed: "Writes fail once it
    fills. Urgent once free space is under 512 MB and 3% of the disk." Said
    behind its row, whose line says what was read (``finding_line``)."""

    if rule is None:
        return finding.why or finding.explanation
    bar = rule.bars.get(finding.severity, "")
    rating = ended(capfirst(rated(finding.severity, bar))) if bar else ""
    return " ".join(said for said in (finding.explanation, rating) if said)


def rated(severity: str, bar: str) -> str:
    """A rule's ``bar`` as the clause its severity reads in: "urgent once free space is under 512 MB"."""

    return f"{_RATED.get(Tone(severity), _RATED[Tone.ATTENTION])} {bar}"


def raising_domains() -> frozenset[str]:
    """Each host section that raises items on the queue: Infrastructure for
    the estate's findings, each one a rule names for its records, and
    Approvals for the held requests."""

    named = frozenset({INFRASTRUCTURE, APPROVALS, *(rule.domain for rule in finding_rules() if rule.domain)})
    if unknown := named - {domain.id for domain in host_domains()}:
        raise ImproperlyConfigured(f"A finding rule names a section HQ does not have: {', '.join(sorted(unknown))}.")
    return named


def raised(domain: str) -> tuple[Finding, ...]:
    """What ``domain`` raises on the queue: the findings of each rule about
    its records, and under Infrastructure, each finding about the estate that
    HQ can speak for now."""

    return read_once("attention.raised", _raised).get(domain, ())


def infrastructure() -> tuple[Finding, ...]:
    """What Infrastructure raises: ``raised`` for the section of the estate's findings."""

    return raised(INFRASTRUCTURE)


def _raised() -> dict[str, tuple[Finding, ...]]:
    resources = enabled_resources()
    health_by_key = {resource.key: resource_health(resource) for resource in resources}
    found: dict[str, list[Finding]] = {}
    for finding in _findings_to_raise(resources, health_by_key):
        found.setdefault(raising_section(finding), []).append(finding)
    return {domain: tuple(items) for domain, items in found.items()}


def raising_section(finding: Finding) -> str:
    """The host section that raises ``finding``: its rule's, else Infrastructure.
    Its queue item's key starts with it, wherever the finding is drawn."""

    rule = rule_for(finding.rule)
    return (rule.domain if rule is not None else "") or INFRASTRUCTURE


def _findings_to_raise(resources, health_by_key: dict[str, dict[str, str]]) -> tuple[Any, ...]:
    """The estate's findings whose subject HQ can speak for now."""

    actionable_keys = {
        resource.key
        for resource in resources
        if health_by_key[resource.key]["state"] not in {ResourceState.PENDING, ResourceState.DECLARED}
    }
    actionable_kinds = {resource.kind for resource in resources if resource.key in actionable_keys}
    return tuple(
        finding
        for finding in estate_findings(principal=cli_principal())
        if _subject_confirmed(finding, actionable_keys, actionable_kinds)
    )


def _subject_confirmed(finding: Any, actionable_keys: set[str], actionable_kinds: set[str]) -> bool:
    """Whether HQ has confirmed what a finding is about.

    A resource subject waits until HQ has confirmed it; any other subject (a
    connection, a domain, a machine) is a fact already observed. A finding
    with no subject that names a kind waits until one of that kind is
    confirmed.
    """

    if key := Kind.RESOURCE.identity_in(finding.subject):
        return key in actionable_keys
    return bool(finding.subject) or not finding.scope or finding.scope in actionable_kinds


def _approval_entry(held) -> str:
    return reverse("core:approval_entry", kwargs={"approval_id": held.id})


def approval_queue() -> str:
    """The audit log narrowed to the changes still waiting for a person."""

    return f"{reverse('core:audit_list')}?awaiting=1"


# What a held request is raised under: no host rule, so it says its own why.
APPROVAL = "approval"
# What holding a request means, said by its item.
HELD = "HQ writes nothing until an operator approves or rejects it."


def waiting_for_approval() -> tuple[Finding, ...]:
    """One item per change an agent asked for, then per one approved whose
    work is under way or just ended. Nothing is written until a person decides."""

    return _pending() + _applying()


# How long an approved request's card stays as its work's outcome once that ends.
OUTCOME_SHOWN = timedelta(minutes=15)
# What an approved request's card says of itself, its work's standing beside it.
APPROVED = "Approved."


def _applying() -> tuple[Finding, ...]:
    """The card of each request a person approved whose call queued work, at
    the same place and anchor, as that work stands: under way, followed until
    it ends (``Finding.under_way``), then its outcome linked to its page for
    ``OUTCOME_SHOWN``, so an approval is answered on the card it was given on."""

    items = []
    decided = decided_since(as_of(_APPROVED_SHOWN, ApprovalRequest.objects.all()) - _APPROVED_FOR)
    askers = asked_by(ApprovalRequest, decided)
    for held in decided:
        queued = work(held)
        if queued is None:
            continue
        operation, standing = queued
        if not standing.live and reached(operation.updated_at + OUTCOME_SHOWN):
            continue
        # Work with no page of its own is read on the request that asked for it.
        page = opens("Open run", standing.url) if standing.url else opens("Open request", _approval_entry(held))
        items.append(
            Finding(
                rule=APPROVAL,
                subject=str(held.id),
                severity=Tone.SERIOUS if standing.state == FAILED else Tone.ATTENTION,
                claim=str(asked(held, who=askers.get(str(held.pk)))),
                why="An operator approved this change. " + APPROVED,
                primary=page,
                since=held.decided_at,
                # Its title and its button open the run, so its standing links nothing.
                under_way=replace(standing, url=""),
                held=True,
            )
        )
    return tuple(items)


# The longest a run an approval queued is followed from its decision.
_APPROVED_FOR = timedelta(days=1)
# An approval's card leaves the queue once it was decided that long ago.
_APPROVED_SHOWN = Lapse(((ApprovalRequest.State.APPROVED, "decided_at", _APPROVED_FOR),))


def _pending() -> tuple[Finding, ...]:
    items = []
    held_now = pending(principal=internal_principal("action-queue"))
    askers = asked_by(ApprovalRequest, held_now)
    for held in held_now:
        shown = preview(held)
        sentence = asked(held, shown, askers.get(str(held.pk)))
        ending = ends(held)
        items.append(
            Finding(
                rule=APPROVAL,
                subject=str(held.id),
                severity=Tone.ATTENTION,
                claim=str(sentence),
                why="An agent asked for this change. " + HELD,
                # A claim that says the whole change leaves nothing more to say of it.
                evidence=(*(() if sentence.whole else _asked_change(shown)), *(((ENDS_ON, ending),) if ending else ())),
                primary=opens("", _approval_entry(held)),
                since=held.created_at,
                held=True,
            )
        )
    return tuple(items)


def devices_awaiting(principal) -> tuple[Finding, ...]:
    """One item per device whose agent waits for ``principal``'s approval
    (``agent_devices.awaiting``). Its calls do nothing until a person
    approves or blocks it, so it is decided, never dismissed."""

    page = reverse("agent_policy")
    return tuple(
        Finding(
            rule=APPROVAL,
            subject=device_anchor(device.pk),
            severity=Tone.ATTENTION,
            claim=f"{device.identity.client_id} wants to act from {device.name or device.node_id}",
            why="An agent called from a device no person has approved. " + DEVICE_HELD,
            primary=opens("Open agents", f"{page}#{device_anchor(device.pk)}"),
            since=device.first_seen,
            held=True,
        )
        for device in awaiting(principal)
    )


# What a device awaiting approval means, said by its item.
DEVICE_HELD = "Its agent's calls from it do nothing until you approve or block it."


def readable_by[Item: Mapping[str, Any]](principal, items: list[Item]) -> list[Item]:
    """The composed queue as ``principal`` may read it.

    The queue is composed once at the operator's authority, so each door to one
    reader takes out here what that reader may not be told, and adds the
    decisions ``approvals.offers`` offers it.
    """

    items = [told for item in items for told in _told(principal, item)]
    if not any(item.get("held") for item in items):
        return items
    held = {_approval_entry(row): row for row in pending(principal=internal_principal("action-queue"), limit=None)}
    if not reads_every_hold(principal):
        own = {row.pk for row in pending(principal=principal, limit=None)}
        items = [item for item in items if item.get("url") not in held or held[item["url"]].pk in own]
    offered = offers(principal, (held[item["url"]] for item in items if item.get("url") in held))
    return [_offering(item, offered[held[item["url"]].pk]) if item.get("url") in held else item for item in items]


def _told[Item: Mapping[str, Any]](principal, item: Item) -> list[Item]:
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


def _offering[Item: Mapping[str, Any]](item: Item, offer: Offer) -> Item:
    """A held request's item with the decisions its reader may take, and why any other is withheld."""

    facts = [*item.get("facts", ()), *([written_fact("Decision", offer.withheld)] if offer.withheld else [])]
    return cast(Item, {**item, "actions": [*item.get("actions", ()), *map(asdict, offer.actions)], "facts": facts})


def _asked_change(shown) -> tuple[Fact, ...]:
    """What an asked-for change would do, as far as its first three fields."""

    moves = [
        (
            f"{lower_first(row.named)} from {row.before} to {row.after or 'empty'}"
            if row.before
            else f"{lower_first(row.named)} set to {row.after}"
        )
        for row in shown.changes[:3]
    ]
    more = len(shown.changes) - len(moves)
    rest = f", and {counted(more, 'more field', 'more fields')}" if more > 0 else ""
    return ((shown.label, f"{', '.join(moves)}{rest}"),) if moves else ()
