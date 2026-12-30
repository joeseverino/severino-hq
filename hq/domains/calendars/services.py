"""My Calendar: the operator's own entries, and which sources they have checked.

Web, API and MCP all write through these commands, so an entry an agent adds
is the same audited write as one added on the page.
"""

import calendar as month_lengths
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from itertools import count
from typing import Annotated, Any, Literal, TypedDict

from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from pydantic import Field, WithJsonSchema

from hq.domains.calendars.models import INTERVAL_MAXIMUM, INTERVAL_MINIMUM, Entry, Preference
from hq.platform.application.answer_fields import CallMessage, UpdatedAt
from hq.platform.application.answers.page import ResourceCollection
from hq.platform.application.calendar import CalendarEvent, CalendarSource, gather
from hq.platform.application.command_fields import Checked, Choices, Describe, Reason, Refers, stored_in
from hq.platform.application.command_target import Target, stored
from hq.platform.application.derivations import derivation
from hq.platform.application.labels import dotted
from hq.platform.application.moments import clock, in_units, weekday, when_day, when_range
from hq.platform.application.projection import iso, page_of
from hq.platform.application.record_errors import RecordNotFound
from hq.platform.application.records.fields import Notes
from hq.platform.application.records.saves import Created, as_sent, held, row, written
from hq.platform.application.routes import reverse
from hq.platform.application.security import Principal, internal_principal, person
from hq.platform.application.ui import ended
from hq.platform.application.url_query import with_query
lazy from hq.platform.application import calendar

ENTRY = Target(
    noun="event",
    find=stored(Entry, "uid"),
    named_by="UID",
    resource="calendar",
    apart=lambda entry: entry.when_note,
)

OWN_SOURCE = "calendar.mine"
# Occurrences a repeating entry may yield into one window, so a daily entry
# repeating for decades cannot turn a month into a long walk.
MAX_OCCURRENCES = 400


# ----- Reading ----------------------------------------------------------------


def own_sources() -> tuple[CalendarSource, ...]:
    """The operator's own events."""

    return (
        CalendarSource(
            id=OWN_SOURCE,
            label="My events",
            events=entry_events,
            url=reverse("calendar:month"),
        ),
    )


# How many windows are kept current: the one the dashboard shows and the one
# last paged to.
WINDOWS = 2


@derivation("calendar.mine", reads=("calendars.Entry",), ahead=WINDOWS)
def entry_events(first: date, last: date) -> tuple[CalendarEvent, ...]:
    """Every occurrence of every entry that touches the window, derived once
    per change of the entries."""

    once = Q(repeat="") & Q(last_day__gte=first)
    repeating = ~Q(repeat="") & (Q(repeat_until__isnull=True) | Q(repeat_until__gte=first))
    entries = (
        Entry.objects.annotate(last_day=Coalesce("ends_on", "starts_on"))
        .filter(starts_on__lte=last)
        .filter(once | repeating)
    )
    return tuple(occurrence(entry, day) for entry in entries for day in occurrences(entry, first, last))


def _span_days(entry: Entry) -> int:
    return ((entry.ends_on or entry.starts_on) - entry.starts_on).days


def occurrences(entry: Entry, first: date, last: date) -> Iterator[date]:
    """The days an entry starts on, for every occurrence touching the window.

    An occurrence that starts before ``first`` but runs into it counts. A
    monthly entry on the 31st skips months without one, and a yearly one on
    February 29th skips years without one, as iCalendar does.
    """

    length = _span_days(entry)
    earliest = first - timedelta(days=length)
    stop = min(last, entry.repeat_until) if entry.repeat_until else last
    yielded = 0
    for day in _starts(entry):
        if day > stop or yielded >= MAX_OCCURRENCES:
            return
        if day >= earliest:
            yielded += 1
            yield day


def _starts(entry: Entry) -> Iterator[date]:
    """Every day the entry starts on, from its first, by how it repeats."""

    if not entry.repeat:
        return iter((entry.starts_on,))
    return _STEPS[Entry.Repeat(entry.repeat)](entry)


def _daily(entry: Entry) -> Iterator[date]:
    day = entry.starts_on
    while True:
        yield day
        day += timedelta(days=entry.interval)


