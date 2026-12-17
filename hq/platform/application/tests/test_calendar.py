"""The calendar: its contract, its month, My Calendar and where it is listed."""

from datetime import date, datetime, time, timedelta
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.calendars.models import Entry
from hq.domains.calendars.services import (
    EntryCommand,
    calendar_choices,
    list_agenda,
    occurrences,
    save_entry,
    upcoming,
)
from hq.platform.application.markup_testing import all_elements, hrefs, select, text, texts, with_class
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.tests.writers import keyed
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import SignedInTestCase, operator

from ..calendar import (
    CHOOSE_SOURCE,
    CalendarEvent,
    CalendarSource,
    calendar_day,
    calendar_month,
    calendar_sources,
    month_of,
)
from ..calendar_sources import container_events, deploy_events
from ..capabilities import execute_capability
from ..deletion import DeleteCommand, delete_calendar_entry
from ..domains import Domain, domain_navigation, host_domains
from ..history import CONTAINERS, DEPLOYS, Moment
from ..moments import when_day
from ..plugins import NavigationItem, PluginIntegration
from ..security import (
    Capability,
    agent_principal,
    cli_principal,
    web_principal,
)

TODAY = date(2026, 10, 14)


def _domain(sources, *, id="example.domain", label="Example", navigation=()):
    return Domain(
        id=id,
        label=label,
        origin="extension",
        navigation=navigation,
        integration=PluginIntegration(calendars=lambda: sources),
    )


def _with(*domains):
    """The host's domains plus these, as the calendar composes them."""

    return mock.patch("hq.platform.application.domains.all_domains", return_value=(*host_domains(), *domains))


def _source(id, events, **kwargs):
    return CalendarSource(id=id, label=id.split(".")[-1].title(), events=lambda first, last: events, **kwargs)


