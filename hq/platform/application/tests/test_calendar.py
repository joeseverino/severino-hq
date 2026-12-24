"""The calendar: its contract, its month, My Calendar and where it is listed."""

from datetime import date, datetime, time, timedelta
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.calendars.models import Entry
from hq.domains.calendars.services import (
    calendar_choices,
    occurrences,
    upcoming,
)
from hq.platform.application.markup_testing import hrefs, select
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.tests.writers import keyed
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
from ..plugins import NavigationItem, PluginIntegration
from ..security import (
    Capability,
    agent_principal,
    cli_principal,
    web_principal,
)

TODAY = date(2026, 10, 14)
READER = cli_principal()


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


def _month(*domains, **kwargs):
    with _with(*domains):
        month = calendar_month(date(2026, 10, 1), today=TODAY, **kwargs, reader=READER)
    return month, {cell.day: cell for week in month.weeks for cell in week}


class ContractTests(TestCase):
    def test_what_cannot_be_drawn_is_refused_as_it_is_made(self):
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
        # A source names whose it is, in a slot the palette has.
        for kwargs in (
            *({"id": bad} for bad in ("calendar", "Example.Sessions", "example.")),
            {"id": "a.b", "slot": 11},
        ):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                CalendarSource(label="x", events=lambda first, last: (), **kwargs)
        same = [_source("example.same", [])]
        with _with(_domain(same), _domain(same, id="other")), self.assertRaises(ValueError):
            calendar_sources()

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
            day = calendar_day(TODAY, today=TODAY, reader=READER)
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
            month = calendar_month(TODAY.replace(day=1), today=TODAY, reader=READER)

        ids = [placed.event.id for placed in month.upcoming]
        # An event under way is still ahead; a past one and a dot are not listed.
        self.assertEqual(ids[:2], ["trip", "later"])
        self.assertNotIn("past", ids)
        self.assertNotIn("dot", ids)
        self.assertEqual(len(ids), 8, "the next week or two, not a second grid")

    def test_a_month_is_six_sunday_first_weeks_naming_its_first_days(self):
        month, cells = _month()

        self.assertEqual((len(month.weeks), len(cells), min(cells)), (6, 42, date(2026, 9, 27)))
        self.assertEqual((month.weekdays[0], month.weekdays[-1]), (("Sun", "Sunday"), ("Sat", "Saturday")))
        self.assertEqual([day for day, cell in cells.items() if cell.today], [TODAY])
        self.assertTrue(cells[date(2026, 10, 13)].past)
        self.assertFalse(cells[date(2026, 9, 30)].in_month)
        self.assertEqual((month.previous, month.next), (date(2026, 9, 1), date(2026, 11, 1)))
        self.assertEqual(
            {day: cell.month_of for day, cell in cells.items() if cell.month_of and day.day == 1},
            {date(2026, 10, 1): "Oct", date(2026, 11, 1): "Nov"},
        )
        self.assertEqual(month.url, f"{reverse('calendar:month')}?month=2026-10")

    def test_a_span_keeps_its_lane_across_the_week(self):
        trip = CalendarEvent("trip", "Trip", date(2026, 10, 12), date(2026, 10, 16))
        short = CalendarEvent("short", "Short", date(2026, 10, 14), date(2026, 10, 16))
        _, cells = _month(_domain([_source("example.spans", [trip, short])]))
        monday, tuesday, wednesday = (cells[date(2026, 10, day)] for day in (12, 13, 14))
        self.assertEqual(monday.lanes[0].placed.event.id, "trip")
        # Titled where it starts, the bar runs its four days from there.
        self.assertTrue(monday.lanes[0].starts_here and monday.lanes[0].ends_here)
        self.assertEqual((monday.lanes[0].reach, tuesday.lanes[0].reach), (4, 0))
        self.assertEqual(wednesday.lanes[0].placed.event.id, "trip")
        self.assertEqual(wednesday.lanes[1].placed.event.id, "short")
        self.assertIsNone(tuesday.lanes[1])
        # A span carried into a new week is titled again on its first day there.
        later = CalendarEvent("long", "Long", date(2026, 10, 16), date(2026, 10, 20))
        _, cells = _month(_domain([_source("example.spans", [later])]))
        friday, sunday = cells[date(2026, 10, 16)].lanes[0], cells[date(2026, 10, 18)].lanes[0]
        self.assertEqual((friday.reach, friday.ends_here), (2, False))
        self.assertEqual((sunday.reach, sunday.starts_here, sunday.ends_here), (2, False, True))

    def test_a_busy_day_folds_and_marks_stay_dots(self):
        items = [CalendarEvent(f"i{n}", f"Item {n}", TODAY) for n in range(5)]
        marks = [CalendarEvent(f"m{n}", "Mark", TODAY, mark=True, state="done") for n in range(3)]
        cell = _month(_domain([_source("example.busy", [*items, *marks])]))[1][TODAY]
        self.assertEqual((len(cell.items), cell.more, len(cell.marks)), (3, 2, 3))

    def test_an_unchecked_source_leaves_the_grid_but_not_the_day(self):
        quiet = _domain([_source("example.quiet", [CalendarEvent("x", "Quiet", TODAY)], shown=False)])
        with _with(quiet):
            day = calendar_day(TODAY, today=TODAY, reader=READER)

        self.assertEqual([event.title for _source, events in day.groups for event in events], ["Quiet"])
        for choices, drawn in (({}, 0), ({"example.quiet": True}, 1)):
            with self.subTest(choices):
                _, cells = _month(quiet, choices=choices)
                self.assertEqual(sum(len(cell.items) for cell in cells.values()), drawn)

    def test_a_failing_source_is_said_beside_its_name_and_the_rest_still_draw(self):
        def broken(first, last):
            raise RuntimeError("down")

        fine = CalendarEvent("ok", "Fine", TODAY)
        month, _ = _month(
            _domain([CalendarSource("example.broken", "Broken", broken), _source("example.fine", [fine])])
        )
        views = {view.id: view for _group, views in month.groups for view in views}
        self.assertEqual(views["example.broken"].failure, "Could not be read just now")
        self.assertEqual(views["example.fine"].count, 1)

    def test_a_source_keeps_the_color_it_asks_for_and_what_shows_by_default_is_told_apart(self):
        shown = [_source(f"example.s{n}", []) for n in range(5)]
        hidden = [_source(f"example.h{n}", [], shown=False) for n in range(3)]
        month, _ = _month(_domain([_source("example.asks", [], slot=1), *hidden, *shown]))
        views = {view.id: view for _group, views in month.groups for view in views}
        defaults = [view.slot for view in views.values() if view.shown]

        self.assertEqual(len(set(defaults)), len(defaults))
        self.assertEqual(views["example.asks"].slot, 1)


