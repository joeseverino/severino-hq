"""Authorized contact-submission use cases, shared by web, Command Center, API
and MCP so validation and audit cannot differ by adapter.

Reads come from the stored reading (``contacts.inbox``). A change is written to
the ``cloudflare.contact_inbox`` declaration and queued for the controller,
which applies it through the cloudflare_api connection: HQ holds no credential
for D1.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal, NotRequired, TypedDict, cast

from django.db import transaction
from pydantic import Field

from hq.domains.contacts import inbox
from hq.domains.contacts.inbox import PREVIEW_LENGTH
from hq.domains.control_plane.desired_state import write_desired
from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.provider_adapters.cloudflare import (
    ASSIGNEE_LENGTH,
    CONTACT_CHANGES_LIMIT,
    NOTES_LENGTH,
    ContactStatus,
    SubmissionStatus,
)
from hq.platform.application.answer_fields import CallMessage, PageUrl
from hq.platform.application.answers.page import ResourceCollection
from hq.platform.application.approval_subjects import Declaration
from hq.platform.application.cadence import ask
from hq.platform.application.checks import Need, Reading
from hq.platform.application.command_fields import Describe, confirm
from hq.platform.application.command_target import Target
from hq.platform.application.deletion import DeleteCommand
from hq.platform.application.projection import page_of
from hq.platform.application.record_needs import WRITABLE
from hq.platform.application.records.saves import written
from hq.platform.application.resource_operations import queue_reconcile
from hq.platform.application.ui import ended
lazy from hq.platform.application.asks import APPLIES_SHORTLY
lazy from hq.platform.application.capabilities import Consented, consent
lazy from hq.platform.core.audit import say_on_save

REVIEW = "contact.submission.review"
DELETE = "contact.submission.delete"


# A submission's review fields as its command writes them and its row reads them
# back, each said once; each label says all a person needs.
type ReviewStatus = Annotated[ContactStatus, Describe(api="Review status.")]
type Assignee = Annotated[
    str, Field(max_length=ASSIGNEE_LENGTH), Describe(api="Who is handling it. Empty when unassigned.")
]
type AdminNotes = Annotated[
    str,
    Field(max_length=NOTES_LENGTH, json_schema_extra={"format": "textarea"}),
    Describe(api="The notes kept on it, for HQ only. Empty for none."),
]


@dataclass(frozen=True, slots=True)
class ContactReviewCommand:
    status: ReviewStatus
    assigned_to: Assignee = ""
    admin_notes: Annotated[AdminNotes, Field(title="Notes")] = ""


class ContactSubmissionRow(TypedDict):
    """One message as HQ last read it from the form's table, with a review it asked for laid over.

    A field the table left empty may be absent; the message's own fields are
    the contact form's, its metadata the visitor's browser's.
    """

    id: Annotated[int, Describe("The message's id in the form's table, which the review and delete commands take.")]
    url: PageUrl
    connection_ref: NotRequired[Annotated[str, Describe("The Cloudflare connection it was read through, by name.")]]
    account_id: NotRequired[Annotated[str, Describe("The id of the Cloudflare account that holds the table.")]]
    database_id: NotRequired[Annotated[str, Describe("The id of the D1 database that holds the table.")]]
    database: NotRequired[Annotated[str, Describe("The name of the D1 database that holds the table.")]]
    created_at: NotRequired[
        Annotated[str | None, Describe("When it was sent, an ISO 8601 date-time; null when the table says nothing.")]
    ]
    updated_at: NotRequired[
        Annotated[
            str | None,
            Describe("When the table last changed it, an ISO 8601 date-time; null when the table says nothing."),
        ]
    ]
    name: NotRequired[Annotated[str, Describe("The name the visitor gave.")]]
    email: NotRequired[Annotated[str, Describe("The email address the visitor gave.")]]
    message: NotRequired[Annotated[str, Describe("What the visitor wrote, in full.")]]
    status: NotRequired[ReviewStatus]
    assigned_to: NotRequired[Assignee]
    admin_notes: NotRequired[AdminNotes]
    country: NotRequired[Annotated[str, Describe("The country it was sent from, as the site recorded it.")]]
    ip_address: NotRequired[Annotated[str, Describe("The IP address it was sent from.")]]
    browser: NotRequired[Annotated[str, Describe("The visitor's browser, as the site recorded it.")]]
    device: NotRequired[Annotated[str, Describe("The type of device it was sent from, as the site recorded it.")]]
    user_agent: NotRequired[Annotated[str, Describe("The visitor's browser's whole user agent string.")]]
    source_url: NotRequired[Annotated[str, Describe("The page the form was sent from.")]]
    turnstile: NotRequired[
        Annotated[str, Describe("What the form's bot check found, as the site recorded it, such as `verified`.")]
    ]
    pending: Annotated[
        bool,
        Describe("Whether a review HQ asked for is not in the table yet; the fields it changes already show it."),
    ]
    message_preview: Annotated[str, Describe(f"The message's first {PREVIEW_LENGTH} characters, for a list to show.")]


def _matches(row: dict[str, Any], status: str | None, wanted: str) -> bool:
    if status and row.get("status") != status:
        return False
    return not wanted or any(wanted in str(row.get(name) or "").casefold() for name in ("name", "email", "message"))


def list_contact_submissions(*, status: str | None = None, query: str = "", limit: int = 100) -> ResourceCollection:
    wanted = query.strip().casefold()
    matches = [row for row in inbox.current().rows if _matches(row, status, wanted)]
    return page_of(matches, limit)


def find_submission(identifier: int, current: inbox.Inbox | None = None) -> dict[str, Any] | None:
    """One stored message with HQ's changes laid over, or None."""

    rows = (current or inbox.current()).rows
    return next((row for row in rows if int(row["id"]) == identifier), None)