class ContractTests(TestCase):
    def test_an_event_refuses_what_cannot_be_drawn(self):
        aware = datetime(2026, 10, 1, 9, tzinfo=timezone.get_current_timezone())
        for kwargs in (
            {"id": "", "title": "x", "starts": TODAY},
            {"id": "a", "title": "x", "starts": TODAY, "state": "maybe"},
            {"id": "a", "title": "x", "starts": datetime(2026, 10, 1, 9)},  # noqa: DTZ001 - a naive start is refused
            {"id": "a", "title": "x", "starts": TODAY, "ends": TODAY - timedelta(days=1)},
            {"id": "a", "title": "x", "starts": TODAY, "ends": aware},
            {"id": "a", "title": "x", "starts": TODAY, "ends": TODAY + timedelta(days=3), "mark": True},
        ):
            with self.subTest(**{k: str(v) for k, v in kwargs.items()}), self.assertRaises(ValueError):
                CalendarEvent(**kwargs)

    @override_settings(SEVERINO_STRICT_PRINT=False)
    def test_on_a_served_page_what_a_source_read_is_drawn_at_its_start(self):
        aware = datetime(2026, 10, 15, 9, tzinfo=timezone.get_current_timezone())
        odd = lambda first, last: (  # noqa: E731
            CalendarEvent("a", "Trip", TODAY, TODAY - timedelta(days=1)),
            CalendarEvent("b", "Call", datetime(2026, 10, 14, 9)),  # noqa: DTZ001 - a naive start, as a source read it
            CalendarEvent("c", "Visit", TODAY, aware),
            CalendarEvent("d", "Dot", TODAY, TODAY + timedelta(days=3), mark=True),
            CalendarEvent("e", "Maybe", TODAY, state="maybe"),
        )
        with self.assertLogs("severino.print", "ERROR"), _with(_domain([CalendarSource("example.odd", "Odd", odd)])):
            day = calendar_day(TODAY, today=TODAY)
        (drawn,) = (events for view, events in day.groups if view.id == "example.odd")
        self.assertEqual(
            sorted(event.title for event in drawn if event.covers(TODAY) and not event.span),
            ["Call", "Dot", "Maybe", "Trip", "Visit"],
        )

    def test_an_end_is_exclusive_as_in_icalendar(self):
        span = CalendarEvent("a", "Trip", TODAY, TODAY + timedelta(days=3))
        self.assertEqual((span.first_day, span.last_day, span.span), (TODAY, TODAY + timedelta(days=2), True))
        zone = timezone.get_current_timezone()
        late = CalendarEvent(
            "b",
            "Late",
            datetime.combine(TODAY, time(22), zone),
            datetime.combine(TODAY + timedelta(days=1), time(0), zone),
        )
        self.assertFalse(late.span)
        self.assertEqual(late.time_label, "10:00\xa0PM")

    def test_a_link_is_hqs_own_path_or_a_web_address(self):
        self.assertEqual(CalendarEvent("a", "x", TODAY, url="/calendar/").url, "/calendar/")
        self.assertEqual(CalendarEvent("a", "x", TODAY, url="javascript:alert(1)").url, "")

    def test_a_source_names_whose_it_is(self):
        for bad in ("calendar", "Example.Sessions", "example.", "example sessions"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                CalendarSource(id=bad, label="x", events=lambda first, last: ())
        with self.assertRaises(ValueError):
            CalendarSource(id="a.b", label="x", events=lambda first, last: (), slot=11)

    def test_a_month_parameter_falls_back_to_this_month(self):
        self.assertEqual(month_of("2026-02", TODAY), date(2026, 2, 1))
        for bad in ("", "2026", "2026-13", "x-y", None):
            with self.subTest(bad=bad):
                self.assertEqual(month_of(bad, TODAY), date(2026, 10, 1))


class MonthTests(TestCase):
    def test_upcoming_is_what_is_still_ahead_in_order(self):
        events = [
            CalendarEvent("past", "Past", TODAY - timedelta(days=2)),
            CalendarEvent("trip", "Trip", TODAY - timedelta(days=1), TODAY + timedelta(days=2)),
            CalendarEvent("later", "Later", TODAY + timedelta(days=3)),
            CalendarEvent("dot", "Deploy", TODAY + timedelta(days=1), mark=True),
            *(CalendarEvent(f"many-{n}", f"Many {n}", TODAY + timedelta(days=4)) for n in range(10)),
        ]
        with _with(_domain([_source("example.ahead", events)])):
            month = calendar_month(TODAY.replace(day=1), today=TODAY)

        ids = [placed.event.id for placed in month.upcoming]
        # An event under way is still ahead; a past one and a dot are not listed.
        self.assertEqual(ids[:2], ["trip", "later"])
        self.assertNotIn("past", ids)
        self.assertNotIn("dot", ids)
        self.assertEqual(len(ids), 8, "the next week or two, not a second grid")

    def test_six_sunday_first_weeks_with_today_and_the_past(self):
        with _with():
            month = calendar_month(date(2026, 10, 1), today=TODAY)
        self.assertEqual(len(month.weeks), 6)
        self.assertEqual(month.weeks[0][0].day, date(2026, 9, 27))
        cells = [cell for week in month.weeks for cell in week]
        self.assertEqual([cell.day for cell in cells if cell.today], [TODAY])
        self.assertTrue(next(cell for cell in cells if cell.day == date(2026, 10, 13)).past)
        self.assertFalse(next(cell for cell in cells if cell.day == date(2026, 9, 30)).in_month)
        self.assertEqual((month.previous, month.next), (date(2026, 9, 1), date(2026, 11, 1)))

    def test_a_month_heads_its_columns_names_its_first_days_and_links_to_itself(self):
        with _with():
            month = calendar_month(date(2026, 10, 1), today=TODAY)
        cells = {cell.day: cell for week in month.weeks for cell in week}

        self.assertEqual(month.weekdays[0], ("Sun", "Sunday"))
        self.assertEqual(month.weekdays[-1], ("Sat", "Saturday"))
        self.assertEqual([cells[date(2026, 10, 1)].month_of, cells[date(2026, 11, 1)].month_of], ["Oct", "Nov"])
        self.assertEqual(cells[date(2026, 10, 2)].month_of, "")
        self.assertEqual(month.url, f"{reverse('calendar:month')}?month=2026-10")

    def test_a_span_keeps_its_lane_across_the_week(self):
        trip = CalendarEvent("trip", "Trip", date(2026, 10, 12), date(2026, 10, 16))
        short = CalendarEvent("short", "Short", date(2026, 10, 14), date(2026, 10, 16))
        with _with(_domain([_source("example.spans", [trip, short])])):
            month = calendar_month(date(2026, 10, 1), today=TODAY)
        week = next(week for week in month.weeks if week[0].day == date(2026, 10, 11))
        monday, tuesday, wednesday = week[1], week[2], week[3]
        self.assertEqual(monday.lanes[0].placed.event.id, "trip")
        # Titled where it starts, the bar runs its four days from there.
        self.assertTrue(monday.lanes[0].starts_here and monday.lanes[0].ends_here)
        self.assertEqual((monday.lanes[0].reach, tuesday.lanes[0].reach), (4, 0))
        self.assertEqual(wednesday.lanes[0].placed.event.id, "trip")
        self.assertEqual(wednesday.lanes[1].placed.event.id, "short")
        self.assertIsNone(tuesday.lanes[1])
        # A span carried into a new week is titled again on its first day there.
        later = CalendarEvent("long", "Long", date(2026, 10, 16), date(2026, 10, 20))
        with _with(_domain([_source("example.spans", [later])])):
            month = calendar_month(date(2026, 10, 1), today=TODAY)
        cells = {cell.day: cell for week in month.weeks for cell in week}
        friday, sunday = cells[date(2026, 10, 16)].lanes[0], cells[date(2026, 10, 18)].lanes[0]
        self.assertEqual((friday.reach, friday.ends_here), (2, False))
        self.assertEqual((sunday.reach, sunday.starts_here, sunday.ends_here), (2, False, True))

    def test_a_busy_day_folds_and_marks_stay_dots(self):
        items = [CalendarEvent(f"i{n}", f"Item {n}", TODAY) for n in range(5)]
        marks = [CalendarEvent(f"m{n}", "Mark", TODAY, mark=True, state="done") for n in range(3)]
        with _with(_domain([_source("example.busy", [*items, *marks])])):
            cell = next(
                cell
                for week in calendar_month(date(2026, 10, 1), today=TODAY).weeks
                for cell in week
                if cell.day == TODAY
            )
        self.assertEqual((len(cell.items), cell.more, len(cell.marks)), (3, 2, 3))

    def test_an_unchecked_source_leaves_the_grid_but_not_the_day(self):
        event = CalendarEvent("x", "Quiet", TODAY)
        with _with(_domain([_source("example.quiet", [event], shown=False)])):
            month = calendar_month(date(2026, 10, 1), today=TODAY)
            day = calendar_day(TODAY, today=TODAY)
            checked = calendar_month(date(2026, 10, 1), choices={"example.quiet": True}, today=TODAY)
        drawn = lambda month: [i for w in month.weeks for c in w for i in c.items]  # noqa: E731
        self.assertEqual(drawn(month), [])
        self.assertEqual([event.title for _source, events in day.groups for event in events], ["Quiet"])
        self.assertEqual(len(drawn(checked)), 1)

    def test_a_failing_source_is_said_beside_its_name_and_the_rest_still_draw(self):
        def broken(first, last):
            raise RuntimeError("down")

        fine = CalendarEvent("ok", "Fine", TODAY)
        with _with(_domain([CalendarSource("example.broken", "Broken", broken), _source("example.fine", [fine])])):
            month = calendar_month(date(2026, 10, 1), today=TODAY)
        views = {view.id: view for _group, views in month.groups for view in views}
        self.assertEqual(views["example.broken"].failure, "Could not be read just now")
        self.assertEqual(views["example.fine"].count, 1)

    def test_what_shows_by_default_is_told_apart_and_history_takes_the_rest(self):
        shown = [_source(f"example.s{n}", []) for n in range(5)]
        hidden = [_source(f"example.h{n}", [], shown=False) for n in range(3)]
        with _with(_domain([_source("example.asks", [], slot=1), *hidden, *shown])):
            groups = calendar_month(date(2026, 10, 1), today=TODAY).groups
        views = [view for _group, views in groups for view in views]
        defaults = [view.slot for view in views if view.shown]
        self.assertEqual(len(set(defaults)), len(defaults))
        self.assertEqual(next(view.slot for view in views if view.id == "example.asks"), 1)

    def test_two_domains_cannot_claim_one_source(self):
        with (
            _with(_domain([_source("example.same", [])]), _domain([_source("example.same", [])], id="other")),
            self.assertRaises(ValueError),
        ):
            calendar_sources()

    def test_a_source_keeps_the_color_it_asks_for_and_the_rest_are_dealt(self):
        with _with(_domain([_source("example.a", [], slot=3), _source("example.b", []), _source("example.c", [])])):
            groups = calendar_month(date(2026, 10, 1), today=TODAY).groups
        slots = {view.id: view.slot for _group, views in groups for view in views}
        self.assertEqual(slots["example.a"], 3)
        self.assertEqual(len({slots["example.b"], slots["example.c"], 3}), 3)


def _entry(**fields):
    defaults = {"title": "Entry", "starts_on": date(2026, 10, 1)}
    entry = Entry(**{**defaults, **fields})
    entry.full_clean()
    entry.save()
    return entry


class RepeatTests(TestCase):
    def _days(self, entry, first=date(2026, 10, 1), last=date(2026, 10, 31)):
        return list(occurrences(entry, first, last))

    def test_once(self):
        self.assertEqual(self._days(_entry()), [date(2026, 10, 1)])
        self.assertEqual(self._days(_entry(), date(2026, 11, 1), date(2026, 11, 30)), [])

    def test_daily_every_other_day_until(self):
        entry = _entry(repeat="daily", interval=2, repeat_until=date(2026, 10, 7))
        self.assertEqual(self._days(entry), [date(2026, 10, d) for d in (1, 3, 5, 7)])

    def test_weekly_on_named_days(self):
        entry = _entry(repeat="weekly", weekdays="0,2,4", starts_on=date(2026, 10, 1))
        days = self._days(entry, date(2026, 10, 1), date(2026, 10, 11))
        self.assertEqual(days, [date(2026, 10, d) for d in (2, 5, 7, 9)])

    def test_monthly_on_the_31st_skips_short_months(self):
        entry = _entry(repeat="monthly", starts_on=date(2026, 1, 31))
        self.assertEqual(
            self._days(entry, date(2026, 1, 1), date(2026, 5, 31)),
            [date(2026, 1, 31), date(2026, 3, 31), date(2026, 5, 31)],
        )

    def test_yearly_on_the_29th_of_february_waits_for_a_leap_year(self):
        entry = _entry(repeat="yearly", starts_on=date(2024, 2, 29))
        self.assertEqual(self._days(entry, date(2025, 1, 1), date(2028, 12, 31)), [date(2028, 2, 29)])

    def test_a_multi_day_occurrence_reaching_into_the_window_counts(self):
        entry = _entry(starts_on=date(2026, 9, 29), ends_on=date(2026, 10, 2))
        self.assertEqual(self._days(entry), [date(2026, 9, 29)])

    def test_upcoming_starts_from_today(self):
        entry = _entry(repeat="weekly", starts_on=date(2026, 10, 1))
        self.assertEqual(upcoming(entry, count=2, today=TODAY), (date(2026, 10, 15), date(2026, 10, 22)))

    def test_what_an_entry_cannot_say(self):
        for fields in (
            {"title": " "},
            {"ends_on": date(2026, 9, 1)},
            {"ends_at": time(10)},
            {"starts_at": time(10), "ends_at": time(9)},
            {"weekdays": "1"},
            {"repeat": "weekly", "weekdays": "7"},
            {"repeat_until": date(2026, 12, 1)},
            {"repeat": "daily", "interval": 0},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                _entry(**fields)


class WriteTests(TestCase):
    def test_an_entry_is_audited_and_attributed(self):
        result = save_entry(
            EntryCommand(title="Dentist", starts_on=TODAY, starts_at=time(15)), principal=cli_principal()
        )
        self.assertTrue(result["created"])
        self.assertTrue(AuditLog.objects.filter(object_type="Calendar entry", action=AuditLog.Action.CREATED).exists())
        agenda = list_agenda(start=TODAY, days=1)
        self.assertIn("Dentist", [item["title"] for item in agenda["items"]])

    def test_an_entry_repeating_every_few_of_any_unit_is_written(self):
        principal = web_principal(operator(username="calendar-writer"))
        for repeat in ("daily", "weekly", "monthly", "yearly"):
            with self.subTest(repeat=repeat):
                result = execute_capability(
                    "calendar.entry.create",
                    keyed({"title": "Example", "starts_on": "2000-01-01", "repeat": repeat, "interval": 2}),
                    principal=principal,
                )

                self.assertTrue(result["ok"], result)
                self.assertIn("2", result["entry"]["repeat_label"])

    def test_removing_needs_the_entry_named_again(self):
        entry = _entry()
        with self.assertRaises(ValidationError):
            delete_calendar_entry(DeleteCommand(confirm="other"), principal=cli_principal(), current_key=str(entry.uid))
        delete_calendar_entry(
            DeleteCommand(confirm=str(entry.uid)), principal=cli_principal(), current_key=str(entry.uid)
        )
        self.assertFalse(Entry.objects.exists())

    def test_an_agent_has_the_calendar_only_where_its_grant_names_it(self):
        writer = agent_principal("example-agent", "mcp", frozenset({"read", "write_expenses"}))
        self.assertFalse(writer.permits(Capability.READ_CALENDAR))
        self.assertFalse(writer.permits(Capability.WRITE_CALENDAR))
        agent = agent_principal("example-agent", "mcp", frozenset({"read", "read_calendar", "write_calendar"}))
        self.assertTrue(agent.permits(Capability.WRITE_CALENDAR))
        self.assertFalse(agent.permits("write_expenses"))
        self.assertFalse(agent.permits(Capability.DELETE_CALENDAR))

    def test_choices_are_per_person_and_name_a_real_source(self):
        user = operator(username="calendar-chooser")
        other = operator(username="calendar-other")
        principal = web_principal(user)

        chosen = execute_capability(
            CHOOSE_SOURCE, keyed({"source": "history.deploys", "shown": True}), principal=principal
        )

        self.assertEqual(chosen["choices"], {"history.deploys": True})
        self.assertEqual((calendar_choices(user), calendar_choices(other)), ({"history.deploys": True}, {}))
        unknown = execute_capability(CHOOSE_SOURCE, keyed({"source": "no.such", "shown": False}), principal=principal)
        self.assertEqual(unknown["error"]["code"], "not_found")


class HistorySourceTests(SimpleTestCase):
    """Each deploy and container start in the window is a finished event of its own."""

    def _events(self, source, moments):
        def external(sources, *, since, until):
            asked.append((set(sources), since, until))
            return moments

        asked = []
        with mock.patch("hq.platform.application.calendar_sources.external", external):
            events = source.__wrapped__(TODAY, TODAY)
        return events, asked

    def test_a_deploy_is_known_by_its_page_or_else_its_time(self):
        at = datetime.combine(TODAY, time(9), tzinfo=timezone.get_current_timezone())
        moments = [
            Moment(at=at, source=DEPLOYS, title="Deploy hq", url="https://example.com/runs/1"),
            Moment(at=at, source=DEPLOYS, title="Deploy hq"),
        ]
        events, asked = self._events(deploy_events, moments)

        self.assertEqual(
            [event.id for event in events], ["deploy:https://example.com/runs/1", f"deploy:{at.isoformat()}"]
        )
        self.assertEqual({event.state for event in events}, {"done"})
        self.assertEqual(asked[0][0], {DEPLOYS})
        self.assertEqual(asked[0][2] - asked[0][1], timedelta(days=1))

    def test_a_container_start_is_known_by_its_name_and_time(self):
        at = datetime.combine(TODAY, time(9), tzinfo=timezone.get_current_timezone())
        moments = [
            Moment(at=at, source=CONTAINERS, title="example-web", detail="restarted"),
            Moment(at=at + timedelta(hours=1), source=CONTAINERS, title="example-web"),
        ]
        events, asked = self._events(container_events, moments)

        self.assertEqual(len({event.id for event in events}), 2)
        first = events[0]
        self.assertEqual((first.title, first.starts, first.detail), ("example-web", at, "restarted"))
        self.assertEqual(asked[0][0], {CONTAINERS})


class PlacementTests(SimpleTestCase):
    def test_the_calendar_sits_beside_the_dashboard_until_an_extension_places_it(self):
        with _with():
            routes = [(item.route, item.group) for item in domain_navigation()]
        self.assertIn(("calendar:month", ""), routes)

        placed = _domain([], navigation=(NavigationItem("Calendar", "calendar:month", "calendar", 10, "Example"),))
        with _with(placed):
            calendar = [item for item in domain_navigation() if item.route == "calendar:month"]
        self.assertEqual([(item.group, item.order) for item in calendar], [("Example", 10)])


class PageTests(SignedInTestCase):
    def test_upcoming_spells_out_each_title_beside_its_day(self):
        _entry(title="Renew the example.com certificate before it lapses", starts_on=timezone.localdate())

        response = self.client.get(reverse("calendar:month"))

        (upcoming,) = select(response, "aria-labelledby", "upcoming-heading")
        self.assertIn("Renew the example.com certificate before it lapses", upcoming.words)

    def test_the_month_the_day_and_an_entry_link_together(self):
        entry = _entry(title="Dentist", starts_on=timezone.localdate())
        response = self.client.get(reverse("calendar:month"), {"day": timezone.localdate().isoformat()})
        self.assertIn("Dentist", text(response))
        self.assertIn(entry.get_absolute_url(), hrefs(response))
        self.assertTrue(select(response, "data-hotkey", "t"))
        self.assertIn("Add an event", text(response))
        self.assertNotIn("My Calendar", text(response))
        # An entry opens beside its day: once, with what can be done to it.
        opened = self.client.get(entry.get_absolute_url())
        self.assertEqual([heading.words for heading in select(opened, "id", "day-entry-heading")], ["Dentist"])
        self.assertIn(reverse("calendar:entry_edit", args=[entry.uid]), hrefs(opened))
        (panel,) = select(opened, "id", "day-panel")
        self.assertEqual(panel.words.count("Dentist"), 1)
        # The entry's own route redirects to it beside its day.
        self.assertRedirects(
            self.client.get(reverse("calendar:entry", args=[entry.uid])),
            entry.get_absolute_url(),
            fetch_redirect_response=False,
        )

    def test_the_day_panel_writes_its_days_as_hq_writes_a_day(self):
        """A day there never breaks inside itself ("Oct" over "14")."""

        today = timezone.localdate()
        entry = _entry(title="Standup", starts_on=today, repeat=Entry.Repeat.WEEKLY)

        (panel,) = select(self.client.get(entry.get_absolute_url()), "id", "day-panel")

        for day in (today, today + timedelta(weeks=1)):
            self.assertIn(when_day(day), panel.chunks)

    def test_each_calendar_says_what_it_shows_on_the_page(self):
        response = self.client.get(reverse("calendar:month"))

        # Under its name, where a phone can read it; the operator's own events lead under no heading.
        (note,) = [note for note in with_class(response, "muted") if note.words.startswith("Events you")]
        source = next(element for element in reversed(note.ancestors) if element.tag == "li")
        self.assertEqual(source.words, "My events Events you or your agents added.")
        self.assertNotIn("", texts(response, "h3"))
        self.assertNotIn("My calendars", text(response))

    def test_one_label_adds_an_event(self):
        month = self.client.get(reverse("calendar:month"), {"day": timezone.localdate().isoformat()})
        form = self.client.get(reverse("calendar:entry_new"))

        self.assertEqual(text(month).count("Add an event"), 2)  # the head and the day panel
        # Both open the form on the day that is open.
        on_the_day = f"{reverse('calendar:entry_new')}?on={timezone.localdate().isoformat()}"
        self.assertEqual(hrefs(month).count(on_the_day), 2)
        self.assertEqual(texts(form, "h1"), ["Add an event"])
        self.assertIn("Add an event", [button.words for button in select(form, "type", "submit")])
        for gone in ("New entry", "Add to calendar"):
            self.assertNotIn(gone, text(month))
            self.assertNotIn(gone, text(form))

    def test_a_bar_keeps_its_height_across_the_week(self):
        """Marks share the date's row, so a dot in one cell and not the next
        cannot step a bar down where the dot is."""

        _entry(title="Trip", starts_on=timezone.localdate(), ends_on=timezone.localdate() + timedelta(days=2))
        mark = CalendarEvent("mark", "Mark", timezone.localdate(), mark=True, state="done")
        with _with(_domain([_source("example.marks", [mark])])):
            page = all_elements(self.client.get(reverse("calendar:month")))
        mark = next(element for element in page if "month-mark" in element.classes)
        cell = next(ancestor for ancestor in reversed(mark.ancestors) if ancestor.tag == "td")
        inside = [element for element in page if any(ancestor is cell for ancestor in element.ancestors)]

        def first(name):
            return next(index for index, element in enumerate(inside) if name in element.classes)

        self.assertLess(first("month-day-head"), first("month-mark"))
        self.assertLess(first("month-mark"), first("month-span"))

    def test_checking_a_source_returns_to_the_month_it_was_chosen_on(self):
        here = f"{reverse('calendar:month')}?month=2026-10"
        response = self.client.post(
            reverse("calendar:source", args=["history.deploys"]), form_keyed({"shown": "1", "next": here})
        )
        self.assertRedirects(response, here, fetch_redirect_response=False)
        response = self.client.post(
            reverse("calendar:source", args=["history.deploys"]),
            form_keyed({"shown": "1", "next": "https://evil.example/"}),
        )
        self.assertRedirects(response, reverse("calendar:month"), fetch_redirect_response=False)
        unknown = self.client.post(
            reverse("calendar:source", args=["no.such"]),
            form_keyed({"shown": "1"}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(unknown.status_code, 404)

    def test_the_form_writes_through_the_command(self):
        response = self.client.post(
            reverse("calendar:entry_new"),
            form_keyed({"title": "Haircut", "starts_on": "2026-10-17", "repeat": "", "interval": 1}),
        )
        entry = Entry.objects.get(title="Haircut")
        self.assertRedirects(response, entry.get_absolute_url(), fetch_redirect_response=False)
        response = self.client.post(
            reverse("calendar:entry_new"),
            form_keyed({"title": "Bad", "starts_on": "2026-10-17", "weekdays": ["1"], "repeat": "", "interval": 1}),
        )
        self.assertContains(response, "Choose days only for a weekly entry.", status_code=400)

    def test_a_day_of_history_opens_on_its_own(self):
        response = self.client.get(reverse("core:audit_list"), {"since": "2026-10-14", "before": "2026-10-15"})
        self.assertEqual(response.status_code, 200)
