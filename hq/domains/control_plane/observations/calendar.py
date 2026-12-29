"""The events of each calendar an operator subscribed to, as the controller read its feed.

The feed's address is a secret the operator sealed to the controller
(``calendar.subscription``), so only the controller fetches it, on this
reading's clock or when somebody asks. HQ keeps the events it stores on the
calendar (``calendars.feeds``); a record here is what one read found.
"""

from datetime import timedelta

from pydantic import Field

from .contract import ObservationRecord, ObservationSpec

FEED_KIND = "calendar.feed"
# The feed itself is the source: an address on the internet, read with no
# connection a person makes.
PROVIDER = "ical"
# A feed changes as its owner edits it, and a person who needs it sooner
# presses Refresh.
EVERY = timedelta(hours=1)
# The bounds of one read, which the controller reads from the record's schema
# in the bridge contract: how many events one feed may hand HQ, and how long
# each field may be.
EVENTS_PER_FEED = 1000
TITLE_LENGTH = 300
LOCATION_LENGTH = 300
URL_LENGTH = 2048
UID_LENGTH = 255
# A day, or a moment in UTC, or a time of day with no zone (iCalendar's
# floating time), as the controller writes each.
WHEN = r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z?)?$"


class FeedEventRecord(ObservationRecord):
    """One event of one subscribed feed, or one occurrence of a repeating one."""

    WITHIN = "subscription"

    subscription: str = Field(max_length=180, description="The subscription's record key.")
    uid: str = Field(max_length=UID_LENGTH, description="The event's UID in the feed.")
    occurrence: str = Field(
        default="",
        pattern=r"^$|" + WHEN[1:],
        description="For one occurrence of a repeating event, when it starts as the feed wrote it; else empty.",
    )
    title: str = Field(default="", max_length=TITLE_LENGTH)
    starts: str = Field(pattern=WHEN, description="A day for an all-day event, else a moment.")
    ends: str = Field(default="", pattern=r"^$|" + WHEN[1:], description="Exclusive, in the terms starts takes.")
    location: str = Field(default="", max_length=LOCATION_LENGTH)
    url: str = Field(default="", max_length=URL_LENGTH, description="The event's own link, http(s) or empty.")


OBSERVATIONS = (
    ObservationSpec(
        FEED_KIND,
        PROVIDER,
        "Calendar feed",
        FeedEventRecord,
        title=lambda record: record.title,
        describe=lambda record: record.starts,
        relation="Event in",
        every=EVERY,
        # The feed's address is its key, and opens the whole calendar.
        credential="coarse",
    ),
)
