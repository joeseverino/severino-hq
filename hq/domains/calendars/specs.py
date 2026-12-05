"""The calendar's commands and its readable resource, declared beside it.

Registered on the calendar's host domain, so web, API and MCP read the same
declarations without a central list naming the calendar.
"""

from typing import Annotated, TypedDict

from pydantic import Field

from hq.domains.calendars import feeds, services as calendar_entries
from hq.domains.calendars.models import Entry
from hq.domains.calendars.services import (
    EntryCommand,
    EntryRecord,
    SourceChoiceCommand,
    choose_source,
    save_entry,
)
from hq.platform.application.calendar import CHOOSE_SOURCE, EVENT_STATES
from hq.platform.application.command_fields import Day
from hq.platform.application.contracts import Effect
from hq.platform.application.deletion import DeleteCommand, delete_calendar_entry
from hq.platform.application.describe import Describe, listed
from hq.platform.application.integration_specs import CapabilitySpec, DetailRead, ListRead, ResourceSpec
from hq.platform.application.records.commands import EDIT
from hq.platform.application.resources import BoundedQuery, limit_words
from hq.platform.application.search_contracts import SearchDefinition
from hq.platform.application.security import Capability
lazy from hq.platform.application.cadence import CONTROLLER_REFRESH

# The agenda's page, bounded by how many entries a span may hold.
type AgendaLimit = Annotated[
    int,
    Field(ge=1, le=calendar_entries.AGENDA_PAGE, description=limit_words(calendar_entries.AGENDA_PAGE, paged=True)),
]


class AgendaQuery(BoundedQuery):
    start: Day | None = Field(default=None, description="The first day the span covers; absent, today.")
    days: int = Field(
        default=14, ge=1, le=calendar_entries.AGENDA_DAYS, description="How many days the span covers, from start."
    )
    source: str | None = Field(
        default=None, max_length=200, description="Only what this source holds, by the id each item names; absent, all."
    )
    limit: AgendaLimit = 200


class AgendaItem(TypedDict):
    """One thing on the calendar in the span, from whichever source holds it."""

    id: Annotated[str, Describe("What its source calls it, the same on every read and unique within that source.")]
    source: Annotated[str, Describe("The id of the source it comes from, which showing or hiding a calendar takes.")]
    calendar: Annotated[str, Describe("The name of that source, as the calendar's list of them shows it.")]
    title: Annotated[str, Describe("What it is, in a line.")]
    starts: Annotated[
        str, Describe("When it starts: an ISO 8601 date for one that takes whole days, else a date-time.")
    ]
    ends: Annotated[
        str | None,
        Describe(
            "When it ends, in the terms `starts` takes and exclusive of that day or moment: whole days over the 3rd "
            "to the 5th end on the 6th. Null for a single day or moment."
        ),
    ]
    all_day: Annotated[bool, Describe("Whether it takes whole days, with no time of day.")]
    state: Annotated[
        str | None, Describe(f"For a plan, how it stands: {listed(sorted(EVENT_STATES))}; null for a plain fact.")
    ]
    detail: Annotated[str, Describe("More about it in a line, such as where it is and how often; empty for none.")]
    url: Annotated[
        str,
        Describe("Where it is shown: HQ's path, or the event's own address in a subscribed calendar; empty for none."),
    ]


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            "calendar.entry.create",
            "Put an event on the calendar.",
            Effect.REMOTE_WRITE,
            Capability.WRITE_CALENDAR,
            EntryCommand,
            save_entry,
            subject_resource="calendar",
            label="Add an event",
        ),
        CapabilitySpec(
            "calendar.entry.update",
            "Change one of your events on the calendar.",
            Effect.REMOTE_WRITE,
            Capability.WRITE_CALENDAR,
            EntryCommand,
            save_entry,
            "key",
            "calendar",
            target_label="Event",
            target_help="The event to change.",
            label=f"{EDIT} an event",
            verb=EDIT,
        ),
        CapabilitySpec(
            "calendar.entry.delete",
            "Delete one of your events from the calendar.",
            Effect.DESTRUCTIVE,
            Capability.DELETE_CALENDAR,
            DeleteCommand,
            delete_calendar_entry,
            "key",
            "calendar",
            target_label="Event",
            target_help="The event to delete.",
            label="Delete an event",
        ),
        CapabilitySpec(
            feeds.ADD,
            "Subscribe to a calendar by its iCalendar feed's address, read by the controller and held sealed.",
            Effect.REMOTE_WRITE,
            (Capability.WRITE_CALENDAR, Capability.MANAGE_INFRASTRUCTURE),
            feeds.SubscriptionCommand,
            feeds.add_subscription,
            subject_resource="calendar",
            execution_notes=(
                "Refuse an address that is not https or webcal, and any address when HQ cannot seal it.",
                "Seal the address to the controller and ask for a read of the feed now.",
            ),
            label="Subscribe to a calendar",
        ),
        CapabilitySpec(
            feeds.RENAME,
            "Rename a subscribed calendar.",
            Effect.REMOTE_WRITE,
            Capability.WRITE_CALENDAR,
            feeds.RenameCommand,
            feeds.rename_subscription,
            "key",
            "calendar",
            target_label="Calendar",
            target_help="The subscribed calendar to rename.",
            label="Rename a calendar",
            verb="Rename",
        ),
        CapabilitySpec(
            feeds.REFRESH,
            "Ask the controller to read the subscribed calendars' feeds now.",
            Effect.READ_REQUEST,
            (Capability.READ_CALENDAR, Capability.MANAGE_INFRASTRUCTURE),
            feeds.RefreshCommand,
            feeds.refresh_subscription,
            "key",
            "calendar",
            target_label="Calendar",
            target_help="The subscribed calendar to read again.",
            label="Refresh a calendar",
            verb=CONTROLLER_REFRESH.words(),
        ),
        CapabilitySpec(
            feeds.REMOVE,
            "Unsubscribe from a calendar, forgetting its address and its events.",
            Effect.DESTRUCTIVE,
            Capability.DELETE_CALENDAR,
            DeleteCommand,
            feeds.remove_subscription,
            "key",
            "calendar",
            target_label="Calendar",
            target_help="The subscribed calendar to remove.",
            label="Remove a calendar",
        ),
        CapabilitySpec(
            CHOOSE_SOURCE,
            "Show or hide one calendar source on the signed-in person's month.",
            Effect.REMOTE_WRITE,
            Capability.SET_PREFERENCES,
            SourceChoiceCommand,
            choose_source,
            subject_resource="calendar",
            execution_notes=("Set whether the source shows rather than toggle it, so asking twice changes nothing.",),
            label="Show or hide a calendar",
        ),
    )


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "calendar",
            "Calendar",
            "Everything on the calendar over a span of days, and your own events.",
            Capability.READ_CALENDAR,
            listing=ListRead(calendar_entries.list_agenda, AgendaQuery, AgendaItem),
            detail=DetailRead(calendar_entries.get_entry, EntryRecord),
            identifier="uid",
            search=SearchDefinition.of(
                Entry,
                "uid",
                ("location", "notes"),
                timestamp_field="starts_on",
                title_field="title",
            ),
            web_route="calendar:month",
        ),
    )
