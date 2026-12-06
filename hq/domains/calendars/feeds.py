"""Calendars an operator subscribes to by their feed's address, and the events HQ keeps of each.

A subscription is a ``calendar.subscription`` record whose one sealed slot
holds the address, so the web seals it and forgets it and only the controller
reads the feed (``observations.calendar``). What it read is stored here as
``FeedEvent`` rows, each feed a source on the calendar. The design and its
security properties are docs/Plugins.md, Subscribed calendars.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal, TypedDict
from urllib.parse import urlsplit, urlunsplit

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Model
from django.utils import timezone
from django.utils.text import Truncator
from pydantic import Field

from hq.domains.calendars.models import FeedEvent
from hq.domains.calendars.services import own_sources
from hq.domains.control_plane.desired_state import desired_fingerprint
from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.calendar import FEED_KIND, FeedEventRecord
from hq.domains.control_plane.provider_adapters.calendar import (
    ADDRESS_SLOT,
    NAME_LENGTH,
    SUBSCRIPTION_KIND,
    CalendarFeed,
    CalendarFeedsPlan,
)
from hq.domains.control_plane.provider_spec import key_from
from hq.domains.control_plane.reading_parts import refused_parts
from hq.platform.application import references
from hq.platform.application.answer_fields import CallMessage
from hq.platform.application.asks import AskedAnswer, asked_read
from hq.platform.application.calendar import CalendarEvent, CalendarSource, SubscribedEvent
from hq.platform.application.command_fields import Describe, RequiredText
from hq.platform.application.deletion import DeleteCommand, RecordDeleted, delete_record
from hq.platform.application.derivations import reached
from hq.platform.application.entity_links import web_url
from hq.platform.application.moments import moment, stamp_day
from hq.platform.application.projection import read_once
from hq.platform.application.record_errors import PolicyError
from hq.platform.application.records.saves import Held, held
from hq.platform.application.routes import reverse
from hq.platform.application.sealed_secrets import sealed_slots, set_secret
from hq.platform.application.security import Principal
from hq.platform.application.tone import Phrase, Tone
from hq.platform.core import secrets
from hq.platform.core.audit import say_on_save
lazy from hq.platform.application.cadence import ask
lazy from hq.platform.application.facts import loaded, stored_snapshot
lazy from hq.platform.application.freshness import RETRY_AFTER, freshness
lazy from hq.platform.application.read_requests import asked_at

ADD = "calendar.subscription.create"
RENAME = "calendar.subscription.update"
REMOVE = "calendar.subscription.delete"
REFRESH = "calendar.subscription.refresh"
# The most calendars one HQ subscribes to, so one read stays bounded: each
# feed is a fetch and up to EVENTS_PER_FEED records.
SUBSCRIPTIONS = 20
ADDRESS_LENGTH = 2048
# What a feed address may be, said in its schema so a caller is refused only
# what the schema refuses: https, or webcal for the https it stands for,
# naming a host with no login, in printable ASCII, which a browser and
# Python's parser read alike. A plain http address would send its token in
# the clear.
FEED_ADDRESS = r'^(?:https|webcals?)://[!"$-.0-9;->A-Z^-~]+(?::[0-9]*)?(?:[/?#][!-~]*)?$'
# How long an event the feed has dropped is kept once it has ended, so a
# feed that lists only recent days still leaves its past on the calendar.
KEPT_AFTER = timedelta(days=400)
_SUBSCRIPTION = Held("That calendar was not found.", "That calendar changed after it was read.")


# ----- Commands ---------------------------------------------------------------

type CalendarName = Annotated[
    RequiredText, Field(max_length=NAME_LENGTH, title="Name"), Describe(api="Calendar name in HQ.")
]


@dataclass(frozen=True, slots=True)
class SubscriptionCommand:
    name: CalendarName
    # Written, never read back: it is sealed to the controller as it arrives.
    address: Annotated[
        RequiredText,
        Field(
            max_length=ADDRESS_LENGTH,
            pattern=FEED_ADDRESS,
            title="Feed address",
            json_schema_extra={"writeOnly": True},
        ),
        Describe("The iCalendar feed's https or webcal URL. HQ stores it encrypted and never shows it again."),
    ]


@dataclass(frozen=True, slots=True)
class RenameCommand:
    name: CalendarName


@dataclass(frozen=True, slots=True)
class RefreshCommand:
    pass


type CalendarKey = Annotated[str, Describe("The subscribed calendar's key.")]


class SubscriptionSaved(TypedDict):
    """A subscribed calendar as HQ now holds it, told without its address."""

    ok: Literal[True]
    calendar: CalendarKey
    name: Annotated[str, Describe("Calendar name in HQ.")]
    message: CallMessage


def feed_address(text: str) -> str:
    """The address HQ seals, from one ``FEED_ADDRESS`` holds: ``webcal``
    spelled as the https it stands for, without its fragment."""

    scheme, _, rest = text.partition("://")
    if scheme in {"webcal", "webcals"}:
        text = f"https://{rest}"
    return urlunsplit(urlsplit(text)._replace(fragment=""))


def _free_key(name: str) -> str:
    base = f"feed-{key_from(name)}".rstrip("-")[:170]
    taken = set(ManagedResource.objects.filter(key__startswith=base).values_list("key", flat=True))
    return next(
        key for number in range(1, len(taken) + 2) if (key := base if number == 1 else f"{base}-{number}") not in taken
    )


def _write(resource: ManagedResource, name: str, said: str) -> None:
    resource.spec = {"name": name}
    resource.desired_fingerprint = desired_fingerprint(
        resource.kind, resource.spec, enabled=True, resource_key=resource.key
    )
    resource.full_clean()
    say_on_save(resource, said)
    resource.save()


@transaction.atomic
def add_subscription(command: SubscriptionCommand, *, principal: Principal) -> SubscriptionSaved:
    """Subscribe to a calendar: its record, its address sealed to the
    controller, and a read asked for at once. Refused before anything is
    written when HQ has no key to seal to."""

    address = feed_address(command.address)
    if not secrets.sealing_available():
        raise PolicyError(secrets.NO_SEAL_KEY)
    if ManagedResource.objects.filter(kind=SUBSCRIPTION_KIND).count() >= SUBSCRIPTIONS:
        raise PolicyError(f"HQ subscribes to {SUBSCRIPTIONS} calendars at most. Remove one first.")
    name = command.name.strip()
    resource = ManagedResource(key=_free_key(name), kind=SUBSCRIPTION_KIND)
    _write(resource, name, f"Subscribed to the calendar {name}")
    set_secret(resource, ADDRESS_SLOT, address, principal)
    ask(reads=(FEED_KIND,), activity=True)
    return {"ok": True, "calendar": resource.key, "name": name, "message": f"Subscribed to “{name}”."}


@transaction.atomic
def rename_subscription(
    command: RenameCommand, *, principal: Principal, current_key: str, expected_updated_at: str | None = None
) -> SubscriptionSaved:
    del principal
    resource = _held(current_key, expected_updated_at)
    name = command.name.strip()
    _write(resource, name, f"Renamed the calendar {resource.spec.get('name', '')} to {name}")
    return {"ok": True, "calendar": resource.key, "name": name, "message": f"Renamed to “{name}”."}


def remove_subscription(
    command: DeleteCommand, *, principal: Principal, current_key: str, expected_updated_at: str | None = None
) -> RecordDeleted:
    """Unsubscribe: the record goes, and with it its sealed address and its events."""

    del principal
    return delete_record(
        ManagedResource,
        lookup={"key": current_key, "kind": SUBSCRIPTION_KIND},
        target=current_key,
        command=command,
        type_name="subscribed calendar",
        called="Calendar",
        expected_updated_at=expected_updated_at,
    )


class FeedReadRequested(AskedAnswer):
    """A read of a subscribed calendar's feed, asked for now."""

    calendar: CalendarKey


