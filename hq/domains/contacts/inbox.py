"""The contact inbox, as the controller last read it.

Every function here reads what is stored, so no page waits on D1, which HQ
holds no credential for: the controller reads and changes the table (The
controller, in Architecture). A change it has not applied yet is laid over
what it read (``_laid_over``).
"""

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from django.conf import settings

from hq.domains.control_plane.models import Applied, ManagedResource
from hq.domains.control_plane.observations.cloudflare import CONTACT_SUBMISSION_KIND, ContactSubmissionRecord
from hq.domains.control_plane.provider_adapters.cloudflare import CONTACT_INBOX_KIND
from hq.platform.application.conditions import DEGRADED, holding
from hq.platform.application.moments import moment, when
from hq.platform.application.private_fields import stand_ins
from hq.platform.application.projection import projected
from hq.platform.application.tables import Cell, Said
from hq.platform.application.tone import Tally
from hq.platform.core.demo_mode import stored_values
lazy from hq.platform.application.command_center import DiscoveryItem
lazy from hq.platform.application.entity_links import entity_link
lazy from hq.platform.application.facts import loaded, stored_snapshot
lazy from hq.platform.application.pages import reads_page
lazy from hq.platform.application.references import Kind

if TYPE_CHECKING:
    from hq.domains.control_plane.provider_inventory import ProviderInventory
    from hq.platform.application.security import Principal

READING = CONTACT_SUBMISSION_KIND
DECLARATION = CONTACT_INBOX_KIND
DECLARATION_KEY = "contact-inbox"
# The page the messages are read on.
PAGE = "contacts:list"
RECENT_LIMIT = 4
PREVIEW_LENGTH = 160
# The fields a review changes, beside the status.
REVIEWED = ("status", "assigned_to", "admin_notes")

NOT_READ = "not_read"
OK = "ok"
UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class Database:
    connection_ref: str
    account_id: str
    database_id: str
    name: str = field(default="", compare=False)


@dataclass(frozen=True, slots=True)
class Inbox:
    # NOT_READ: no reading yet. OK: read. UNAVAILABLE: the last read failed,
    # or the reading names databases HQ cannot choose between.
    state: str
    rows: tuple[dict[str, Any], ...] = ()
    problem: str = ""
    observed_at: datetime | None = None
    database: Database | None = None
    # The ids the reading holds, before HQ's changes are laid over.
    held: frozenset[int] = frozenset()
    # Changes waiting for the controller, and why it last refused them.
    waiting: int = 0
    refused: str = ""
    counts: Tally = field(default_factory=Tally)


def _stored() -> ProviderInventory | None:
    stored = stored_snapshot(READING)
    return stored if stored is not None and stored.connected else None


@projected
def declaration() -> ManagedResource | None:
    # Its own row: the contact pages read no other declaration, so the read
    # of them all would cost them more than this one.
    return ManagedResource.objects.filter(kind=DECLARATION, key=DECLARATION_KEY).first()


def _database_of(record: dict[str, Any]) -> Database:
    return Database(
        str(record.get("connection_ref", "")),
        str(record.get("account_id", "")),
        str(record.get("database_id", "")),
        str(record.get("database", "")),
    )


def choose_database(records: list[dict[str, Any]]) -> tuple[Database | None, str]:
    """The database the inbox is, from the databases the reading found the table in.

    The only one, or the one ``CLOUDFLARE_D1_DATABASE_NAME`` names. More than
    one is a problem to state, never a choice to make.
    """

    named = settings.CLOUDFLARE_D1_DATABASE_NAME.strip()
    found = {_database_of(record) for record in records}
    if named and found:
        found = {database for database in found if database.name == named}
        if not found:
            return None, f"No database named {named!r} holds contact messages."
    if len(found) > 1:
        names = ", ".join(sorted(database.name for database in found))
        return None, f"Several databases hold contact messages ({names}). Set CLOUDFLARE_D1_DATABASE_NAME."
    return next(iter(found), None), ""


def _differs(row: dict[str, Any], review: dict[str, Any]) -> bool:
    return any(str(row.get(name) or "") != str(review.get(name) or "") for name in REVIEWED)


def _pending(row: dict[str, Any] | None, review: dict[str, Any] | None) -> bool:
    """Whether the reading still holds a row the review differs from."""

    return row is not None and review is not None and _differs(row, review)


