"""Canonical operating snapshot for HQ delivery adapters.

Assembly only. Every figure, row and notification below is a section's own
answer, asked once and named here for transport: this module imports no
model and decides no number.
"""

from collections.abc import Callable, Iterable, Iterator, Mapping
from functools import partial
from typing import TYPE_CHECKING, Any, TypedDict, cast

from django.utils import timezone

from .derivations import derivation, last_kept
from .derived_inputs import DASHBOARD_READS, MARK_READS, NOTIFICATION_READS, READER_NOTIFICATION_READS, composed_variant
from .domains import (
    all_domains,
    domain_dashboard_cards,
    domain_dashboard_sections,
    domain_notifications,
    provided,
    reader_variant,
)
from .findings.derived import finding_key, raised_findings
from .findings.model import Finding, written_fact
from .findings.told import Kept, Told, kept, raised_rows, told_to
from .notification_sources import APPROVALS, devices_awaiting, raising_section, readable_by, standings, standings_of
from .plugins import DashboardCard, DashboardPlace, card_figures, source_overview
from .projection import iso, projection_scope
from .security import Capability, Principal
lazy from .instances import Stands, instances, stands
lazy from .notifications import AUDIT_LABEL, count_waiting, item_key, with_dismissals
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


@derivation("notifications.work", reads=NOTIFICATION_READS, vary=composed_variant)
def composed_notifications() -> list[Kept]:
    """The composed notifications, flattened for transport, derived once per change.

    Derived from ``domain_notifications`` rather than assembled here: the
    domains own what needs doing, and this is only the shape it travels in.
    The host's part and each extension's are derived on their own, so
    a change to one composes the rest from what is stored.
    """

    entries = domain_notifications()
    queued = {finding_key(entry["finding"]): stands(entry["finding"], queued=True) for entry in entries}
    return gathered_rows(entries, standings() | queued)


def _reader(principal: Principal) -> tuple[Any, ...]:
    # Who, as well as what they may read: a credential reads only its own person's held requests,
    # and a held request is never offered to its asker.
    return (principal.actor, principal.interface, principal.person_key, *reader_variant(principal))


def readable_notifications(principal: Principal, *, only: Callable[[Kept], bool] | None = None) -> list[Told]:
    """Notifications as ``principal`` reads it (``_told``), each row as it stands
    for them (``offered_rows``), the one way each door reads it; with
    ``only``, the rows it keeps, the rest never asked about."""

    return offered_rows(filter(only, _told(principal)) if only else _told(principal), principal)


@derivation("notifications.readable", reads=READER_NOTIFICATION_READS, vary=_reader)
def _told(principal: Principal) -> list[Kept]:
    """The composed notifications ``principal`` may read (``notification_sources.readable_by``),
    with each device waiting for their approval
    (``notification_sources.devices_awaiting``), derived once per change, which no row's
    presses are part of."""

    devices = finding_rows(APPROVALS, _section_label(APPROVALS), devices_awaiting(principal), {})
    return [*readable_by(principal, composed_notifications()), *devices]


def titles(principal: Principal) -> dict[str, str]:
    """The title of each notification ``principal`` was last told, dismissed or
    not, and of each finding one says or that follows from it, by its key."""

    def each(rows: Iterable[Kept]) -> Iterator[tuple[str, str]]:
        for row in rows:
            yield from each(row["consequences"])
            yield row["key"], row["title"]

    return dict(each(last_kept(_told, principal) or ()))


def offered_rows(rows: Iterable[Kept], reader: Principal) -> list[Told]:
    """``rows`` as ``reader`` stands with each: whether they dismissed it
    (``notifications.with_dismissals``) and what they are offered to do about
    it (``findings.told.told_to``). The one way a kept row becomes one a page
    draws or a machine reads."""

    return [told_to(row, reader) for row in with_dismissals(rows, reader)]


@derivation("notifications.going", reads=NOTIFICATION_READS)
def going() -> tuple[str, ...]:
    """Each workflow instance a person set going whose row stands, by name
    (``instances.instances``), derived once per change."""

    return tuple(sorted(instances()))


@derivation("notifications.count", reads=(*READER_NOTIFICATION_READS, *MARK_READS), vary=_reader)
def waiting(principal: Principal) -> int:
    """How many items wait on one person: Notifications as they may read it, less what they dismissed."""

    return count_waiting(with_dismissals(_told(principal), principal))