def _weekly(entry: Entry) -> Iterator[date]:
    start = entry.starts_on
    days = entry.weekday_numbers or (start.weekday(),)
    week = start - timedelta(days=start.weekday())
    while True:
        yield from (day for day in (week + timedelta(days=weekday) for weekday in days) if day >= start)
        week += timedelta(weeks=entry.interval)


def _monthly(entry: Entry) -> Iterator[date]:
    start = entry.starts_on
    for index in count():
        months = start.month - 1 + index * entry.interval
        year, month = start.year + months // 12, months % 12 + 1
        if start.day <= month_lengths.monthrange(year, month)[1]:
            yield date(year, month, start.day)


def _yearly(entry: Entry) -> Iterator[date]:
    start = entry.starts_on
    for year in count(start.year, entry.interval):
        if start.day <= month_lengths.monthrange(year, start.month)[1]:
            yield date(year, start.month, start.day)


_STEPS = {
    Entry.Repeat.DAILY: _daily,
    Entry.Repeat.WEEKLY: _weekly,
    Entry.Repeat.MONTHLY: _monthly,
    Entry.Repeat.YEARLY: _yearly,
}


def occurrence(entry: Entry, day: date) -> CalendarEvent:
    last = day + timedelta(days=_span_days(entry))
    if entry.starts_at is None:
        starts: date = day
        ends: date | None = last + timedelta(days=1) if last > day else None
    else:
        zone = timezone.get_current_timezone()
        starts = datetime.combine(day, entry.starts_at, tzinfo=zone)
        ends = datetime.combine(last, entry.ends_at, tzinfo=zone) if entry.ends_at else None
    return CalendarEvent(
        id=f"{entry.uid}:{day.isoformat()}",
        title=entry.title,
        starts=starts,
        ends=ends,
        detail=str(dotted(entry.location, repeat_label(entry))),
        url=with_query(reverse("calendar:month"), {"day": day.isoformat(), "entry": entry.uid}),
    )


_WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def repeat_label(entry: Entry) -> str:
    """How an entry repeats, as a person says it; blank when it does not."""

    if not entry.repeat:
        return ""
    unit = {"daily": "day", "weekly": "week", "monthly": "month", "yearly": "year"}[entry.repeat]
    every = f"Every {unit}" if entry.interval == 1 else f"Every {in_units(entry.interval, unit)}"
    if entry.repeat == Entry.Repeat.WEEKLY and entry.weekday_numbers:
        every += " on " + ", ".join(_WEEKDAY_NAMES[day] for day in entry.weekday_numbers)
    if entry.repeat_until:
        every += f" until {when_day(entry.repeat_until)}"
    return every


# ----- Writing ----------------------------------------------------------------


# An entry's fields as its command writes them and its record reads them back, each said once.
type CalendarEntryTitle = Annotated[str, Describe(api="Entry title.")]
type CalendarEntryStartsOn = Annotated[date, Describe(api="The day it starts.")]
type CalendarEntryEndsOn = Annotated[
    date | None, Describe(api="The day it ends, for one that spans days. Null for one that ends the day it starts.")
]
type CalendarEntryLocation = Annotated[str, Describe(api="Where it happens. Empty when not recorded.")]
Repeat = Literal["", "daily", "weekly", "monthly", "yearly"]
type CalendarEntryRepeat = Annotated[
    Repeat, Choices(Entry.Repeat.choices), Describe(api="How often it repeats. Empty for once.")
]
type CalendarEntryInterval = Annotated[
    int,
    Field(ge=INTERVAL_MINIMUM, le=INTERVAL_MAXIMUM),
    Describe("For every other week, choose Every week and 2.", api="The gap between repeats."),
]
type CalendarEntryWeekdays = Annotated[
    Sequence[Annotated[int, Choices((int(day), month_lengths.day_abbr[day]) for day in month_lengths.Day)]],
    Describe("Used only with Every week.", api="The days of the week it falls on, Monday as 0. Empty otherwise."),
]
type CalendarEntryRepeatUntil = Annotated[date | None, Describe(api="The last day it repeats. Null for no last day.")]


def _of_the_clock(value: time) -> time:
    # A time column stores a time of day and no offset: SQLite refuses one.
    if value.tzinfo is not None:
        raise ValueError
    return value


