"""A calendar an operator subscribed to: its name, and its feed's address sealed to the controller.

Declaration-only beside its reading: HQ changes nothing at the feed. The
address is the record's one sealed slot (``ADDRESS_SLOT``), which the
controller opens to read the feed (``observations.calendar``); the calendar's
own commands write the record, so no generic writer does
(docs/Plugins.md, Subscribed calendars).
"""

from datetime import datetime
from typing import Annotated, Any, TypedDict

from pydantic import Field

from hq.platform.application.command_fields import RequiredText
from hq.platform.application.json_schemas import MESSAGE
lazy from hq.domains.control_plane.models import ManagedResource
lazy from hq.platform.application.derivations import reached
lazy from hq.platform.application.facts import stored_snapshot
lazy from hq.platform.application.freshness import RETRY_AFTER, freshness
lazy from hq.platform.application.read_requests import asked_at
lazy from hq.platform.application.routes import reverse
lazy from hq.platform.application.sealed_secrets import sealed_slots

from ..observations import calendar as readings
from ..provider_spec import ProviderModel, ProviderSpec, SharedValue, locked

SUBSCRIPTION_KIND = "calendar.subscription"
# Where the feed's address is sealed on its record; the controller's
# calendarFeeds opens the same slot.
ADDRESS_SLOT = "calendar:address"
NAME_LENGTH = 80

OBSERVATIONS = readings.OBSERVATIONS


class SubscriptionSpec(ProviderModel):
    """What HQ shows of a subscribed calendar. Its address is sealed, never here."""

    name: RequiredText = Field(max_length=NAME_LENGTH, title="Name", description="What the calendar is called in HQ.")


def _home(resource: Any) -> str:
    return reverse("calendar:feed", args=[resource.key])


SUBSCRIPTION = ProviderSpec(
    SUBSCRIPTION_KIND,
    "A calendar HQ reads from its feed's address and shows beside your own.",
    SubscriptionSpec,
    actions={"reconcile": locked("Saved in HQ. The controller reads the feed; nothing is written to it.")},
    label="Subscribed calendar",
    home=_home,
    declaration_only=True,
    hostnames=None,
    name=lambda spec: str(spec.get("name", "")),
    key_hint=lambda spec: f"feed-{spec.get('name', '')}",
    readout=lambda spec, _status: (("Name", str(spec.get("name", "")), ""),),
    created_from="calendar",
    unobserved_reason="Its events are read from the feed, on its calendar's page.",
    # The calendar's commands write it with its sealed address, so no generic
    # writer makes one that has none.
    withheld=True,
)

DEFINITIONS = (SUBSCRIPTION,)

SHARED = (
    SharedValue(
        "CalendarFeedEvents",
        Annotated[int, Field(ge=0, le=readings.EVENTS_PER_FEED)],
        "How many events one read keeps of one subscribed calendar's feed, the nearest first.",
    ),
)


def subscriptions() -> tuple[ManagedResource, ...]:
    return tuple(ManagedResource.objects.filter(kind=SUBSCRIPTION_KIND).order_by("key"))


# ----- The controller's plan --------------------------------------------------


@MESSAGE
class CalendarFeed(TypedDict):
    """One subscribed calendar: its record's key, and its feed's address sealed to the controller for that record."""

    key: str
    address: Annotated[str, Field(pattern=r"^hq2\.")]


@MESSAGE
class CalendarFeedsPlan(TypedDict):
    """The calendars the controller reads, and whether to read them now. Their feeds keep a clock of their own,
    which HQ holds: due says the reading is old enough, a calendar is new, or an operator asked.
    """

    feeds: list[CalendarFeed]
    due: bool


def plan() -> CalendarFeedsPlan:
    """Each subscription with its sealed address, and whether the feeds are due.

    Due when somebody asked, when a subscription is newer than the last read,
    or when the reading is older than its clock allows and the last attempt
    is a retry window old. Otherwise the controller carries the kind.
    """

    feeds: list[CalendarFeed] = []
    newest: datetime | None = None
    for resource in subscriptions():
        sealed = sealed_slots(resource.key).get(ADDRESS_SLOT)
        if sealed:
            feeds.append({"key": resource.key, "address": sealed})
            newest = max(newest or resource.created_at, resource.created_at)
    if not feeds:
        return {"feeds": [], "due": False}
    snapshot = stored_snapshot(readings.FEED_KIND)
    if snapshot is None or asked_at(readings.FEED_KIND) is not None or (newest and newest > snapshot.read_at):
        return {"feeds": feeds, "due": True}
    behind = freshness(readings.FEED_KIND, snapshot.observed_at).due
    return {"feeds": feeds, "due": behind and reached(snapshot.read_at + RETRY_AFTER)}
