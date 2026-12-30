"""The calendar: a month of every source, a day of everything, and the operator's own events."""

from collections.abc import Sequence
from datetime import date
from typing import Any, override
from uuid import UUID

from django.shortcuts import get_object_or_404
from django.urls import reverse_lazy
from django.utils import timezone
from django.views import View
from django.views.generic import CreateView, DeleteView, TemplateView, UpdateView

from hq.domains.calendars import feeds
from hq.domains.calendars.services import calendar_choices, repeat_label, upcoming, when_label
from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.calendar import FEED_KIND
from hq.platform.application.action_links import Press, read_now
from hq.platform.application.calendar import (
    CHOOSE_SOURCE,
    CalendarDayView,
    SourceView,
    calendar_day,
    calendar_month,
    month_of,
    month_url,
)
from hq.platform.application.capabilities import capability_title
from hq.platform.application.forms import mark
from hq.platform.application.labels import Listed, dotted
from hq.platform.application.moments import stamp_day, when, when_day, when_range
from hq.platform.application.page_body import Empty, Notice, Section, Split, Words
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.pieces import Partial
from hq.platform.application.record_pages import RecordPageMixin
from hq.platform.application.references import reference_of
from hq.platform.application.security import Capability, web_principal
from hq.platform.application.short_lists import short_list
from hq.platform.application.tables import Cell, DataTable, Piece
from hq.platform.core.included_parts import MONTH_GRID
from hq.platform.core.writes import (
    CapabilityDeleteMixin,
    CapabilityFormMixin,
    CommandFormPage,
    CommandPress,
    RecordWrite,
)
lazy from hq.platform.application.cadence import ControllerSweepCommand

from .models import Entry

# What makes a new event, its form and its command.
CREATE = "calendar.entry.create"
UPDATE = "calendar.entry.update"
DELETE = "calendar.entry.delete"

CALENDAR_TRAIL = (("Calendar", reverse_lazy("calendar:month")),)


class CalendarView(PageMixin, TemplateView):
    # The calendar is personal, so reading it is a grant of its own, never READ.
    required_capability = Capability.READ_CALENDAR
    page_title = "Calendar"

    def _selected(self) -> date | None:
        return stamp_day(self.request.GET.get("day", ""))

    @override
    def get_page_actions(self):
        day = self._selected() or timezone.localdate()
        return (
            PageAction.of(Press(CREATE, given={"on": day.isoformat()}), primary=True),
            PageAction.of(Press(feeds.ADD)),
        )

    def _month(self) -> Split:
        """The month and what stands beside it, turned in place."""

        today, opened = timezone.localdate(), self._selected()
        month = month_of(self.request.GET.get("month"), today)
        if opened and "month" not in self.request.GET:
            month = opened.replace(day=1)
        reader, choices = web_principal(self.request.user), calendar_choices(self.request.user)
        calendar = calendar_month(month, reader=reader, choices=choices, today=today)
        nav = {
            "unit": "month",
            "previous": month_url(calendar.previous, opened),
            "today": month_url(today.replace(day=1), today),
            "current": calendar.is_current,
            "next": month_url(calendar.next, opened),
            "hotkeys": True,
        }
        return Split(
            Section(
                "",
                Piece(Partial.MONTH_GRID, {"calendar": calendar, "selected": opened}, words=MONTH_GRID.about),
                id="calendar",
                turns=True,
                moment=calendar.month,
                when="month",
                aside=_turning(nav),
            ),
            (
                *(
                    (self._day(calendar_day(opened, reader=reader, choices=choices, today=today), calendar.url),)
                    if opened
                    else ()
                ),
                Section("Upcoming", _upcoming(calendar), counted=False),
                Section(
                    "Calendars",
                    tuple(
                        Section(group, _sources(sources)) if group else _sources(sources)
                        for group, sources in calendar.groups
                    ),
                    id="calendar-sources",
                ),
            ),
        )

    regions = frozendict({"calendar": _month})

    @override
    def body(self):
        return (self.region("calendar"),)

    def _day(self, day: CalendarDayView, closes: str) -> Section:
        """The open day: the entry opened there, then its events by source."""

        nav = {
            "unit": "day",
            "previous": day.previous_url,
            "next": day.next_url,
            "close": closes,
        }
        parts = (
            self._entry(day.day),
            *(
                Section(source.label, listed, counted=False, aside=_swatch(source))
                for source, listed in _listed(day, opened=self.request.GET.get("entry", ""))
            ),
        )
        held = tuple(part for part in parts if part is not None)
        return Section(
            day.name,
            (
                *(held or (Empty("Nothing on this day."),)),
                Piece(Partial.CALENDAR_ADD, {"url": day.new_entry_url}, words=""),
            ),
            id="day-panel",
            moment=day.day,
            when="day",
            aside=_turning(nav),
        )

    def _entry(self, day: date) -> Section | None:
        """The entry opened on its day: what it is, and what can be done to it."""

        uid = self.request.GET.get("entry", "")
        entry = Entry.objects.filter(uid=uid).first() if _is_uuid(uid) else None
        if entry is None:
            return None
        about = reference_of(entry, "about", principal=web_principal(self.request.user))
        ahead = [each for each in upcoming(entry, count=4) if each != day][:3] if entry.repeat else ()
        return Section(
            entry.title,
            (
                Cell(when_label(entry)),
                Cell.saying(dotted(entry.location, repeat_label(entry))),
                Cell(f"About {about.kind_label.lower()}", parts=Listed(Cell.of(about), join="spaced"))
                if about
                else Cell(),
                Cell(
                    "Next",
                    muted=True,
                    parts=dotted(*(Cell(when_day(each), month_url(each.replace(day=1), each)) for each in ahead)),
                )
                if ahead
                else Cell(),
                Words(entry.notes),
            ),
            id="day-entry",
            presses=(PageAction.of(Press(UPDATE, str(entry.uid))), PageAction.of(Press(DELETE, str(entry.uid)))),
        )