def refresh_subscription(command: RefreshCommand, *, principal: Principal, current_key: str) -> FeedReadRequested:
    """Ask the controller to read the feeds now; it reads every subscription in one pass."""

    del command, principal
    resource = _held(current_key, None)
    at = ask(reads=(FEED_KIND,), activity=True)
    return {**asked_read((FEED_KIND,), at, message="Reading the feed.").answer(), "calendar": resource.key}


def _held(key: str, expected_updated_at: str | None) -> ManagedResource:
    return held(ManagedResource, _SUBSCRIPTION, {"key": key, "kind": SUBSCRIPTION_KIND}, expected_updated_at)


# ----- The controller's plan --------------------------------------------------


def subscriptions() -> tuple[ManagedResource, ...]:
    return tuple(ManagedResource.objects.filter(kind=SUBSCRIPTION_KIND).order_by("key"))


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
    snapshot = stored_snapshot(FEED_KIND)
    if snapshot is None or asked_at(FEED_KIND) is not None or (newest and newest > snapshot.read_at):
        return {"feeds": feeds, "due": True}
    behind = freshness(FEED_KIND, snapshot.observed_at).due
    return {"feeds": feeds, "due": behind and reached(snapshot.read_at + RETRY_AFTER)}


# ----- Storing what was read --------------------------------------------------