def _entry(**fields):
    defaults = {"title": "Entry", "starts_on": date(2026, 10, 1)}
    entry = Entry(**{**defaults, **fields})
    entry.full_clean()
    entry.save()
    return entry


class RepeatTests(TestCase):
    def test_an_entry_falls_on_the_days_its_repeat_says(self):
        october = date(2026, 10, 1), date(2026, 10, 31)
        for fields, (first, last), days in (
            ({}, october, [date(2026, 10, 1)]),
            ({}, (date(2026, 11, 1), date(2026, 11, 30)), []),
            (
                {"repeat": "daily", "interval": 2, "repeat_until": date(2026, 10, 7)},
                october,
                [date(2026, 10, day) for day in (1, 3, 5, 7)],
            ),
            (
                {"repeat": "weekly", "weekdays": "0,2,4"},
                (date(2026, 10, 1), date(2026, 10, 11)),
                [date(2026, 10, day) for day in (2, 5, 7, 9)],
            ),
            # The 31st skips a short month, and February 29 waits for a leap year.
            (
                {"repeat": "monthly", "starts_on": date(2026, 1, 31)},
                (date(2026, 1, 1), date(2026, 5, 31)),
                [date(2026, 1, 31), date(2026, 3, 31), date(2026, 5, 31)],
            ),
            (
                {"repeat": "yearly", "starts_on": date(2024, 2, 29)},
                (date(2025, 1, 1), date(2028, 12, 31)),
                [date(2028, 2, 29)],
            ),
            # One of several days that reaches into the window counts.
            ({"starts_on": date(2026, 9, 29), "ends_on": date(2026, 10, 2)}, october, [date(2026, 9, 29)]),
        ):
            with self.subTest(**fields):
                self.assertEqual(list(occurrences(_entry(**fields), first, last)), days)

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
    def test_removing_needs_the_entry_named_again(self):
        entry = _entry()
        with self.assertRaises(ValidationError):
            delete_calendar_entry(DeleteCommand(confirm="other"), principal=cli_principal(), current=entry)
        delete_calendar_entry(DeleteCommand(confirm=str(entry.uid)), principal=cli_principal(), current=entry)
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
            CHOOSE_SOURCE, keyed({"source": "history.changes", "shown": True}), principal=principal
        )

        self.assertEqual(chosen["choices"], {"history.changes": True})
        self.assertEqual((calendar_choices(user), calendar_choices(other)), ({"history.changes": True}, {}))
        unknown = execute_capability(CHOOSE_SOURCE, keyed({"source": "no.such", "shown": False}), principal=principal)
        self.assertEqual(unknown["error"]["code"], "not_found")