def _turning(nav: dict[str, Any]) -> Cell:
    return Cell(piece=Piece(Partial.CALENDAR_NAV, nav, words=""))


def _swatch(source: SourceView) -> Cell:
    return Cell(piece=Piece(Partial.CALENDAR_SWATCH, {"source": source}, words=""))


def _sources(sources: tuple[SourceView, ...]) -> Piece:
    return Piece(Partial.CALENDAR_SOURCES, {"sources": sources}, words="Calendars")


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def _upcoming(calendar) -> DataTable:
    """What is ahead in the month shown: each title in full beside its day,
    which a narrow grid cannot spell out."""

    rows = []
    for placed in calendar.upcoming:
        event = placed.event
        day = max(event.first_day, calendar.today)
        named = Cell(event.title).leading_to(event.url or month_url(day.replace(day=1), day))
        rows.append((named, when(event.starts) if event.timed else when_day(day)))
    return short_list("Upcoming", rows)


def _listed(day: CalendarDayView, *, opened: str = "") -> tuple[tuple[SourceView, DataTable], ...]:
    """The day's events by source; the one opened above them is not listed again."""

    found = (
        (
            source,
            short_list(
                source.label,
                (
                    (
                        Cell(event.title).leading_to(event.url).beside(event.detail),
                        event.time_label or (when_range(event.first_day, event.last_day) if event.span else ""),
                    )
                    for event in events
                    if not (opened and event.id.startswith(f"{opened}:"))
                ),
            ),
        )
        for source, events in day.groups
    )
    return tuple(each for each in found if each[1].rows)


class CalendarSourceView(CommandPress):
    """Check or uncheck one source, then go back to the month it was chosen on."""

    required_capability = Capability.READ_CALENDAR
    submits = CHOOSE_SOURCE
    success_url_name = "calendar:month"


# Events a subscribed calendar's page lists, from today on.
FEED_AHEAD = 50