type ClockTime = Annotated[
    time,
    Checked(_of_the_clock, Reason("time_of_day", "must be a time of day with no offset")),
    WithJsonSchema(
        {
            "type": "string",
            # RFC 3339's time without an offset, which its ``time`` format requires.
            "format": "partial-time",
            "pattern": r"^(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9](?:\.[0-9]{1,6})?)?$",
        }
    ),
    Describe("A time of day, as the clock on the wall reads it."),
]
type CalendarEntryAbout = Annotated[
    str, Refers(Entry, "about"), Describe(api="The record it is about, as a `type:key` reference. Empty for none.")
]


@stored_in(Entry)
@dataclass(frozen=True, slots=True)
class EntryCommand:
    """One entry, as every surface states it."""

    title: CalendarEntryTitle
    starts_on: Annotated[CalendarEntryStartsOn, Field(title="Day")]
    ends_on: Annotated[CalendarEntryEndsOn, Field(title="Last day")] = None
    starts_at: Annotated[
        ClockTime | None, Field(title="From"), Describe("Blank for all day.", api="The time it starts.")
    ] = None
    ends_at: Annotated[ClockTime | None, Field(title="To"), Describe(api="The time it ends.")] = None
    location: CalendarEntryLocation = ""
    notes: Notes = ""
    repeat: CalendarEntryRepeat = ""
    interval: Annotated[CalendarEntryInterval, Field(title="Every")] = 1
    weekdays: Annotated[CalendarEntryWeekdays, Field(title="On")] = ()
    repeat_until: Annotated[CalendarEntryRepeatUntil, Field(title="Stop repeating after")] = None
    about: CalendarEntryAbout = ""


def serialize_entry(entry: Entry) -> EntryRecord:
    return row(
        entry,
        EntryRecord,
        uid=str(entry.uid),
        starts_at=iso(entry.starts_at, timespec="minutes"),
        ends_at=iso(entry.ends_at, timespec="minutes"),
        repeat_label=repeat_label(entry),
        weekdays=list(entry.weekday_numbers),
        url=entry.get_absolute_url(),
    )


def entry_as_sent(entry: Entry) -> dict[str, Any]:
    """An entry as its command sends it: its weekdays as numbers."""

    return {**as_sent(entry, EntryCommand), "weekdays": entry.weekday_numbers}


@transaction.atomic
def save_entry(
    command: EntryCommand,
    *,
    principal: Principal,
    current: Entry | None = None,
    sent: frozenset[str] | None = None,
) -> EntrySaved:
    created = current is None
    entry = Entry() if current is None else held(current)
    values = written(command, None if created else sent)
    if "title" in values:
        values["title"] = values["title"].strip()
    if "weekdays" in values:
        values["weekdays"] = ",".join(str(day) for day in sorted(set(values["weekdays"])))
    for name, value in values.items():
        setattr(entry, name, value)
    entry.full_clean()
    entry.save()
    said = ended(f"Event “{entry}” {'created' if created else 'updated'}")
    return {"ok": True, "created": created, "entry": serialize_entry(entry), "message": said}


def calendar_choices(user: Any) -> dict[str, bool]:
    found = Preference.objects.filter(user=user).values_list("choices", flat=True).first()
    return {str(key): bool(value) for key, value in (found or {}).items()}


@dataclass(frozen=True, slots=True)
class SourceChoiceCommand:
    """One calendar source, and whether the month shows it."""

    source: Annotated[str, Describe(api="The calendar source.")]
    shown: Annotated[bool, Describe(api="Whether the month shows it.")]


class SourcesChosen(TypedDict):
    """Which calendar sources you show, as the call left them."""

    ok: Literal[True]
    choices: Annotated[dict[str, bool], Describe("Whether each calendar source is shown, by its name.")]


@transaction.atomic
def choose_source(command: SourceChoiceCommand, *, principal: Principal) -> SourcesChosen:
    """Check or uncheck one source for the signed-in person."""

    user = person(principal)
    if command.source not in {source.id for _group, source in calendar.calendar_sources()}:
        raise RecordNotFound("No calendar source has that name.")
    preference, _ = Preference.objects.select_for_update().get_or_create(user=user)
    preference.choices = {**preference.choices, command.source: bool(command.shown)}
    preference.save(update_fields=("choices",))
    return {"ok": True, "choices": calendar_choices(user)}


# ----- Agenda -----------------------------------------------------------------

# The longest window one read covers: two months is a planning horizon, and a
# caller wanting more asks twice rather than walking every source over a year.
AGENDA_DAYS = 62
# A span's events are read whole and placed in order, so a page may hold more than an API page.
AGENDA_PAGE = 500