def numbered(identifier: str) -> int | None:
    """The number a message is filed under, or None for text that is not one."""

    return int(identifier) if str(identifier).isdecimal() else None


def _message(identifier: str) -> dict[str, Any] | None:
    number = numbered(identifier)
    return None if number is None else find_submission(number)


def _message_by[Record](find: Callable[[str], Record | None]) -> Target[Record]:
    return Target(noun="message", find=find, sent_as="integer", resource="contact.submissions")


MESSAGE = _message_by(_message)
# One already gone is what a delete asks for, so its id is all it takes.
DELETED_MESSAGE = _message_by(numbered)


def get_contact_submission(identifier: int) -> ContactSubmissionRow:
    # A message is as the reading's record holds it, which no type of HQ's builds.
    return cast("ContactSubmissionRow", MESSAGE.record(identifier))


def _unconfirmed(spec: dict[str, Any], current: inbox.Inbox) -> dict[str, Any]:
    """The declaration without the changes the reading already shows.

    What remains is what the controller has yet to apply, so the declaration
    stays a short backlog rather than a growing history.
    """

    waiting = {int(row["id"]) for row in current.rows if row.get("pending")}
    reviews = [review for review in spec.get("reviews") or () if int(review["id"]) in waiting]
    deletions = [identifier for identifier in spec.get("deletions") or () if int(identifier) in current.held]
    return {**spec, "reviews": reviews, "deletions": deletions}


def _backlog(current: inbox.Inbox) -> dict[str, Any]:
    """The changes the inbox has yet to apply, none for a database read since."""

    resource = inbox.declaration()
    previous = resource.spec if resource is not None else {}
    return _unconfirmed(previous, current) if inbox.Database(**_ids(previous)) == current.database else {}


def _acts(subject: Any) -> bool:
    """Whether a change of ``subject`` asks anything: a delete of a message already gone asks nothing."""

    return not isinstance(subject, int) or find_submission(subject, inbox.current()) is not None


def _through(_subject: Any) -> Reading | bool:
    """Whether the connection the messages were read through, which a change is made through, lets HQ make it."""

    database = inbox.current().database
    spec = {"connection_ref": database.connection_ref} if database else {}
    return WRITABLE.test(Declaration(kind=inbox.DECLARATION, spec=spec))


def _room(_subject: Any) -> bool:
    waiting = _backlog(inbox.current())
    return max(len(waiting.get(name) or ()) for name in ("reviews", "deletions")) < CONTACT_CHANGES_LIMIT


# What HQ must hold for a message to be changed.
CHANGEABLE = (
    Need("inbox-writes", _through, "The connection for this change is read-only", applies=_acts),
    Need(
        "backlog-room",
        _room,
        "Too many changes are waiting to be applied. Try again once HQ has applied them",
        applies=_acts,
    ),
)


