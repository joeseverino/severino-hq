"""What the domains raise on the queue: the findings of their rules, and the held requests.

A domain, a host section or an extension, raises nothing of its own: an item
is a finding of a rule about its records (``FindingRule.domain``), or a change
an agent asked for that waits on a person. Each is a ``Finding`` and reaches a
page worded by ``dashboard.finding_rows``.
"""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any, cast

from django.core.exceptions import ImproperlyConfigured

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST
from hq.platform.application.routes import reverse
from hq.platform.core.lapses import Lapse

from .asks import DONE, FAILED, RUNNING, Standing
from .findings.derived import estate_findings
from .findings.model import Finding, FindingRule, opens, written_fact
from .findings.rules import finding_rules, rule_for
from .infrastructure import ResourceState, declared_resources, resource_health
from .labels import capfirst, dotted, lower_first, say
from .projection import projected
from .references import Kind
from .security import Principal, cli_principal, internal_principal
from .sequences import PERSON, Example, Read, SequenceSpec, StepSpec
from .tone import Phrase, Tone
from .ui import counted, ended
lazy from .agent_access import agent_name, client_names
lazy from .agent_devices import awaiting, device_anchor, wants_to_act
lazy from .answer_clock import reached
lazy from .approval_review import ENDS_ON, ChangePreview, asked, ends, preview
lazy from .approvals import Offer, decided_since, offers, pending, reads_every_hold
lazy from .automation_runs import started_from
lazy from .derivations import as_of
lazy from .domains import all_domains
lazy from .entity_links import EntityLink
lazy from .history import asked_by
lazy from .sequences import ways_of_operation
lazy from .work_runs import standing

# The section that raises a finding about the estate, which its subject gates.
INFRASTRUCTURE = "hq.infrastructure"
# The section that raises each change an agent asked for, held for a person.
APPROVALS = "hq.approvals"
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

    if not finding.asks:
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


def _approval_entry(held: ApprovalRequest) -> str:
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


def _applying() -> tuple[Finding, ...]:
    """The card of each request a person approved whose work no other
    workflow follows, at the same place and anchor, as its way
    (``APPROVED``) says that work stands: followed while it is
    under way (``Finding.under_way``), then its outcome, linked to its page,
    so an approval is answered on the card it was given on. Decided, it is
    set aside like any other item; a held request is not."""

    ways = APPROVED.now()
    askers = asked_by(ApprovalRequest, [way.held for way in ways.values()])
    items = []
    for way in ways.values():
        lines = APPROVED.lines(APPROVED.of(way))
        if lines is None:
            continue
        held, work = way.held, lines.step.standing
        items.append(
            Finding(
                rule=APPROVAL,
                subject=str(held.id),
                severity=Tone.SERIOUS if lines.failed else Tone.ATTENTION,
                claim=str(asked(held, who=askers.get(str(held.pk)))),
                why="An operator approved this change.",
                gist=str(dotted(lines.sequence.said, lines.explanation)),
                primary=opens("Open run", work.url),
                since=held.decided_at,
                under_way=lines.under_way,
                says_its_work=True,
            )
        )
    return tuple(items)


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
                gist="" if sentence.whole else _asked_change(shown),
                evidence=((ENDS_ON, ending),) if ending else (),
                primary=opens("", _approval_entry(held)),
                since=held.created_at,
                held=True,
            )
        )
    return tuple(items)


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
    items = [_offering(item, offered[held[item["url"]].pk]) if item.get("url") in held else item for item in items]
    return _asked_from(items, held)


def _asked_from[Item: Mapping[str, Any]](items: list[Item], held: Mapping[str, ApprovalRequest]) -> list[Item]:
    """``items`` with each held request started from a finding listed among
    them (``automation_runs.started_from``) as that finding's row, the row
    that says why: it carries the request's decisions in place of the press
    already asked, and the request lists no row of its own."""

    asked = {
        key: (row, item)
        for item in items
        if (row := held.get(item.get("url", ""))) is not None
        and item.get("held")
        and (key := started_from(row.capability, row.payload or {}))
    }
    found = {key: asked[key] for item in items if (key := _finding_of(item)) in asked}
    joined = {request["key"] for _row, request in found.values()}
    return [
        _joined(item, *found[key]) if (key := _finding_of(item)) in found else item
        for item in items
        if item["key"] not in joined
    ]