class HistorySourceTests(SimpleTestCase):
    def test_each_deploy_and_container_start_in_the_window_is_a_finished_event_of_its_own(self):
        at = datetime.combine(TODAY, time(9), tzinfo=timezone.get_current_timezone())
        later = at + timedelta(hours=1)
        run = "https://example.com/runs/1"
        for source, read, moments, ids in (
            # A deploy is known by its page, or else its time.
            (
                deploy_events,
                DEPLOYS,
                [Moment(at=at, source=DEPLOYS, title="Deploy hq", url=url) for url in (run, "")],
                [f"deploy:{run}", f"deploy:{at.isoformat()}"],
            ),
            (
                container_events,
                CONTAINERS,
                [Moment(at=when, source=CONTAINERS, title="example-web", detail="restarted") for when in (at, later)],
                None,
            ),
        ):
            with (
                self.subTest(read),
                mock.patch("hq.platform.application.calendar_sources.external", return_value=moments) as external,
            ):
                events = source.__wrapped__(TODAY, TODAY)

                ((sources,), window) = external.call_args
                self.assertEqual(set(sources), {read})
                self.assertEqual(window["until"] - window["since"], timedelta(days=1))
                self.assertEqual({event.state for event in events}, {"done"})
                self.assertEqual([event.title for event in events], [moment.title for moment in moments])
                self.assertEqual(len({event.id for event in events}), 2)
                if ids:
                    self.assertEqual([event.id for event in events], ids)


class PlacementTests(SimpleTestCase):
    def test_the_calendar_sits_beside_the_dashboard_until_an_extension_places_it(self):
        with _with():
            routes = [(item.route, item.group) for item in domain_navigation()]
        self.assertIn(("calendar:month", ""), routes)

        placed = _domain([], navigation=(NavigationItem("calendar:month", 10, "Example"),))
        with _with(placed):
            calendar = [item for item in domain_navigation() if item.route == "calendar:month"]
        self.assertEqual([(item.group, item.order) for item in calendar], [("Example", 10)])


class PageTests(SignedInTestCase):
    def test_the_month_the_day_and_an_entry_link_together(self):
        entry = _entry(title="Dentist", starts_on=timezone.localdate())
        response = self.client.get(reverse("calendar:month"), {"day": timezone.localdate().isoformat()})
        self.assertIn(entry.get_absolute_url(), hrefs(response))
        # Adding one opens the form on the day that is open.
        self.assertIn(f"{reverse('calendar:entry_new')}?on={timezone.localdate().isoformat()}", hrefs(response))
        # An entry opens beside its day: once, with what can be done to it.
        opened = self.client.get(entry.get_absolute_url())
        self.assertEqual([heading.words for heading in select(opened, "id", "day-entry-heading")], ["Dentist"])
        self.assertIn(reverse("calendar:entry_edit", args=[entry.uid]), hrefs(opened))
        # The entry's own route redirects to it beside its day.
        self.assertRedirects(
            self.client.get(reverse("calendar:entry", args=[entry.uid])),
            entry.get_absolute_url(),
            fetch_redirect_response=False,
        )

    def test_checking_a_source_returns_to_the_month_it_was_chosen_on(self):
        here = f"{reverse('calendar:month')}?month=2026-10"
        for sent, returned in ((here, here), ("https://evil.example/", reverse("calendar:month"))):
            with self.subTest(sent):
                response = self.client.post(
                    reverse("calendar:source", args=["history.deploys"]), form_keyed({"shown": "1", "next": sent})
                )
                self.assertRedirects(response, returned, fetch_redirect_response=False)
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