def _change(current: inbox.Inbox, change: dict[str, Any]) -> dict[str, Any]:
    """The declaration's next spec: the unconfirmed changes plus this one."""

    spec = _backlog(current)
    reviews = [review for review in spec.get("reviews") or () if int(review["id"]) != change.get("id")]
    deletions = [identifier for identifier in spec.get("deletions") or () if int(identifier) != change.get("delete")]
    if "delete" in change:
        deletions.append(change["delete"])
    else:
        reviews.append(change)
    return {
        **{name: getattr(current.database, name) for name in ("connection_ref", "account_id", "database_id")},
        "reviews": reviews,
        "deletions": deletions,
    }


def _ids(spec: dict[str, Any]) -> dict[str, str]:
    return {name: str(spec.get(name, "")) for name in ("connection_ref", "account_id", "database_id")}


def _declare(spec: dict[str, Any], *, consented: Consented, said: str) -> None:
    """Write the declaration and queue the controller to apply it; ``said`` is what its audit row says."""

    consent(consented).require(inbox.DECLARATION)
    kept = ManagedResource.objects.select_for_update().filter(key=inbox.DECLARATION_KEY).first()
    resource = kept or ManagedResource(key=inbox.DECLARATION_KEY, kind=inbox.DECLARATION)
    say_on_save(resource, said)
    write_desired(resource, spec, enabled=True)
    queue_reconcile(resource, consented=consented, reason="A contact message was changed.")
    ask(reads=(inbox.READING,))


def review_of(submission: dict[str, Any]) -> dict[str, Any]:
    """A submission's review as it stands, as a review sends it."""

    return {name: submission.get(name) or "" for name in inbox.REVIEWED}


class ContactReviewed(TypedDict):
    """A message's review, handed to the contact inbox to keep."""

    ok: Literal[True]
    id: Annotated[int, Describe("The id of the message reviewed.")]
    status: Annotated[str, Describe("The review status the message was given.")]
    queued: Annotated[Literal[True], Describe("That the review was handed to the inbox.")]
    message: CallMessage


@transaction.atomic
def execute_contact_review(
    command: ContactReviewCommand,
    *,
    consented: Consented,
    current: dict[str, Any],
    sent: frozenset[str] | None = None,
) -> ContactReviewed:
    identifier = int(current["id"])
    review = {
        "id": identifier,
        **review_of(current),
        **written(command, sent),
    }
    status = review["status"]
    review["assigned_to"] = review["assigned_to"].strip()
    _declare(
        _change(inbox.current(), review),
        consented=consented,
        said=ended(f"Review requested for message #{identifier}"),
    )
    marked = status != review_of(current)["status"]
    done = f"marked {ended(SubmissionStatus(status).label.lower())}" if marked else "saved."
    return {
        "ok": True,
        "id": identifier,
        "status": status,
        "queued": True,
        "message": f"Message {done} {APPLIES_SHORTLY}",
    }


class ContactDeletedPart(TypedDict):
    """The message the call asked to delete."""

    id: Annotated[int, Describe("The id of the message to delete.")]
    already_absent: Annotated[
        bool, Describe("Whether it was already gone, or already waiting to be deleted, so nothing new was asked.")
    ]


class ContactDeleted(TypedDict):
    """A message the contact inbox was asked to delete."""

    ok: Literal[True]
    deleted: ContactDeletedPart
    queued: NotRequired[
        Annotated[Literal[True], Describe("That the delete was handed to the inbox; absent when nothing was asked.")]
    ]
    message: CallMessage


@transaction.atomic
def execute_contact_delete(
    command: DeleteCommand,
    *,
    consented: Consented,
    current: int,
) -> ContactDeleted:
    confirm(command.confirm, current)
    held = inbox.current()
    if find_submission(current, held) is None:
        # Already gone, or already waiting to be deleted: the requested end
        # state either way, so a retry succeeds.
        return {"ok": True, "deleted": {"id": current, "already_absent": True}, "message": "Message deleted."}
    _declare(
        _change(held, {"delete": current}),
        consented=consented,
        said=ended(f"Delete requested for message #{current}"),
    )
    return {
        "ok": True,
        "deleted": {"id": current, "already_absent": False},
        "queued": True,
        "message": f"Message deleted. {APPLIES_SHORTLY}",
    }
