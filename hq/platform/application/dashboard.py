"""Canonical operating snapshot for HQ delivery adapters.

Assembly only. Every figure, row and queue entry below is a section's own
answer, asked once and named here for transport: this module imports no
model and decides no number.
"""

from collections.abc import Iterable, Mapping
from dataclasses import asdict
from functools import partial
from typing import TYPE_CHECKING, Any, TypedDict, cast

from django.utils import timezone

from hq.domains.contacts import inbox
from hq.domains.content import dashboard as content_figures
from hq.domains.expenses import dashboard as expense_figures
from hq.domains.projects import dashboard as project_figures
from hq.platform.application.url_query import with_query

from .attention import APPROVALS, devices_awaiting, finding_why, held_back, raising_section, readable_by
from .derivations import derivation
from .derived_inputs import DASHBOARD_READS, QUEUE_READS, READER_QUEUE_READS, composed_variant
from .domains import (
    all_domains,
    domain_attention_items,
    domain_dashboard_cards,
    domain_dashboard_sections,
    provided,
    reader_variant,
)
from .findings.derived import finding_key
from .findings.fold import said_beneath
from .findings.model import ITS_KIND, Finding, FindingEvidence, written_fact
from .findings.rules import rule_for
from .findings.steps import WrittenStep
from .json_schemas import as_written
from .plugins import DashboardPlace, source_overview
from .projection import iso, projection_scope
from .security import Capability, Principal, person_of
from .workflows import WrittenAction
lazy from .action_items import AUDIT_LABEL, item_key, item_revision, waiting_count, with_aside_state
lazy from .answers.estate import ActionItem
lazy from .decisions import doing
lazy from .instances import Evidence, evidence_of, instances, pages_of
lazy from .resources import list_resource
lazy from .routes import reverse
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
    compact = []
    for section in domain_dashboard_sections(principal):
        domain = domains[section["id"]]
        overview = _overview(domain, principal) if len(section["cards"]) > 1 else None
        if not _holds_a_card(section["cards"], overview):
            compact.extend(section["cards"])
            continue
        placed[domain.integration.dashboard_place].append({**section, "overview": overview})
    return {"highlights": placed[DashboardPlace.TOP], "below": placed[DashboardPlace.BOTTOM], "compact": compact}


# A highlight card pairs with the one beside it. Fewer figures than this leave
# it a line beside that card's rows, so they read in the strip instead.
CARD_FIGURES = 3


def _overview(domain, principal: Principal) -> DomainOverview | None:
    provider = domain.integration.overview
    return source_overview(domain.id, partial(provided, provider, principal)) if provider else None


def _holds_a_card(cards, overview: DomainOverview | None) -> bool:
    """Whether a section fills a card of its own: a chart to lead with, or
    figures enough to stand level with the card beside it."""

    if overview is not None and overview.charts:
        return True
    figures = overview.kpis if overview is not None and overview.kpis else cards
    return len(figures) >= CARD_FIGURES


@derivation("attention.work", reads=QUEUE_READS, vary=composed_variant)
def work_queue() -> list[QueueItem]:
    """The composed queue, flattened for transport, derived once per change.

    Derived from ``domain_attention_items`` rather than assembled here: the
    domains own what needs doing, and this is only the shape it travels in.
    ``url`` rides along so no consumer needs a table to turn an entry back into
    a link. The host's part and each extension's are derived on their own, so
    a change to one composes the rest from what is stored.
    """

    entries = domain_attention_items()
    return gathered_rows(entries, evidence_of(entry["finding"] for entry in entries))


@derivation("attention.pages", reads=QUEUE_READS, vary=composed_variant)
def queue_pages() -> dict[str, Evidence]:
    """The workflow's page of each finding on the queue (``pages_of``), derived once per change."""

    return pages_of(entry["finding"] for entry in domain_attention_items())


def _reader(principal: Principal) -> tuple[Any, ...]:
    # Who, as well as what they may read: a credential reads only its own person's held requests,
    # and a held request is never offered to its asker.
    return (principal.actor, principal.interface, principal.person_key, *reader_variant(principal))