def swept(kinds: Iterable[str], *, principal: Principal) -> None:
    """Keep each feed's events as the reading a sweep just stored says them."""

    del principal
    if FEED_KIND in kinds:
        store_events()


@transaction.atomic
def store_events() -> None:
    """Write each feed's events from the stored reading.

    A feed the read could not reach keeps its last events. One that answered
    is written as it listed them: an event it no longer lists goes, unless it
    has ended, which stays until ``KEPT_AFTER`` past its end.
    """

    snapshot = stored_snapshot(FEED_KIND)
    if snapshot is None or not snapshot.reachable or snapshot.observed_at is None:
        return
    refused = {part.scope for part in refused_parts(snapshot)}
    if "" in refused:
        return
    listed: dict[str, list[FeedEventRecord]] = {}
    for record in loaded(snapshot, FeedEventRecord):
        listed.setdefault(record.subscription, []).append(record)
    today = timezone.localdate()
    about = _About()
    for resource in subscriptions():
        if resource.key in refused or resource.created_at > snapshot.read_at:
            continue
        _store(resource, listed.get(resource.key, ()), today=today, about=about)
    FeedEvent.objects.filter(last_on__lt=today - KEPT_AFTER).delete()


class _About:
    """What each event is about: the row named by the first referable kind
    whose ``in_feeds`` names one that exists, each row looked up once."""

    def __init__(self) -> None:
        self.kinds = tuple(target for _kind, target in sorted(references.targets().items()) if target.declared.in_feeds)
        self.found: dict[tuple[str, str], str | None] = {}

    def of(self, calendar: str, record: FeedEventRecord) -> dict[str, str]:
        event = SubscribedEvent(calendar, record.title, record.location, record.url, record.uid)
        for target in self.kinds:
            named = target.declared.in_feeds
            identity = named(event).strip() if named else ""
            name = self._name(target, identity) if identity else None
            if name is not None:
                return {"about": str(references.Reference(target.kind, identity)), "about_name": name}
        return {"about": "", "about_name": ""}

    def _name(self, target: references.Target, identity: str) -> str | None:
        """The row's name, or None when the kind has no row by that identity."""

        if (target.kind, identity) not in self.found:
            try:
                row = target.model._default_manager.filter(**{target.declared.key: identity}).first()
            except ValidationError, ValueError:
                row = None
            self.found[target.kind, identity] = Truncator(target.name_of(row)).chars(200) if row else None
        return self.found[target.kind, identity]


def _store(resource: ManagedResource, records: Iterable[FeedEventRecord], *, today: date, about: _About) -> None:
    held_rows = {(row.uid, row.occurrence): row for row in FeedEvent.objects.filter(subscription=resource)}
    kept: set[tuple[str, str]] = set()
    calendar = str(resource.spec.get("name", ""))
    for record in records:
        values = _values(record)
        if values is None:
            continue
        values |= about.of(calendar, record)
        key = (record.uid, record.occurrence)
        kept.add(key)
        row = held_rows.get(key) or FeedEvent(subscription=resource, uid=record.uid, occurrence=record.occurrence)
        if key in held_rows and all(getattr(row, name) == value for name, value in values.items()):
            continue
        for name, value in values.items():
            setattr(row, name, value)
        row.save()
    dropped = [row.pk for key, row in held_rows.items() if key not in kept and row.last_on >= today]
    FeedEvent.objects.filter(pk__in=dropped).delete()


def _values(record: FeedEventRecord) -> dict[str, Any] | None:
    """A record as a row holds it, or None for one whose times do not read."""

    starts_at, ends_at = _moment(record.starts), _moment(record.ends)
    if starts_at is None:
        starts_on, ends_on = stamp_day(record.starts), stamp_day(record.ends)
        if starts_on is None:
            return None
        last_on = max(starts_on, ends_on - timedelta(days=1)) if ends_on else starts_on
    else:
        starts_on, ends_on = timezone.localdate(starts_at), None
        last = timezone.localtime(ends_at) if ends_at and ends_at > starts_at else None
        # An event ending at midnight ends the day before.
        last_on = (last - timedelta(microseconds=1)).date() if last else starts_on
    return {
        "title": Truncator(record.title.strip()).chars(160),
        "starts_on": starts_on,
        "ends_on": ends_on,
        "last_on": max(last_on, starts_on),
        "starts_at": starts_at,
        "ends_at": ends_at if starts_at and ends_at and ends_at > starts_at else None,
        "location": Truncator(record.location.strip()).chars(200),
        "url": web_url(record.url),
    }


