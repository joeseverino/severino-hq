"""Contact submissions' commands and resource, declared on their domain in application/domains.py."""

from pydantic import Field, create_model

from hq.domains.contacts import services as contact_submissions
from hq.domains.contacts.services import (
    ContactReviewCommand,
    ContactSubmissionRow,
    execute_contact_delete,
    execute_contact_review,
)
from hq.domains.control_plane.observations.cloudflare import ContactSubmissionRecord
from hq.domains.control_plane.provider_adapters.cloudflare import SubmissionStatus
from hq.platform.application.contracts import Effect
from hq.platform.application.deletion import DeleteCommand
from hq.platform.application.integration_specs import CapabilitySpec, DetailRead, Kept, ListRead, ResourceSpec
from hq.platform.application.records.commands import DELETE
from hq.platform.application.records.fields import RecordId
from hq.platform.application.resources import STATUS_FILTER, BoundedQuery, HeldText, one_of
from hq.platform.application.security import Capability

ContactSubmissionQuery = create_model(
    "ContactSubmissionQuery",
    __base__=BoundedQuery,
    status=(one_of(SubmissionStatus.values) | None, Field(default=None, description=STATUS_FILTER)),
    query=(HeldText, ""),
)


# A message's page and row mark it as one review state in one press, in words of
# its own where the message is spam.
NOT_SPAM = "not_spam"
MARKS = (
    ("read", "Mark read"),
    (NOT_SPAM, "Not spam"),
    ("replied", "Mark replied"),
    ("archived", "Archive"),
    ("spam", "Spam"),
)


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            contact_submissions.REVIEW,
            "Mark one message read, replied, archived or spam, and keep a note on it.",
            Effect.REMOTE_WRITE,
            Capability.MANAGE_CONTACTS,
            ContactReviewCommand,
            execute_contact_review,
            contact_submissions.MESSAGE,
            keeps=Kept(contact_submissions.review_of, shape=ContactSubmissionRecord),
            needs=contact_submissions.CHANGEABLE,
            execution_notes=(
                "Read the selected submission and validate its new review state.",
                "Queue the review fields for HQ to write through the Cloudflare API connection.",
                "Record the attributed change in HQ's audit log.",
            ),
            label="Review a message",
            variants=MARKS,
            tools=("cloudflare.contact_submission",),
        ),
        CapabilitySpec(
            contact_submissions.DELETE,
            "",
            Effect.DESTRUCTIVE,
            Capability.MANAGE_CONTACTS,
            DeleteCommand,
            execute_contact_delete,
            contact_submissions.DELETED_MESSAGE,
            needs=contact_submissions.CHANGEABLE,
            execution_notes=(
                "Require confirmation that exactly matches the selected submission ID.",
                "Queue the deletion for HQ to apply through the Cloudflare API connection.",
                "Treat an already-absent or already-queued record as a successful retry and audit the change.",
            ),
            label="Delete a message",
            verb=DELETE,
            tools=("cloudflare.contact_submission",),
        ),
    )


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "contact.submissions",
            "Messages",
            "The messages sent through the site's contact form, as HQ last read them, each with its review.",
            Capability.MANAGE_CONTACTS,
            listing=ListRead(
                contact_submissions.list_contact_submissions,
                ContactSubmissionQuery,
                ContactSubmissionRow,
            ),
            detail=DetailRead(contact_submissions.get_contact_submission, example=1),
            identifier="id",
            identifier_type=RecordId,
            web_route="contacts:list",
        ),
    )