class FeedView(PageMixin, TemplateView):
    """One subscribed calendar: when its feed was last read, why a read
    failed, and its events ahead."""

    required_capability = Capability.READ_CALENDAR
    page_trail = CALENDAR_TRAIL

    @property
    def subscription(self) -> ManagedResource:
        found = getattr(self, "_subscription", None)
        if found is None:
            found = get_object_or_404(ManagedResource, key=self.kwargs["key"], kind=feeds.SUBSCRIPTION_KIND)
            self._subscription = found
        return found

    @override
    def get_page_title(self):
        return str(self.subscription.spec.get("name", "")) or self.subscription.key

    @override
    def get_page_actions(self):
        key = self.subscription.key
        return (
            PageAction.of(read_now(ControllerSweepCommand(kinds=(FEED_KIND,))), primary=True),
            PageAction.of(Press(feeds.RENAME, key)),
            PageAction.of(Press(feeds.REMOVE, key)),
        )

    @override
    def body(self):
        standing = feeds.standing_of(self.subscription)
        read_at = standing["reading"].observed_at
        events = feeds.held_events(self.subscription, today=timezone.localdate(), limit=FEED_AHEAD)
        return (
            *((Notice("Read failed", standing["failure"]),) if standing["failure"] else ()),
            Section(
                "Ahead",
                short_list(
                    "",
                    (
                        (
                            Cell(event.title or event.uid).leading_to(event.url).beside(event.location),
                            when(event.starts_at) if event.starts_at else when_range(event.starts_on, event.last_on),
                        )
                        for event in events
                    ),
                    empty="No upcoming events." if read_at else "Not read yet.",
                ),
                aside=Cell.reading(at=read_at),
            ),
        )


class EntryPage(PageMixin):
    required_capability = Capability.READ_CALENDAR
    model = Entry
    slug_field = "uid"
    slug_url_kwarg = "uid"

    page_trail = CALENDAR_TRAIL


class EntryWrite(RecordWrite):
    """How an event's write names it."""

    result_key = "entry"
    identity_attr = "uid"


class EntryFormPage(EntryWrite, CommandFormPage, EntryPage, CapabilityFormMixin):
    """An event's form, said as its command's page says it: a day, then the rest if it applies."""

    creates = CREATE
    updates = UPDATE
    listed_route = "calendar:month"
    field_order = (
        "title",
        "starts_on",
        "ends_on",
        "starts_at",
        "ends_at",
        "location",
        "about",
        "repeat",
        "interval",
        "weekdays",
        "repeat_until",
        "notes",
    )

    @override
    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        # What the entry is and what to remember about it take the whole row.
        # The days it runs read across as one row, and the times as the next.
        for name in ("title", "notes"):
            mark(form.fields[name], wide=True)
        for name in ("starts_on", "starts_at"):
            mark(form.fields[name], starts_pair=True)
        # How it repeats is asked once it repeats.
        for name, given in (("interval", "repeat"), ("weekdays", "repeat=weekly"), ("repeat_until", "repeat")):
            mark(form.fields[name], when=given)
        form.fields["title"].widget.attrs.update(autofocus=True, placeholder="What is it?")
        return form


class EntryDetailView(RecordPageMixin, View):
    """An entry's own address opens it on the calendar, where its record's
    page is: the composed month, which reads the entry beside the days."""

    resource = "calendar"
    # Only followed.
    http_method_names: Sequence[str] = ("get", "head")


class EntryCreateView(EntryFormPage, CreateView):
    @override
    def get_page_title(self):
        return capability_title(CREATE)

    @override
    def get_initial(self):
        on = stamp_day(self.request.GET.get("on", ""))
        return {"starts_on": on or timezone.localdate()}


class EntryUpdateView(EntryFormPage, UpdateView):
    page_title = "Edit event"


class EntryDeleteView(EntryWrite, EntryPage, CapabilityDeleteMixin, DeleteView):
    deletes = DELETE
    page_title = "Delete event?"
    success_url = reverse_lazy("calendar:month")

    @override
    def consequences(self):
        return (
            Cell(
                self.object.title,
                parts=dotted(
                    Cell(moment=self.object.starts_on), Cell("every occurrence") if self.object.repeat else None
                ),
            ),
        )
