"""Canonical operating snapshot for HQ delivery adapters.

Assembly only. Every figure, row and queue entry below is a section's own
answer, asked once and named here for transport: this module imports no
model and decides no number.
"""

from collections.abc import Callable, Iterable, Mapping
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, TypedDict, cast

from django.utils import timezone

from hq.domains.contacts import inbox
from hq.domains.content import dashboard as content_figures
from hq.domains.expenses import dashboard as expense_figures
from hq.domains.projects import dashboard as project_figures

from .attention import APPROVALS, devices_awaiting, raising_section, readable_by, standings, standings_of
from .derivations import derivation
from .derived_inputs import DASHBOARD_READS, MARK_READS, QUEUE_READS, READER_QUEUE_READS, composed_variant
from .describe import Describe
from .domains import (
    all_domains,
    domain_attention_items,
    domain_dashboard_cards,
    domain_dashboard_sections,
    provided,
    reader_variant,
)
from .findings.derived import finding_key, raised_findings
from .findings.model import Finding, written_fact
from .findings.told import Kept, Told, kept, raised_rows, told_to
from .plugins import DashboardCard, DashboardPlace, card_figures, source_overview
from .projection import iso, projection_scope
from .security import Capability, Principal
lazy from .action_items import AUDIT_LABEL, count_waiting, item_key, with_aside_state
lazy from .instances import Stands, instances, stands
lazy from .pages import reads_page
lazy from .resources import list_resource
lazy from .tables import Fact
lazy from .ui import DomainOverview

if TYPE_CHECKING:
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
def work_queue() -> list[Kept]:
    """The composed queue, flattened for transport, derived once per change.

    Derived from ``domain_attention_items`` rather than assembled here: the
    domains own what needs doing, and this is only the shape it travels in.
    The host's part and each extension's are derived on their own, so
    a change to one composes the rest from what is stored.
    """

    entries = domain_attention_items()
    queued = {finding_key(entry["finding"]): stands(entry["finding"], queued=True) for entry in entries}
    return gathered_rows(entries, standings() | queued)


def _reader(principal: Principal) -> tuple[Any, ...]:
    # Who, as well as what they may read: a credential reads only its own person's held requests,
    # and a held request is never offered to its asker.
    return (principal.actor, principal.interface, principal.person_key, *reader_variant(principal))


def readable_queue(principal: Principal, *, only: Callable[[Kept], bool] | None = None) -> list[Told]:
    """The queue as ``principal`` reads it (``_told``), each row as it stands
    for them (``offered_rows``), the one way each door reads it; with
    ``only``, the rows it keeps, the rest never asked about."""

    return offered_rows(filter(only, _told(principal)) if only else _told(principal), principal)


@derivation("attention.readable", reads=READER_QUEUE_READS, vary=_reader)
def _told(principal: Principal) -> list[Kept]:
    """The composed queue ``principal`` may read (``attention.readable_by``),
    with each device waiting for their approval
    (``attention.devices_awaiting``), derived once per change, which no row's
    presses are part of."""

    devices = finding_rows(APPROVALS, _section_label(APPROVALS), devices_awaiting(principal), {})
    return [*readable_by(principal, work_queue()), *devices]


def offered_rows(rows: Iterable[Kept], reader: Principal) -> list[Told]:
    """``rows`` as ``reader`` stands with each: whether they dismissed it
    (``action_items.with_aside_state``) and what they are offered to do about
    it (``findings.told.told_to``). The one way a kept row becomes one a page
    draws or a machine reads."""

    return [told_to(row, reader) for row in with_aside_state(rows, reader)]


@derivation("attention.going", reads=QUEUE_READS)
def going() -> tuple[str, ...]:
    """Each workflow instance a person set going whose row stands, by name
    (``instances.instances``), derived once per change."""

    return tuple(sorted(instances()))


@derivation("attention.count", reads=(*READER_QUEUE_READS, *MARK_READS), vary=_reader)
def waiting(principal: Principal) -> int:
    """How many items wait on one person: the queue as they may read it, less what they set aside."""

    return count_waiting(with_aside_state(_told(principal), principal))