@derivation("attention.readable", reads=READER_QUEUE_READS, vary=_reader)
def readable_queue(principal: Principal) -> list[QueueItem]:
    """The composed queue as ``principal`` may read it (``attention.readable_by``),
    with each device waiting for their approval (``attention.devices_awaiting``),
    derived once per change, the one way each door reads it."""

    devices = finding_rows(APPROVALS, _section_label(APPROVALS), devices_awaiting(principal), {})
    return [*readable_by(principal, work_queue()), *devices]


@derivation("attention.going", reads=QUEUE_READS)
def going() -> tuple[str, ...]:
    """Each workflow instance a person set going whose row stands, by name
    (``instances.instances``), derived once per change."""

    return tuple(sorted(instances()))


def _count_variant(principal: Principal, user_pk: int) -> tuple[Any, ...]:
    return (user_pk, *_reader(principal))


@derivation("attention.count", reads=(*READER_QUEUE_READS, "core.ActionItemRead"), vary=_count_variant)
def waiting(principal: Principal, user_pk: int) -> int:
    """How many items wait on one person: the queue as they may read it, less what they set aside."""

    return waiting_count(readable_queue(principal), user_pk)


class QueueItem(TypedDict):
    """One action item as the queue partial and the machine doors carry it:
    a ``Finding`` as ``finding_rows`` words it."""

    key: str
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
    # The page of the workflow it is the row of, which its title opens (``Evidence.opens``), or "".
    opens: str
    action: str
    # Its lead is the list of every record of its subject's kind (``findings.model.opens_its_kind``).
    lists_its_kind: bool
    steps: list[WrittenStep]
    no_help_reason: str
    # What to read again so its check runs on fresh data, as the read's
    # payload (``Finding.read_now``); null where none is asked.
    read_now: dict[str, tuple[str, ...] | bool] | None
    actions: list[WrittenAction]
    subject: WrittenAction | None
    notice: bool
    # A request a person decides, never set aside (``Finding.held``).
    held: bool
    # The workflow instance it is the row of, as ``<workflow>:<key>``, or ""
    # (``instances.evidence``); and the held request it is decided on, by id,
    # or "", whose decisions its reader is offered (``attention.readable_by``).
    instance: str
    asked: str
    # How the work HQ does on it now stands, so its row says it and asks
    # again (``Finding.under_way``); null while none is under way.
    under_way: StandingAnswer | None
    # How the step it stands at stands, the mark its row draws on its line;
    # null where it stands at none.
    standing: StandingAnswer | None
    # Who asked for the work or the request it is the row of (``Finding.asked_by``), or "".
    asked_by: str
    # Its claim and detail are that work's own words (``Finding.says_its_work``).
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
    links: list[WrittenAction]
    read_capabilities: list[str]
    # The rows of what follows from it (``Finding.consequences``), so a reader
    # who may not read it is told those it may (``attention.readable_by``).
    consequences: list[QueueItem]
    # The lines its cause's row says of it (``said_beneath``); empty unless
    # it follows from one.
    beneath: list[FindingEvidence]


def finding_rows(
    source_id: str, source: str, findings: Iterable[Finding], work: Mapping[str, Evidence]
) -> tuple[QueueItem, ...]:
    """``findings`` as the queue's rows: how a page draws what is wrong with
    the thing it is about, wherever it is drawn. ``work`` is what each
    carries of the workflow it is the row of, by its key, as the caller read
    it (``instances.pages_of``): drawing a row reads nothing.

    A rule's finding is said in its rule's words where it says nothing of its
    own; one no rule raises (a held request) says its own ``family``, ``why``
    and ``clears``."""

    url = reverse("control_plane:findings")
    return tuple(_queue_item(source_id, source, finding, url, work) for finding in findings)


def estate_rows(findings: Iterable[Finding]) -> tuple[QueueItem, ...]:
    """The estate's ``findings`` as the queue's rows, each under the section
    that raises it (``attention.raising_section``), so a row drawn anywhere is the
    queue's own item, by the same key; one the queue holds back says why
    (``attention.held_back``)."""

    raised = tuple(findings)
    work = pages_of(raised)
    return tuple(_estate_row(finding, work) for finding in raised)


def _estate_row(finding: Finding, work: Mapping[str, Evidence]) -> QueueItem:
    section = raising_section(finding)
    row = finding_rows(section, _section_label(section), (finding,), work)[0]
    if why := held_back(finding):
        row["facts"] = [*row["facts"], written_fact(AUDIT_LABEL, why)]
    return row