def _laid_over(rows: list[dict[str, Any]], spec: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows as HQ has asked for them: a deletion hides its row at once, and
    a review the reading does not show yet replaces the reviewed fields and
    marks the row pending, so a page shows what was asked for and a client
    that it is not done."""

    reviews = {int(review["id"]): review for review in spec.get("reviews") or ()}
    deleted = {int(identifier) for identifier in spec.get("deletions") or ()}
    shown = []
    for row in rows:
        identifier = int(row["id"])
        if identifier in deleted:
            continue
        review = reviews.get(identifier)
        waiting = _pending(row, review)
        reviewed = (
            {**row, **{name: review.get(name, "") for name in REVIEWED}} if waiting and review is not None else row
        )
        shown.append(
            {
                **reviewed,
                "url": entity_link(Kind.MESSAGE, str(identifier)).url,
                "pending": waiting,
            }
        )
    return shown


def _as_shown(row: dict[str, Any]) -> dict[str, Any]:
    """A row as this reader sees it, with the start of its message."""

    row = {**row, **stand_ins(ContactSubmissionRecord, row)}
    return {**row, "message_preview": str(row.get("message", ""))[:PREVIEW_LENGTH]}


def _waiting(rows: list[dict[str, Any]], spec: dict[str, Any]) -> int:
    by_id = {int(row["id"]): row for row in rows}
    reviews = sum(_pending(by_id.get(int(review["id"])), review) for review in spec.get("reviews") or ())
    deletions = sum(int(identifier) in by_id for identifier in spec.get("deletions") or ())
    return reviews + deletions


def _refusal(resource: ManagedResource | None) -> str:
    if resource is None or resource.applied is not Applied.BEHIND:
        return ""
    return next((str(item.get("message", "")) for item in holding(resource.conditions, DEGRADED)), "")


@projected
def current() -> Inbox:
    """The inbox whole, for its own page and commands: its rows newest first,
    with HQ's changes laid over. Anywhere else is told of it through ``_told``.

    Read once per projection: the header count, the dashboard card and the
    queue all ask, and must not disagree.
    """

    # Whether a change still waits is told by what is stored.
    with stored_values():
        held = _held()
    return replace(held, rows=tuple(map(_as_shown, held.rows)))


def _held() -> Inbox:
    stored = _stored()
    if stored is None:
        return Inbox(NOT_READ)
    # What a row says, however its read put it: a held change is measured by it.
    records = [
        row.model_dump(mode="json", exclude_defaults=True) for row in loaded(stored, ContactSubmissionRecord) if row.id
    ]
    database, problem = choose_database(records)
    if problem:
        return Inbox(UNAVAILABLE, problem=problem, observed_at=stored.observed_at)
    own = [record for record in records if _database_of(record) == database]
    resource = declaration()
    spec = resource.spec if resource is not None and _database_of(resource.spec) == database else {}
    rows = _laid_over(own, spec)
    return Inbox(
        OK if stored.reachable else UNAVAILABLE,
        rows=tuple(rows),
        problem="" if stored.reachable else stored.error,
        observed_at=stored.observed_at,
        database=database,
        held=frozenset(int(record["id"]) for record in own),
        waiting=_waiting(own, spec),
        refused=_refusal(resource) if spec else "",
        counts=Tally(str(row.get("status", "")) for row in rows),
    )


def _told(reader: Principal) -> Inbox:
    """The inbox as ``reader`` may be told of it: one never read, for whoever its own page refuses."""

    return current() if reads_page(reader, PAGE) else Inbox(NOT_READ)


def unread(reader: Principal) -> tuple[int, str]:
    """The unread count and whether the last read reached D1. No network."""

    inbox = _told(reader)
    if inbox.state == NOT_READ:
        return 0, "unknown"
    return inbox.counts.get("unread", 0), "ok" if inbox.state == OK else "unavailable"


def line(row: dict[str, Any]) -> tuple[Said, ...]:
    """A message on one line of a short list of them: who sent it, how it stands, and its day."""

    sender = entity_link(Kind.MESSAGE, str(row["id"]), label=row.get("name", ""))
    return Cell.of(sender).beside(row.get("status", "")), moment(row.get("created_at"))


def option(row: dict[str, Any]) -> DiscoveryItem:
    """A message as the search box offers it, by who sent it."""

    sender = entity_link(Kind.MESSAGE, str(row["id"]), label=row.get("name", ""))
    at = moment(row.get("created_at"))
    return DiscoveryItem(
        "message", sender.label, sender.label, "", sender.url, when(at) if at else "", (row.get("status", ""),)
    )


def recent(reader: Principal) -> list[dict[str, Any]]:
    """The newest messages, as last read. No network."""

    return list(_told(reader).rows[:RECENT_LIMIT])


def search(q: str, limit: int, *, reader: Principal) -> list[dict[str, Any]]:
    """Stored messages whose sender's name contains ``q``. No network.

    Only the name: the site-wide search lists a message by who sent it, and
    the Messages page searches addresses and message text.
    """

    wanted = q.strip().casefold()
    if not wanted:
        return []
    return [row for row in _told(reader).rows if wanted in str(row.get("name", "")).casefold()][:limit]
