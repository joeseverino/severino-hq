"""Canonical operating snapshot for HQ delivery adapters.

Assembly only. Every figure, row and queue entry below is a section's own
answer, asked once and named here for transport: this module imports no
model and decides no number.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict
from functools import partial
from typing import TYPE_CHECKING, Any, TypedDict, cast

from django.utils import timezone

from hq.domains.contacts import inbox
from hq.domains.content import dashboard as content_figures
from hq.domains.expenses import dashboard as expense_figures
from hq.domains.projects import dashboard as project_figures
from hq.platform.application.url_query import with_query

from .action_links import Press
from .attention import APPROVALS, devices_awaiting, finding_why, raising_section, readable_by, standings, standings_of
from .derivations import derivation
from .derived_inputs import DASHBOARD_READS, MARK_READS, QUEUE_READS, READER_QUEUE_READS, composed_variant
from .domains import (
    all_domains,
    domain_attention_items,
    domain_dashboard_cards,
    domain_dashboard_sections,
    provided,
    reader_variant,
)
from .findings.derived import finding_key, offered_finding, raised_findings
from .findings.fold import said_beneath
from .findings.model import ITS_KIND, Finding, FindingEvidence, written_fact
from .findings.rules import rule_for
from .findings.steps import WrittenStep
from .json_schemas import as_written
from .plugins import DashboardPlace, card_figures, source_overview
from .projection import iso, projection_scope
from .security import Capability, Principal
from .workflows import WrittenAction
lazy from .action_items import AUDIT_LABEL, count_waiting, item_key, item_revision, with_aside_state
lazy from .answers.estate import ActionItem
lazy from .decisions import doing
lazy from .instances import Stands, instances, stands
lazy from .resources import list_resource
lazy from .routes import reverse
lazy from .tables import Fact
lazy from .ui import DomainOverview

if TYPE_CHECKING:
    from .asks import StandingAnswer
    from .audit_specs import AuditItem


@derivation("dashboard.highlights", reads=DASHBOARD_READS, vary=reader_variant)
def dashboard_highlights(principal: Principal) -> dict[str, Any]:
    """Group headline readings and optional visuals from existing contracts, as ``principal`` may read them.

    Derived once per change and set of capabilities: each extension's cards
    and overview are derivations of their own, so this composes what is
    stored.
    """

    domains = {domain.id: domain for domain in all_domains()}
    placed: dict[DashboardPlace, list[dict[str, Any]]] = {place: [] for place in DashboardPlace}
    compact: list[Fact] = []
    for section in domain_dashboard_sections(principal):
        domain = domains[section["id"]]
        overview = _overview(domain, principal) if len(section["cards"]) > 1 else None
        figures = card_figures(section["cards"])
        charted = overview is not None and overview.charts
        if overview is not None and overview.kpis:
            figures = overview.kpis
        # A section fills a card of its own with a chart to lead with, or
        # figures enough to stand level with the card beside it.
        if not charted and len(figures) < CARD_FIGURES:
            compact.extend(figures)
            continue
        placed[domain.integration.dashboard_place].append({**section, "overview": overview, "figures": figures})
    return {"highlights": placed[DashboardPlace.TOP], "below": placed[DashboardPlace.BOTTOM], "compact": compact}


# A highlight card pairs with the one beside it. Fewer figures than this leave
# it a line beside that card's rows, so they read in the strip instead.
CARD_FIGURES = 3


def _overview(domain, principal: Principal) -> DomainOverview | None:
    provider = domain.integration.overview
    return source_overview(domain.id, partial(provided, provider, principal)) if provider else None


@derivation("attention.work", reads=QUEUE_READS, vary=composed_variant)
def work_queue() -> list[KeptItem]:
    """The composed queue, flattened for transport, derived once per change.

    Derived from ``domain_attention_items`` rather than assembled here: the
    domains own what needs doing, and this is only the shape it travels in.
    ``url`` rides along so no consumer needs a table to turn an entry back into
    a link. The host's part and each extension's are derived on their own, so
    a change to one composes the rest from what is stored.
    """

    entries = domain_attention_items()
    queued = {finding_key(entry["finding"]): stands(entry["finding"], queued=True) for entry in entries}
    return gathered_rows(entries, standings() | queued)


def _reader(principal: Principal) -> tuple[Any, ...]:
    # Who, as well as what they may read: a credential reads only its own person's held requests,
    # and a held request is never offered to its asker.
    return (principal.actor, principal.interface, principal.person_key, *reader_variant(principal))


def readable_queue(principal: Principal, *, only: Callable[[KeptItem], bool] | None = None) -> list[QueueItem]:
    """The queue as ``principal`` reads it (``_told``), each row as it stands
    for them (``offered_rows``), the one way each door reads it; with
    ``only``, the rows it keeps, the rest never asked about."""

    return offered_rows(filter(only, _told(principal)) if only else _told(principal), principal)


@derivation("attention.readable", reads=READER_QUEUE_READS, vary=_reader)
def _told(principal: Principal) -> list[KeptItem]:
    """The composed queue ``principal`` may read (``attention.readable_by``),
    with each device waiting for their approval
    (``attention.devices_awaiting``), derived once per change, which no row's
    presses are part of."""

    devices = finding_rows(APPROVALS, _section_label(APPROVALS), devices_awaiting(principal), {})
    return [*readable_by(principal, work_queue()), *devices]


def offered_rows(rows: Iterable[KeptItem], reader: Principal) -> list[QueueItem]:
    """``rows`` as ``reader`` stands with each: whether they dismissed it
    (``action_items.with_aside_state``) and what they are offered to do about
    it (``findings.derived.offered_finding``). The one way a kept row becomes
    one a page draws or a machine reads."""

    return [_offered(row, reader) for row in with_aside_state(rows, reader)]


def _offered(row: Mapping[str, Any], reader: Principal) -> QueueItem:
    return cast(
        QueueItem,
        {
            **{field: value for field, value in row.items() if field != "finding"},
            **_done_about(offered_finding(row["finding"], reader), row["leads_with"]),
            "consequences": [_offered(each, reader) for each in row["consequences"]],
        },
    )


@derivation("attention.going", reads=QUEUE_READS)
def going() -> tuple[str, ...]:
    """Each workflow instance a person set going whose row stands, by name
    (``instances.instances``), derived once per change."""

    return tuple(sorted(instances()))


@derivation("attention.count", reads=(*READER_QUEUE_READS, *MARK_READS), vary=_reader)
def waiting(principal: Principal) -> int:
    """How many items wait on one person: the queue as they may read it, less what they set aside."""

    return count_waiting(with_aside_state(_told(principal), principal))


class _DoneAbout(TypedDict):
    """The fields of a row that say what its reader does about it."""

    # Its page's words, where it leads with one.
    leads_with: str
    action: str
    steps: list[WrittenStep]
    no_help_reason: str
    links: list[WrittenAction]


class _Row(_DoneAbout):
    """What a ``Finding`` says as a row (``finding_rows``), whoever reads it."""

    key: str
    # The rule that raised it.
    rule: str
    revision: str
    source_id: str
    source: str
    label: str
    # Its line on its subject's own page, which names the subject already (``Finding.claim``).
    claim: str
    # Its line folded under its family's heading: what it is about alone where
    # its claim is the family's name, which the heading says already.
    in_family: str
    # What HQ read of this one, under its title (``Finding.gist``).
    detail: str
    count: int
    status: str
    url: str
    # The page of the workflow it is the row of, which its title opens (``Stands.opens``), or "".
    opens: str
    # Its lead is the list of every record of its subject's kind (``findings.model.opens_its_kind``).
    lists_its_kind: bool
    # What to read again so its check runs on fresh data, as the read's
    # payload (``Finding.read_now``); null where none is asked.
    read_now: dict[str, tuple[str, ...] | bool] | None
    actions: list[WrittenAction]
    subject: WrittenAction | None
    notice: bool
    # A request a person decides, never set aside (``Finding.held``).
    held: bool
    # The workflow instance it is the row of, as ``<workflow>:<key>``, or ""
    # (``instances.stands``); and the held request it is decided on, by id,
    # or "", whose decisions its reader is offered (``attention.readable_by``).
    instance: str
    asked: str
    # How the work HQ does on it now stands, so its row says it and asks
    # again (``Stands.under_way``); null while none is under way.
    under_way: StandingAnswer | None
    # How the step it stands at stands, the mark its row draws on its line;
    # null where it stands at none.
    standing: StandingAnswer | None
    # Who asked for the work or the request it is the row of (``Stands.asked_by``), or "".
    asked_by: str
    # Its claim and detail are that work's own words (``Stands.own_words``).
    says_its_work: bool
    # ISO 8601 of when it settles on its own (``Finding.until``), or "".
    until: str
    family: str
    # What was read and the bar it crossed (``attention.finding_why``).
    why: str
    # What clears it, or "".
    clears: str
    # ISO 8601, or "" when unknown.
    since: str
    observed_at: str
    # The kind of reading observed_at dates, or "".
    reads: str
    facts: list[FindingEvidence]
    read_capabilities: list[str]
    # The rows of what follows from it (``Finding.consequences``), so a reader
    # who may not read it is told those it may (``attention.readable_by``).
    consequences: list[Any]
    # The lines its cause's row says of it (``said_beneath``); empty unless
    # it follows from one.
    beneath: list[FindingEvidence]


class KeptItem(_Row):
    """A row as an answer kept for several readers holds it: no one's to draw
    until ``offered_rows`` reads it for its reader, from its finding."""

    finding: Finding


class QueueItem(_Row):
    """One action item as the queue partial and the machine doors carry it,
    for the reader ``offered_rows`` read it for."""

    # Whether they dismissed it.
    aside: bool


def finding_rows(
    source_id: str, source: str, findings: Iterable[Finding], work: Mapping[str, Stands]
) -> tuple[KeptItem, ...]:
    """``findings`` as the queue's rows: how a page draws what is wrong with
    the thing it is about, once read for its reader (``offered_rows``).
    ``work`` is what each carries of the workflow it is the row of, by its
    key, as the caller read it (``attention.standings``): wording a row reads
    nothing.

    A rule's finding is said in its rule's words where it says nothing of its
    own; one no rule raises (a held request) says its own ``family``, ``why``
    and ``clears``."""

    url = reverse("control_plane:findings")
    return tuple(_queue_item(source_id, source, finding, url, work) for finding in findings)


def estate_rows(findings: Iterable[Finding], reader: Principal) -> list[QueueItem]:
    """The estate's ``findings`` as ``reader``'s rows of the queue, each
    under the section that raises it (``attention.raising_section``), so a
    row drawn anywhere is the queue's own item, by the same key; one the
    queue holds back says why (``Stands.held_back``)."""

    raised = tuple(findings)
    work = standings_of(raised)
    rows = [
        finding_rows(section := raising_section(each), _section_label(section), (each,), work)[0] for each in raised
    ]
    for row in rows:
        if why := work[finding_key(row["finding"])].held_back:
            row["facts"].append(written_fact(AUDIT_LABEL, why))
    return offered_rows(rows, reader)


def rows_by_key(keys: Iterable[str], reader: Principal) -> dict[str, Mapping[str, Any]]:
    """The rows ``keys`` name that ``reader`` may be told of, by key: those of
    their queue, what follows from one of them too, then those of the estate's
    findings, one the queue holds back among them. A row a page words for
    itself (a check of its own, a step of the request) is none of them."""

    asked = set(keys)
    told = _told(reader) if asked else ()
    found: dict[str, Mapping[str, Any]] = {
        each["key"]: each for row in told for each in (row, *row["consequences"]) if each["key"] in asked
    }
    if rest := asked - found.keys():
        named = (f for f in raised_findings(principal=reader) if item_key(raising_section(f), finding_key(f)) in rest)
        found |= {row["key"]: row for row in readable_by(reader, estate_rows(named, reader))}
    return found


def _section_label(section: str) -> str:
    return next(domain.label for domain in all_domains() if domain.id == section)


def gathered_rows(entries: Iterable[Mapping[str, Any]], work: Mapping[str, Stands]) -> list[KeptItem]:
    """Entries the queue gathered (``plugins.gather_attention``), each its
    finding as ``finding_rows`` words it, in the order gathered."""

    return [
        row for entry in entries for row in finding_rows(entry["source_id"], entry["source"], (entry["finding"],), work)
    ]


def _done_about(finding: Finding, lead: str) -> _DoneAbout:
    """What ``finding`` offers the reader it was offered to, its row led by
    ``lead``, the page it opens, else the first command HQ runs for it now; a
    step a person takes elsewhere is said among its steps, never as the words
    of a link to somewhere it is not done."""

    return {
        "leads_with": lead,
        "action": lead or next((press.label for press in finding.offered if not press.refusal), ""),
        "steps": [as_written(step) for step in finding.steps if not isinstance(step, Press)],
        "no_help_reason": finding.no_help_reason,
        # A title that opens its subject's page leaves that page's links to it.
        "links": [as_written(link) for link in (finding.own_pages if finding.subject_link else finding.pages)],
    }


def _queue_item(
    source_id: str, source: str, finding: Finding, findings_url: str, work: Mapping[str, Stands]
) -> KeptItem:
    """``finding`` as a row, with what ``work`` holds of its workflow instance."""

    carried = work.get(finding_key(finding), Stands())
    rule = rule_for(finding.rule)
    primary = carried.lead or finding.primary
    # A finding of a page's own (an unmet check, a step a request contradicts) has no rule the findings page lists.
    url = primary.url if primary else with_query(findings_url, {"rule": finding.rule}) if rule else ""
    # A rule's findings are one kind of matter, named as the rule names itself.
    family = rule.title if rule is not None else finding.family
    return {
        "finding": finding,
        **_done_about(finding, primary.label if primary else ""),
        "key": item_key(source_id, finding_key(finding)),
        "rule": finding.rule,
        "revision": item_revision(finding),
        "source_id": source_id,
        "source": source,
        "label": carried.title or finding.said,
        "claim": carried.title or finding.said_here,
        "in_family": carried.title or (finding.named if finding.named and finding.claim == family else finding.said),
        "detail": carried.said or finding.gist,
        "count": finding.count or 1,
        "status": finding.tone,
        "url": url,
        "opens": carried.opens,
        "lists_its_kind": primary is not None and primary.name == ITS_KIND,
        "read_now": {key: value for key, value in asdict(finding.read_now).items() if value}
        if finding.read_now
        else None,
        # A finding's pages, a playbook that only looks into it among them, are reads: its presses are its steps.
        "actions": [],
        "subject": as_written(finding.subject_link) if finding.subject_link else None,
        "notice": finding.notice is not None,
        "held": finding.held,
        "instance": carried.instance,
        "asked": carried.asked,
        "under_way": carried.under_way.as_json() if carried.under_way else None,
        # Its step's own standing, else the work it waits on: the one mark its row draws.
        "standing": standing.as_json() if (standing := carried.standing or carried.under_way) else None,
        "asked_by": carried.asked_by,
        "says_its_work": carried.own_words,
        "until": iso(finding.until) or "",
        "family": family,
        "why": finding_why(finding, rule),
        "clears": finding.clears or (rule.clears if rule is not None else ""),
        "since": iso(finding.since) or "",
        "observed_at": iso(finding.observed_at) or "",
        "reads": finding.reads,
        "facts": [written_fact(*fact) for fact in finding.evidence],
        "read_capabilities": list(finding.read_capabilities),
        "consequences": [
            {
                **_queue_item(source_id, source, each, findings_url, work),
                "beneath": [written_fact(*fact) for fact in said_beneath(each, finding)],
            }
            for each in finding.consequences
        ],
        "beneath": [],
    }


def listed_item(item: QueueItem) -> ActionItem:
    """``item`` as a machine reads it, by list or at a glance: every command
    and address it acts on or points at, and whether it was dismissed,
    without what the page keeps for itself (the revision a person sets it
    aside at, the capabilities the queue was already filtered by, and the
    heading items are grouped under)."""

    return {
        "dismissed": item["aside"],
        "key": item["key"],
        "source_id": item["source_id"],
        "source": item["source"],
        "label": item["label"],
        "detail": item["detail"],
        "count": item["count"],
        "status": item["status"],
        "url": item["url"],
        "action": item["action"],
        "steps": item["steps"],
        "no_help_reason": item["no_help_reason"],
        "actions": item["actions"],
        "subject": item["subject"],
        "instance": item["instance"] or None,
        "notice": item["notice"],
        "since": item["since"],
        "doing": doing(item),
        "observed_at": item["observed_at"],
        "facts": item["facts"],
        "links": item["links"],
    }


class Upstreams(TypedDict):
    # Whether the last read of the contact form's store reached it.
    contacts: str


class Kpis(TypedDict):
    active_projects: int
    draft_content: int
    published_content: int
    unread_contacts: int
    # Money as its decimal text.
    expenses_total: str
    expenses_count: int
    deductible_total: str


class _Activity(TypedDict):
    recent_activity: list[AuditItem]
    # Each part this caller may not read, said, so withheld and empty read apart.
    unread: list[str]


class Glance(_Activity):
    """The snapshot but its queue, which each reader carries in its own shape."""

    upstreams: Upstreams
    year: int
    kpis: Kpis
    cards: list[dict[str, Any]]
    active_projects: list[dict[str, Any]]
    draft_content: list[dict[str, Any]]
    recent_published: list[dict[str, Any]]


class OperatingSnapshot(Glance):
    """What ``operating_snapshot`` answers."""

    priority: list[QueueItem]
    # Items, not the numbers they carry: each item shows its own.
    priority_count: int
    generated_at: str


def operating_snapshot(*, principal) -> OperatingSnapshot:
    """Return the one canonical KPI, work-queue, and activity projection.

    Recent activity is audit data, read only for a principal that may read
    the audit log. For any other, ``recent_activity`` is empty and ``unread``
    says it was withheld, so withheld and empty read differently; ``unread``
    is empty when nothing was left out.
    """
    with projection_scope():
        # When it was asked for, not when it was derived.
        # Its queue is offered to its reader, so it stands apart from what is kept.
        queue = readable_queue(principal)
        return {
            "generated_at": iso(timezone.now()),
            "priority": queue,
            "priority_count": len(queue),
            **_operating_snapshot(principal),
        }


def _snapshot_variant(principal) -> tuple[Any, ...]:
    """Who is reading, since the audit lines are theirs to see or not."""

    return (
        principal.actor,
        principal.interface,
        # Whose held requests its queue holds (``readable_queue``).
        principal.person_key,
        tuple(sorted(str(item) for item in principal.capabilities)),
        *composed_variant(),
    )


# The operating snapshot: the queue, the cards, each record domain's recent
# rows and the audit lines.
_SNAPSHOT_READS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            *READER_QUEUE_READS,
            *DASHBOARD_READS,
            "content.ContentItem_related_projects",
            "core.AuditLog",
        )
    )
)


@derivation("dashboard.snapshot", reads=_SNAPSHOT_READS, vary=_snapshot_variant)
def _operating_snapshot(principal) -> Glance:
    unread_contacts_count, contacts_status = inbox.unread()
    projects = project_figures.projects_reading()
    content = content_figures.content_reading()
    expenses = expense_figures.expenses_reading()

    return {
        "upstreams": {"contacts": contacts_status},
        "year": expenses["year"],
        # Every figure here is a section's own answer, asked once above. This
        # block names them for transport; it does not decide any of them.
        "kpis": {
            "active_projects": projects["active"],
            "draft_content": content["drafts"],
            "published_content": content["published"],
            "unread_contacts": unread_contacts_count,
            "expenses_total": str(expenses["total"]),
            "expenses_count": expenses["count"],
            "deductible_total": str(expenses["deductible"]),
        },
        # Every domain's headline reading, host and extension alike, already in
        # the order the nav presents them. Carried here so a delivery adapter
        # asks for the dashboard once rather than assembling it from two calls.
        "cards": list(domain_dashboard_cards(principal)),
        "active_projects": project_figures.recent_active_projects(),
        "draft_content": content_figures.drafts(),
        "recent_published": content_figures.recently_published(),
        **_activity(principal),
    }


# A part an answer leaves out is said in its ``unread``, as the path reads say it.
WITHHELD_ACTIVITY = "not read: recent_activity, because this caller may not read the audit log"


def _activity(principal) -> _Activity:
    if principal.permits(Capability.READ_AUDIT_LOG):
        events = list_resource("audit", {"events": True, "limit": 8}, principal=principal)["items"]
        return {"recent_activity": cast("list[AuditItem]", events), "unread": []}
    return {"recent_activity": [], "unread": [WITHHELD_ACTIVITY]}