def _section_label(section: str) -> str:
    return next(domain.label for domain in all_domains() if domain.id == section)


def gathered_rows(entries: Iterable[Mapping[str, Any]], work: Mapping[str, Evidence]) -> list[QueueItem]:
    """Entries the queue gathered (``plugins.gather_attention``), each its
    finding as ``finding_rows`` words it, in the order gathered."""

    return [
        row for entry in entries for row in finding_rows(entry["source_id"], entry["source"], (entry["finding"],), work)
    ]


def _queue_item(
    source_id: str, source: str, finding: Finding, findings_url: str, work: Mapping[str, Evidence]
) -> QueueItem:
    """``finding`` as a row, with what ``work`` holds of its workflow instance."""

    carried = work.get(finding_key(finding), Evidence())
    rule = rule_for(finding.rule)
    primary = carried.lead or finding.primary
    # A finding of a page's own (an unmet check, a step a request contradicts) has no rule the findings page lists.
    url = primary.url if primary else with_query(findings_url, {"rule": finding.rule}) if rule else ""
    # What it leads with: the page it opens, else the first command HQ runs
    # for it now; a step a person takes elsewhere is said among its steps,
    # never as the words of a link to somewhere it is not done.
    lead = primary or next((press for press in finding.presses if not press.refusal), None)
    action = lead.label if lead else ""
    # A rule's findings are one kind of matter, named as the rule names itself.
    family = rule.title if rule is not None else finding.family
    return {
        "key": item_key(source_id, finding_key(finding)),
        "revision": item_revision(finding),
        "source_id": source_id,
        "source": source,
        "label": carried.title or finding.said,
        "claim": carried.title or finding.said_here,
        "in_family": carried.title or (finding.named if finding.named and finding.claim == family else finding.said),
        "detail": carried.said or finding.gist,
        "count": finding.count or 1,
        "status": finding.tone,
        "action": action,
        "url": url,
        "opens": carried.opens,
        "lists_its_kind": primary is not None and primary.name == ITS_KIND,
        "steps": [as_written(step) for step in finding.steps],
        "no_help_reason": finding.no_help_reason,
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
        "under_way": under_way.as_json() if (under_way := finding.under_way or carried.under_way) else None,
        # Its step's own standing, else the work it waits on: the one mark its row draws.
        "standing": standing.as_json() if (standing := carried.standing or finding.standing or under_way) else None,
        "asked_by": carried.asked_by or finding.asked_by,
        "says_its_work": finding.says_its_work or bool(carried.said),
        "until": iso(finding.until) or "",
        "family": family,
        "why": finding_why(finding, rule),
        "clears": finding.clears or (rule.clears if rule is not None else ""),
        "since": iso(finding.since) or "",
        "observed_at": iso(finding.observed_at) or "",
        "reads": finding.reads,
        "facts": [written_fact(*fact) for fact in finding.evidence],
        # A title that opens its subject's page leaves that page's links to it.
        "links": [as_written(link) for link in (finding.own_pages if finding.subject_link else finding.pages)],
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


class MarkedItem(QueueItem):
    """A queue item with whether the person reading it dismissed it."""

    aside: bool


def marked(items: Iterable[QueueItem], principal: Principal) -> list[MarkedItem]:
    """``items`` as ``principal``'s person stands with them, each saying
    whether they dismissed it, so a machine read says what the page says."""

    return cast("list[MarkedItem]", with_aside_state(list(items), person_of(principal)))


def listed_item(item: MarkedItem) -> ActionItem:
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
    priority_count: int
    active_projects: list[dict[str, Any]]
    draft_content: list[dict[str, Any]]
    recent_published: list[dict[str, Any]]


class _Snapshot(Glance):
    priority: list[QueueItem]


class OperatingSnapshot(_Snapshot):
    """What ``operating_snapshot`` answers."""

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
        return {"generated_at": iso(timezone.now()), **_operating_snapshot(principal)}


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
def _operating_snapshot(principal) -> _Snapshot:
    unread_contacts_count, contacts_status = inbox.unread()
    projects = project_figures.projects_reading()
    content = content_figures.content_reading()
    expenses = expense_figures.expenses_reading()
    priority = readable_queue(principal)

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
        "priority": priority,
        # Items, not the numbers they carry: each item shows its own.
        "priority_count": len(priority),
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