def _finding_of(item: Mapping[str, Any]) -> str:
    """The key of the finding ``item`` is the row of (``dashboard.item_key``)."""

    return str(item["key"]).removeprefix(f"{item['source_id']}:")


def _joined[Item: Mapping[str, Any]](item: Item, row: ApprovalRequest, request: Mapping[str, Any]) -> Item:
    asked = written_fact("Asked", EntityLink(request["label"], url=request["url"]))
    return cast(
        Item,
        {
            **item,
            "held": True,
            "action": "",
            "actions": [*item.get("actions", ()), *request["actions"]],
            "steps": [
                step
                for step in item.get("steps", ())
                if not (step["kind"] == "press" and step["link"]["capability"] == row.capability)
            ],
            "facts": [*item.get("facts", ()), asked, *request.get("facts", ())],
        },
    )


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


def _offering[Item: Mapping[str, Any]](item: Item, offer: Offer) -> Item:
    """A held request's item with the decisions its reader may take, and why any other is withheld."""

    withheld = EntityLink(offer.withheld, url=offer.href) if offer.href else offer.withheld
    facts = [*item.get("facts", ()), *([written_fact("Decision", withheld)] if offer.withheld else [])]
    return cast(Item, {**item, "actions": [*item.get("actions", ()), *map(asdict, offer.actions)], "facts": facts})


def _asked_change(shown: ChangePreview) -> str:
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
    return ended(f"{shown.label}: {', '.join(moves)}{rest}") if moves else ""


# An approved change's way through the work its call queued: the person's
# approval, then that work as every list of work says it stands. Its subjects
# are the approvals whose work no other workflow takes as a step
# (``sequences.ways_of_operation``), so an approval is drawn in one place.
# The longest a run an approval queued is followed from its decision.
_FOLLOWED_FOR = timedelta(days=1)
# An approval's way leaves the queue once it was decided that long ago.
_DECIDED = Lapse(((ApprovalRequest.State.APPROVED, "decided_at", _FOLLOWED_FOR),))
# How long an approval's way stays once its work ended, so its outcome is read where it was given.
OUTCOME_SHOWN = timedelta(minutes=15)


@dataclass(frozen=True)
class Approved:
    """A request a person approved, and the work its call queued."""

    held: ApprovalRequest
    operation: OperationRequest


def _approval(way: Approved) -> Read:
    entry = reverse("core:approval_entry", kwargs={"approval_id": way.held.id})
    return Read(Standing(DONE, since=way.held.decided_at, word="Approved", url=entry))


def _work(way: Approved) -> Read:
    return Read(standing(way.operation))


_DECISION = StepSpec("Approval", _approval, PERSON)
_RUN = StepSpec("Run", _work, HOST)


def _subjects() -> dict[str, Approved]:
    """Each approval decided within ``_FOLLOWED_FOR`` whose call queued work
    still under way or ended within ``OUTCOME_SHOWN``, by that work's id."""

    decided = decided_since(as_of(_DECIDED, ApprovalRequest.objects.all()) - _FOLLOWED_FOR)
    work = OperationRequest.objects.filter(approval__in=decided).select_related("resource", "approval")
    first: dict[str, OperationRequest] = {}
    for operation in work.order_by("-created_at"):
        first[str(operation.approval_id)] = operation
    found = {}
    for operation in first.values():
        if (done := operation.completed_at) is not None and reached(done + OUTCOME_SHOWN):
            continue
        if (held := operation.approval) is not None and not ways_of_operation(operation):
            found[str(operation.pk)] = Approved(held, operation)
    return found


# The example estate's approved package upgrade (``example_estate.automation.approved_held``).
_UPGRADE = "6d299881-5ab0-57fa-a476-caa6c89b0c0a"

APPROVED = SequenceSpec(
    "approved",
    (_DECISION, _RUN),
    about=lambda way: "Approved change",
    subjects=_subjects,
    examples={
        "running": Example("held-run-running", _UPGRADE, _RUN, RUNNING),
        "failed": Example("held-run-failed", _UPGRADE, _RUN, FAILED),
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflow an approved change's work goes through."""

    return (APPROVED,)