def finding_rows(
    source_id: str, source: str, findings: Iterable[Finding], work: Mapping[str, Stands]
) -> tuple[Kept, ...]:
    """``findings`` as notification rows under ``source`` (``findings.told.kept``)."""

    return tuple(kept(finding, source_id, source, work) for finding in findings)


def estate_rows(findings: Iterable[Finding], reader: Principal) -> list[Told]:
    """The estate's ``findings`` as ``reader``'s rows of Notifications, so a row
    drawn anywhere is the notification itself, by the same key; one they
    dismissed keeps what follows from it, which only Notifications lets go."""

    rows = _estate_rows(findings)
    asked = {row["key"] for row in rows}
    return [row for row in offered_rows(rows, reader) if row["key"] in asked]


def _estate_rows(findings: Iterable[Finding]) -> list[Kept]:
    """Each of ``findings`` as its row, one Notifications holds back saying why (``Stands.held_back``)."""

    raised = tuple(findings)
    work = standings_of(raised)
    rows = raised_rows(raised, work)
    for row in rows:
        if why := work[finding_key(row["finding"])].held_back:
            row["evidence"].append(written_fact(AUDIT_LABEL, why))
    return rows


def rows_by_key(keys: Iterable[str], reader: Principal) -> dict[str, Mapping[str, Any]]:
    """The rows ``keys`` name that ``reader`` may be told of, by key: those of
    their notifications, what follows from one of them too, then those of the estate's
    findings, one Notifications holds back among them. A row a page words for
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
    """Entries Notifications gathered (``plugins.gather_notifications``), each its
    finding as ``finding_rows`` words it, in the order gathered."""

    return [
        row for entry in entries for row in finding_rows(entry["source_id"], entry["source"], (entry["finding"],), work)
    ]


class _Activity(TypedDict):
    recent_activity: list[AuditItem]
    # Each part this caller may not read, said, so withheld and empty read apart.
    unread: list[str]


class Glance(_Activity):
    """The snapshot but its notifications, which each reader carries in its own shape."""

    cards: list[DashboardCard]


class OperatingSnapshot(Glance):
    """What ``operating_snapshot`` answers."""

    notifications: list[Told]
    generated_at: str


def operating_snapshot(*, principal) -> OperatingSnapshot:
    """Return the one canonical card, notification and activity projection.

    Recent activity is audit data, read only for a principal that may read
    the audit log. For any other, ``recent_activity`` is empty and ``unread``
    says it was withheld, so withheld and empty read differently; ``unread``
    is empty when nothing was left out.
    """
    with projection_scope():
        # When it was asked for, not when it was derived.
        # Its notified is offered to its reader, so it stands apart from what is kept.
        notified = readable_notifications(principal)
        return {
            "generated_at": iso(timezone.now()),
            "notifications": notified,
            **_operating_snapshot(principal),
        }


def _snapshot_variant(principal) -> tuple[Any, ...]:
    """Who is reading, since the audit lines are theirs to see or not."""

    return (
        principal.actor,
        principal.interface,
        # Whose held requests its notifications holds (``readable_notifications``).
        principal.person_key,
        tuple(sorted(str(item) for item in principal.capabilities)),
        *composed_variant(),
    )


# The operating snapshot: Notifications, the cards and the audit lines.
_SNAPSHOT_READS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            *READER_NOTIFICATION_READS,
            *DASHBOARD_READS,
            "core.AuditLog",
        )
    )
)


@derivation("dashboard.snapshot", reads=_SNAPSHOT_READS, vary=_snapshot_variant)
def _operating_snapshot(principal) -> Glance:
    return {
        # Every domain's headline reading, host and extension alike, already in
        # the order the nav presents them. Carried here so a delivery adapter
        # asks for the dashboard once rather than assembling it from two calls.
        "cards": list(domain_dashboard_cards(principal)),
        **_activity(principal),
    }


# A part an answer leaves out is said in its ``unread``, as the path reads say it.
WITHHELD_ACTIVITY = "recent_activity not read: this caller may not read the audit log"


def _activity(principal) -> _Activity:
    if principal.permits(Capability.READ_AUDIT_LOG):
        events = list_resource("audit", {"events": True, "limit": 8}, principal=principal)["items"]
        return {"recent_activity": cast("list[AuditItem]", events), "unread": []}
    return {"recent_activity": [], "unread": [WITHHELD_ACTIVITY]}