def finding_rows(
    source_id: str, source: str, findings: Iterable[Finding], work: Mapping[str, Stands]
) -> tuple[Kept, ...]:
    """``findings`` as the queue's rows under ``source`` (``findings.told.kept``)."""

    return tuple(kept(finding, source_id, source, work) for finding in findings)


def estate_rows(findings: Iterable[Finding], reader: Principal) -> list[Told]:
    """The estate's ``findings`` as ``reader``'s rows of the queue, so a row
    drawn anywhere is the queue's own item, by the same key; one they set
    aside keeps what follows from it, which only the queue lets go."""

    rows = _estate_rows(findings)
    asked = {row["key"] for row in rows}
    return [row for row in offered_rows(rows, reader) if row["key"] in asked]


def _estate_rows(findings: Iterable[Finding]) -> list[Kept]:
    """Each of ``findings`` as its row, one the queue holds back saying why (``Stands.held_back``)."""

    raised = tuple(findings)
    work = standings_of(raised)
    rows = raised_rows(raised, work)
    for row in rows:
        if why := work[finding_key(row["finding"])].held_back:
            row["evidence"].append(written_fact(AUDIT_LABEL, why))
    return rows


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
        found |= {row["key"]: row for row in readable_by(reader, _estate_rows(named))}
    return found


def _section_label(section: str) -> str:
    return next(domain.label for domain in all_domains() if domain.id == section)


def gathered_rows(entries: Iterable[Mapping[str, Any]], work: Mapping[str, Stands]) -> list[Kept]:
    """Entries the queue gathered (``plugins.gather_attention``), each its
    finding as ``finding_rows`` words it, in the order gathered."""

    return [
        row for entry in entries for row in finding_rows(entry["source_id"], entry["source"], (entry["finding"],), work)
    ]


class Upstreams(TypedDict):
    """How the sources outside HQ that the figures come from last answered."""

    contacts: Annotated[
        str,
        Describe(
            "The contact form's store: `ok` where the last read reached it, `unavailable` where it did not, "
            "`unknown` before the first."
        ),
    ]


class Kpis(TypedDict):
    """HQ's headline figures."""

    active_projects: Annotated[int, Describe("How many projects are active.")]
    draft_content: Annotated[int, Describe("How many pieces of content are drafts.")]
    published_content: Annotated[int, Describe("How many pieces of content are published.")]
    unread_contacts: Annotated[int, Describe("How many contact messages are unread, as last read.")]
    expenses_total: Annotated[str, Describe("What the fiscal year's expenses to date cost, as decimal text.")]
    expenses_count: Annotated[int, Describe("How many expenses the fiscal year holds to date.")]
    deductible_total: Annotated[
        str, Describe("What of the fiscal year's expenses to date is estimated deductible, as decimal text.")
    ]


class _Activity(TypedDict):
    recent_activity: list[AuditItem]
    # Each part this caller may not read, said, so withheld and empty read apart.
    unread: list[str]


class Glance(_Activity):
    """The snapshot but its queue, which each reader carries in its own shape."""

    upstreams: Upstreams
    year: int
    kpis: Kpis
    cards: list[DashboardCard]
    active_projects: list[dict[str, Any]]
    draft_content: list[dict[str, Any]]
    recent_published: list[dict[str, Any]]


class OperatingSnapshot(Glance):
    """What ``operating_snapshot`` answers."""

    priority: list[Told]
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
    unread_contacts_count, contacts_status = inbox.unread(principal)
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
WITHHELD_CONTACTS = "not read: unread_contacts, because this caller may not read the contact inbox"


def _activity(principal) -> _Activity:
    contacts = [] if reads_page(principal, inbox.PAGE) else [WITHHELD_CONTACTS]
    if principal.permits(Capability.READ_AUDIT_LOG):
        events = list_resource("audit", {"events": True, "limit": 8}, principal=principal)["items"]
        return {"recent_activity": cast("list[AuditItem]", events), "unread": contacts}
    return {"recent_activity": [], "unread": [WITHHELD_ACTIVITY, *contacts]}