def _moment(text: str) -> datetime | None:
    """A timed stamp: UTC as written, or a floating time read in HQ's zone."""

    if len(text) <= len("2026-01-01"):
        return None
    found = moment(text, naive="keep")
    if found is None:
        return None
    return found if found.tzinfo else timezone.make_aware(found)


# ----- A demo's calendar ------------------------------------------------------


@transaction.atomic
def plant_calendar(name: str, events: Iterable[CalendarEvent]) -> str:
    """A subscribed calendar for an extension's demo, and its events stored as
    a read stores them, each linked by ``in_feeds``; its key.

    It seals no address, so the controller is told of no feed to fetch. Its
    record is audited, so a demo writes it inside ``seeded_by_hand``.
    """

    resource = ManagedResource(key=_free_key(name), kind=SUBSCRIPTION_KIND)
    _write(resource, name, f"Subscribed to the calendar {name}")
    records = (
        FeedEventRecord(
            subscription=resource.key,
            uid=event.id,
            title=event.title,
            starts=_stamp(event.starts),
            ends=_stamp(event.ends) if event.ends else "",
            location=event.detail,
            url=event.url,
        )
        for event in events
    )
    _store(resource, records, today=timezone.localdate(), about=_About())
    return resource.key


def _stamp(when: date) -> str:
    """A day, or a moment in UTC, as the controller writes each."""

    if isinstance(when, datetime):
        return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return when.isoformat()


# ----- On the calendar --------------------------------------------------------


def source_id(key: str) -> str:
    return f"calendar.{key}"


def sources() -> tuple[CalendarSource, ...]:
    """The calendar domain's sources: the operator's own events, then one for each subscription."""

    return (
        *own_sources(),
        *(
            CalendarSource(
                id=source_id(resource.key),
                label=str(resource.spec.get("name", "")) or resource.key,
                events=_events_of(resource.pk),
                description="Subscribed calendar",
                url=reverse("calendar:feed", args=[resource.key]),
            )
            for resource in subscriptions()
        ),
    )


def _events_of(subscription: Any):
    def events(first: date, last: date) -> tuple[CalendarEvent, ...]:
        return _held_in(first, last).get(subscription, ())

    return events


def _held_in(first: date, last: date) -> dict[Any, tuple[CalendarEvent, ...]]:
    """Every subscription's events in the window, by subscription, read once for all of them."""

    def load() -> dict[Any, tuple[CalendarEvent, ...]]:
        found: dict[Any, list[CalendarEvent]] = {}
        for row in FeedEvent.objects.filter(starts_on__lte=last, last_on__gte=first):
            found.setdefault(row.subscription_id, []).append(_event(row))
        return {subscription: tuple(events) for subscription, events in found.items()}

    return read_once(f"calendars.feed_events:{first}:{last}", load)


def _event(row: FeedEvent) -> CalendarEvent:
    if row.starts_at is not None:
        return CalendarEvent(f"feed:{row.pk}", row.title, row.starts_at, row.ends_at, detail=row.location, url=row.url)
    return CalendarEvent(f"feed:{row.pk}", row.title, row.starts_on, row.ends_on, detail=row.location, url=row.url)


def events_about[R: Model](rows: Iterable[R], *, today: date | None = None) -> Mapping[R, tuple[CalendarEvent, ...]]:
    """The events of subscribed calendars about each of ``rows``, rows of
    referable kinds that declare ``in_feeds``, from today on and nearest first,
    by row: every row is a key, read in one query however many there are."""

    named = {str(references.reference_to(row)): row for row in rows}
    found: dict[R, list[CalendarEvent]] = {row: [] for row in named.values()}
    for event in FeedEvent.objects.filter(about__in=named, last_on__gte=today or timezone.localdate()):
        found[named[event.about]].append(_event(event))
    return {row: tuple(events) for row, events in found.items()}


def held_events(resource: ManagedResource, *, today: date, limit: int) -> tuple[FeedEvent, ...]:
    """A subscription's events from today on, nearest first."""

    return tuple(FeedEvent.objects.filter(subscription=resource, last_on__gte=today)[:limit])


def standing_of(resource: ManagedResource) -> Mapping[str, Any]:
    """When its feed was last read, and why the last read of it failed."""

    snapshot = stored_snapshot(FEED_KIND)
    if snapshot is None:
        return {"reading": freshness(FEED_KIND, None), "failure": ""}
    failure = next(
        (part.said for part in refused_parts(snapshot) if part.scope in ("", resource.key)),
        "" if snapshot.reachable else snapshot.error,
    )
    return {
        "reading": freshness(FEED_KIND, snapshot.observed_at),
        "failure": Phrase(failure, Tone.SERIOUS) if failure else "",
    }