class AgendaPage(ResourceCollection):
    """The span's events, in order, and the span."""

    start: Annotated[str, Describe("The span's first day, an ISO 8601 date.")]
    end: Annotated[str, Describe("The span's last day, an ISO 8601 date.")]


def list_agenda(
    *, start: date | None = None, days: int = 14, source: str | None = None, limit: int = 200
) -> AgendaPage:
    """Everything every source holds from ``start`` for ``days`` days, in
    order, or what the one ``source`` holds.

    The agent's view of the calendar: checked or not, since an agent asking
    "what is coming" is asking about all of it.
    """

    first = start or timezone.localdate()
    last = first + timedelta(days=min(max(days, 1), AGENDA_DAYS) - 1)
    # Its resource asks the calendar's own capability before it reads.
    _groups, placed = gather(first, last, reader=internal_principal("calendar"))
    items = sorted(
        (item for item in placed if source in (None, item.source.id)),
        key=lambda item: (item.event.first_day, item.event.timed, str(item.event.starts), item.event.title),
    )
    paged = page_of(
        items,
        limit,
        maximum=AGENDA_PAGE,
        each=lambda item: {
            "id": item.event.id,
            "source": item.source.id,
            "calendar": item.source.label,
            "title": item.event.title,
            "starts": iso(item.event.starts),
            "ends": iso(item.event.ends),
            "all_day": not item.event.timed,
            "state": item.event.state or None,
            "detail": item.event.detail,
            "url": item.event.url,
        },
    )
    return {**paged, "start": iso(first), "end": iso(last)}


def get_entry(uid: str) -> EntryRecord:
    return serialize_entry(ENTRY.record(uid))


def upcoming(entry: Entry, *, count: int = 5, today: date | None = None) -> tuple[date, ...]:
    """The next days the entry falls on, from today."""

    first = today or timezone.localdate()
    found: list[date] = []
    for day in _starts(entry):
        if (entry.repeat_until and day > entry.repeat_until) or len(found) >= count:
            break
        if day + timedelta(days=_span_days(entry)) >= first:
            found.append(day)
        if not entry.repeat:
            break
    return tuple(found)


def when_label(entry: Entry) -> str:
    """When an entry is, as a person says it: "Wed, Sep 30 · 3:00 PM – 4:00 PM"."""

    if entry.ends_on and entry.ends_on != entry.starts_on:
        days = when_range(entry.starts_on, entry.ends_on)
    else:
        days = f"{weekday(entry.starts_on, short=True)}, {when_day(entry.starts_on)}"
    times = [clock(datetime.combine(entry.starts_on, at)) for at in (entry.starts_at, entry.ends_at) if at]
    return str(dotted(days, " – ".join(times if entry.starts_at else ())))


class EntryRecord(TypedDict):
    """One of your own events, as its command writes it."""

    uid: Annotated[str, Describe("The event's id, which reading it, changing it and deleting it each take.")]
    title: CalendarEntryTitle
    # A day is read back as its ISO text, which the command's date type does not hold.
    starts_on: Annotated[str, Describe("The day it starts, an ISO 8601 date.")]
    ends_on: Annotated[
        str | None, Describe("The day it ends, an ISO 8601 date; null for one that ends the day it starts.")
    ]
    starts_at: Annotated[str | None, Describe("The time it starts, as `HH:MM`; null for one that takes the whole day.")]
    ends_at: Annotated[str | None, Describe("The time it ends, as `HH:MM`; null for none.")]
    location: CalendarEntryLocation
    notes: Notes
    repeat: CalendarEntryRepeat
    repeat_label: Annotated[str, Describe("How it repeats, in words, such as `Every 2 weeks on Mon`; empty for once.")]
    interval: CalendarEntryInterval
    weekdays: CalendarEntryWeekdays
    repeat_until: Annotated[str | None, Describe("The last day it repeats, an ISO 8601 date; null for no last day.")]
    about: CalendarEntryAbout
    url: Annotated[str, Describe("Its day on HQ's calendar, a path.")]
    updated_at: UpdatedAt


class EntrySaved(TypedDict):
    """The calendar entry as saved, and whether the call created it."""

    ok: Literal[True]
    created: Created
    entry: EntryRecord
    message: CallMessage
