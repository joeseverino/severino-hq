"""The examples of the parts that draw records: lists, readings, calendars and changes."""

from typing import Any
lazy from collections.abc import Callable, Iterable
lazy from dataclasses import asdict
lazy from datetime import UTC, date, datetime, timedelta

lazy from django.templatetags.static import static

from hq.platform.application.action_links import read_link
from hq.platform.application.linked import Linked
from hq.platform.application.tables import Fact
from hq.platform.application.tone import Phrase, Tone
from hq.platform.core.part_examples import NARROW, NUMBERED, Framed, hosts, runs, table
from hq.platform.core.template_parts import Example
lazy from hq.domains.control_plane.observations.r2 import BACKUP_KIND
lazy from hq.platform.application.absence import NOT_SET_UP, DoesNotApply, NoneHeld, NotRead
lazy from hq.platform.application.approvals import APPROVE, DECISIONS, _decision_link
lazy from hq.platform.application.asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Ask, Held, Standing
lazy from hq.platform.application.cadence import CONTROLLER_REFRESH
lazy from hq.platform.application.calendar import (
    CalendarEvent,
    CalendarMonth,
    CalendarSource,
    SourceView,
    calendar_month,
)
lazy from hq.platform.application.card_items import Badge, Insight, ListRow, RowTitle, Timeline, TimelineItem
lazy from hq.platform.application.connections.context import Read
lazy from hq.platform.application.connections.credential_sight import Sight
lazy from hq.platform.application.dashboard import QueueItem, finding_rows, gathered_rows
lazy from hq.platform.application.decisions import decision
lazy from hq.platform.application.display_words import Code
lazy from hq.platform.application.drawings import AllocationBar, Dot, Dots, Share
lazy from hq.platform.application.entity_links import EntityLink
lazy from hq.platform.application.findings.fold import finding_key
lazy from hq.platform.application.findings.model import Finding, opens
lazy from hq.platform.application.findings.steps import ByHand, Do, Why, Yours
lazy from hq.platform.application.freshness import CURRENT, NEVER, STALE, Freshness, ReadCadence, missed
lazy from hq.platform.application.instances import Stands
lazy from hq.platform.application.integration_specs import ListSort, Refused
lazy from hq.platform.application.inventory import sweep_facts
lazy from hq.platform.application.labels import Listed
lazy from hq.platform.application.pages import PageAction
lazy from hq.platform.application.pieces import Partial
lazy from hq.platform.application.plugins import gather_attention, unreadable_attention
lazy from hq.platform.application.relationships import Relationships
lazy from hq.platform.application.routes import reverse
lazy from hq.platform.application.tables import Cell, DataTable, Field, Piece
lazy from hq.platform.application.topology_model import RelationGroup, Relationship
lazy from hq.platform.core.models import ServerError
lazy from hq.platform.core.part_examples.moment import DRAWN_AT


def _holding(entry: CalendarEvent) -> Callable[[date, date], tuple[CalendarEvent, ...]]:
    """A source's reader that holds ``entry`` alone."""

    return lambda _first, _last: (entry,)


def _month_gone_by() -> CalendarMonth:
    """A month seen from a day in it: each kind of entry on the days gone by,
    a bar running on past today. Every state draws the same month, since each
    part's ids are its own in its tree."""

    month = date(2026, 1, 1)
    today = month.replace(day=21)
    entries = {
        7: CalendarEvent(
            "example-bar", "Example window that runs past today", month.replace(day=12), month.replace(day=24)
        ),
        1: CalendarEvent("example-timed", "Example timed line", datetime(month.year, month.month, 14, 15, tzinfo=UTC)),
        6: CalendarEvent("example-all-day", "Example all-day line", month.replace(day=15)),
        8: CalendarEvent("example-mark", "Example mark", month.replace(day=13), mark=True),
        # A source's record with no title of its own.
        3: CalendarEvent("example-untitled", "", month.replace(day=16)),
    }
    sources = tuple(
        ("Example", CalendarSource(f"example.series-{slot}", f"Example {slot}", _holding(entry), slot=slot))
        for slot, entry in entries.items()
    )
    return calendar_month(month, today=today, sources=sources)


# The thing an example page of problems is about, and its page.
HOST = "example-host-01"
HOST_PAGE = f"/example/{HOST}/"


def _problems(*claims: str, about: str = HOST, family: str = "", status: Tone = Tone.ATTENTION) -> list[QueueItem]:
    """The queue's items about a thing, each with its meaning: on that
    thing's page each says its claim alone, and elsewhere the thing's name
    leads it."""

    return list(
        finding_rows(
            "example",
            "Example",
            tuple(
                Finding(
                    rule="example",
                    subject=f"{about} {claim}",
                    severity=status,
                    claim=claim,
                    gist="Last read 3 hours ago; 2 of 5 checks failed.",
                    family=family,
                    subject_link=read_link("subject", about, f"/example/{about}/"),
                )
                for claim in claims
            ),
            {},
        )
    )


def _paged(number: int) -> dict[str, dict[str, int | None]]:
    """A list's page ``number`` of three, as ``ListPageMixin.pages`` says it."""

    return {
        "pages": {
            "previous": number - 1 or None,
            "next": number + 1 if number < 3 else None,
            "number": number,
            "of": 3,
        }
    }


def _images() -> DataTable:
    """Images each told as the change it made: one that links its release notes,
    and one whose note runs long."""

    def change(old: str, new: str, url: str = "") -> Cell:
        words = f"{old} to {new}"
        return Cell(piece=Piece(Partial.CHANGE, {"from": old, "to": new, "url": url, "code": True}, words=words))

    return table(
        "Example images",
        (Field("Name", kind="identifier"), "Image", "Note"),
        ("example-01", change("example:1.2", "example:1.4", "https://example.com/releases/"), "An example release"),
        (
            "example-02",
            change("example:2026.1.0", "example:2026.3.0"),
            "Restarted once the example update was pulled from the example registry",
        ),
    )


def _toolbar() -> dict[str, Any]:
    """A list's table as its view hands it to the toolbar: words searched for,
    one filter with an option chosen, one with a value typed, a span with one
    bound, a toggle set and a sort."""

    return {
        "query": "example",
        "search_placeholder": "Search example hosts…",
        "filters": [
            {
                "name": "kind",
                "label": "Kind",
                "selected_count": 1,
                "options": [
                    {"value": "machine", "label": "Example machine", "selected": True},
                    {"value": "container", "label": "Example container", "selected": False},
                ],
            },
            {
                "name": "subject",
                "label": "Subject",
                "selected_count": 1,
                "fields": [{"name": "subject", "label": "Subject", "value": "example/site", "type": "search"}],
            },
            {
                "name": "span",
                "label": "Last seen",
                "selected_count": 1,
                "fields": [
                    {"name": "since", "label": "Since", "value": "2026-01-05T09:30", "type": "datetime-local"},
                    {"name": "before", "label": "Before", "value": "", "type": "datetime-local"},
                ],
            },
        ],
        "toggles": [{"name": "stale", "label": "Out of date only", "selected": True}],
        "sorts": (ListSort("name", "Name"), ListSort("-seen", "Last seen")),
        "selected_sort": "",
        "active_count": 5,
    }


# Each provider's last sweep, as ``inventory.inventory_state`` hands it over:
# one current, one out of date, one unreachable.
def _inventory() -> tuple[dict[str, Any], ...]:
    hourly = ReadCadence(timedelta(hours=1), timedelta(hours=1))
    return (
        {
            "kind": "example.records",
            "label": "Example records",
            "count": 12,
            "read": True,
            "error": "",
            "age": Freshness(CURRENT, DRAWN_AT - timedelta(minutes=5), hourly),
            "state": "readable",
            "state_label": Phrase("Readable"),
            "tip": "",
        },
        {
            "kind": "example.hosts",
            "label": "Example hosts",
            "count": 4,
            "read": True,
            "error": "",
            "age": Freshness(STALE, DRAWN_AT - timedelta(days=2), hourly),
            "state": "stale",
            "state_label": Phrase("Out of date", Tone.ATTENTION),
            "tip": "Example addresses not read",
        },
        {
            "kind": "example.zones",
            "label": "An example provider with a long name",
            "count": 0,
            "read": False,
            "error": "The example provider refused the credential.",
            "age": Freshness(NEVER, None, hourly),
            "state": "refused",
            "state_label": Phrase("Refused", Tone.SERIOUS),
            "tip": "The example provider refused the credential.",
        },
    )


# The open problems about the thing a page shows: an urgent one in its
# box above, and the rest in a card of their own, each said without the
# thing's name but one about another thing, which its name leads.
PROBLEMS = Example(
    context=lambda: {
        "problems": [
            *_problems("Out of disk", status=Tone.SERIOUS),
            *_problems("example-web-01 runs an image by tag alone"),
            *_problems("Restarts often", about="example-worker-02"),
        ]
    },
    address=HOST_PAGE,
)


# Drawn for no page, so nothing is found open and it draws what it was given otherwise.
OPEN_PROBLEMS = Example(
    "{% open_problems otherwise=problems %}", lambda: {"problems": _problems("Out of disk", status=Tone.SERIOUS)}
)


PROBLEMS_STATES = {
    # Several of one family: one row saying what kind and how many, opening to them.
    "family": Example(
        '{% section "Example containers 2" %}{% include "partials/_problems.html#rest" with rest=rest %}{% endsection %}',
        lambda: {
            "rest": _problems(
                "example-web-07 runs an image by tag alone",
                "example-web-08 runs an image by tag alone",
                "example-web-09 runs an image by tag alone",
                family="Example images by tag",
            )
        },
        address=HOST_PAGE,
    ),
}


# A list whose rows carry their own padding fills the frame as a table does.
RECORD_LIST = Example(
    context=lambda: {
        "rows": [
            ListRow(RowTitle("example-one", "/example/one/"), detail="Example access, read only"),
            ListRow(RowTitle("example-two", "/example/two/"), detail="Example access, read only"),
        ]
    },
)


RECORD_LIST_STATES = {
    # A list of records, each row's actions ending its line: a glyph named
    # by its title, and a word; a row with a
    # state, a line of meta and a day, and one leaving HQ.
    "actions": Example(
        '{% section "Example groups" %}{% include "partials/_record_list.html" %}{% endsection %}',
        lambda: {
            "rows": [
                ListRow(
                    RowTitle("Example savings"),
                    detail="3 example accounts",
                    actions=(
                        PageAction._built(
                            label="↓", url="/example/group/", method="post", sends={"action": "down"}, title="Move down"
                        ),
                        PageAction._built(
                            label="Remove",
                            url="/example/group/",
                            method="post",
                            sends={"action": "delete"},
                            danger=True,
                        ),
                    ),
                ),
                ListRow(
                    RowTitle("Example checking", "/example/checking/"),
                    meta="2 example accounts",
                    at=date(2026, 11, 2),
                    state=Badge("Needs review", Tone.ATTENTION),
                ),
                ListRow(RowTitle("Example docs", "https://example.com/", external=True)),
            ]
        },
    ),
    # Rows named by the things they link, as a record's related lists and
    # the dashboard's projects draw them: a note, a day, a long name, and a
    # project's category as its color.
    "links": Example(
        '{% section "Example related" %}{% include "partials/_record_list.html" %}{% endsection %}',
        lambda: {
            "rows": [
                ListRow(
                    EntityLink("example-host-one", "/example/host/", kind="machine", kind_label="machine"),
                    meta="An example note",
                ),
                ListRow(
                    EntityLink(
                        "An example document with a title long enough to wrap",
                        "/example/document/",
                        kind="document",
                        kind_label="document",
                    ),
                    detail="Example category",
                    at=date(2026, 11, 2),
                ),
                ListRow(
                    EntityLink("Example project", "/example/project/", kind="project", kind_label="project"),
                    detail="Homelab",
                    category="homelab",
                    at=date(2026, 11, 3),
                ),
            ]
        },
    ),
    # Places to go, as search draws what it found, each row its link: a
    # place with its chips, one with a line long enough to wrap and more
    # chips than fit beside it, and one with no page of its own.
    "places": Example(
        '{% section "Example places" counts=rows %}'
        '{% include "partials/_record_list.html" with whole_rows=True %}{% endsection %}',
        lambda: {
            "rows": [
                ListRow(RowTitle("Example host one", "/example/host/"), detail="Example machine", chips=("Running",)),
                ListRow(
                    RowTitle("Example connection", "/example/connection/"),
                    detail="Reads the example store's accounts, balances and the transactions under them",
                    chips=("Reads accounts", "Reads balances", "Reads transactions"),
                ),
                ListRow(RowTitle("Example check"), detail="An example check with no page"),
            ]
        },
    ),
    # Search hits, each with where the record matched under its line: a
    # match inside a word, a snippet long enough to be cut at its second
    # line, and record text that is not HQ's words.
    "snippets": Example(
        '{% section "Example results" counts=rows %}{% include "partials/_record_list.html" %}{% endsection %}',
        lambda: {
            "rows": [
                ListRow(
                    RowTitle("Example backup host", "/example/host/"),
                    detail="Machine",
                    at=date(2026, 11, 2),
                    snippet=(("Runs the nightly ", False), ("backup", True), ("s for example-host-one.", False)),
                ),
                ListRow(
                    RowTitle("An example note with a long title that wraps on a phone", "/example/note/"),
                    detail="Note",
                    snippet=(
                        ("The example ", False),
                        ("backup", True),
                        (
                            (
                                " runs at 02:00 and copies every example volume to the example store, then checks"
                                " each copy against its source and writes what it found to the example log, which"
                                " the morning report reads before anyone is awake to read it."
                            ),
                            False,
                        ),
                    ),
                ),
                ListRow(
                    RowTitle("Example audit entry", "/example/audit/"),
                    snippet=(("enabled: False to True at 2026-11-02 09:30, ", False), ("backup", True)),
                ),
            ]
        },
    ),
}


ALLOCATION_STATES = {
    # The bar with its legend, as a card of a whole and its parts draws it: each part's
    # swatch, amount (debt in its tone), label and share, each a link onward.
    "legend": Example(
        '{% section "Example net worth" figure=True %}'
        '{% include "partials/_allocation.html" with legend=True stacked=True %}'
        "{% endsection %}",
        lambda: {
            "allocation": AllocationBar(
                "Example assets by kind",
                (
                    Share("Cash", 4200, 1, url="/example/?type=cash", detail="$4,200.00"),
                    Share("Investments", 12800, 3, url="/example/?type=investment", detail="$12,800.00"),
                    Share("Owed", 1500, 2, url="/example/?type=owed", detail="-$1,500.00", tone=Tone.ATTENTION),
                ),
            )
        },
    ),
}


ALLOCATION = Example(context=ALLOCATION_STATES["legend"].given)


EMPTY_STATE = Example(context={"message": "No example hosts yet."})


def absences() -> DataTable:
    """A table with a value beside each kind of absence, each saying why it is
    not there (``data_table``'s "absent" state)."""

    return table(
        "Example readings",
        ("Example host", "Example version", "Example networks", "Example project"),
        (
            "example-host-01",
            Cell(NotRead("the example controller", missed(timedelta(minutes=5), 2))),
            Cell(NoneHeld("networks")),
            Cell(DoesNotApply()),
        ),
        ("example-host-02", Cell(NotRead("Example")), "example-net", "example-project"),
        ("example-host-03", Cell(NOT_SET_UP), "example-net", Cell(DoesNotApply())),
    )


EMPTY_STATE_STATES = {
    # An absence said where a value would stand, beside a value that is
    # there.
    "inline": Example(
        '{% section "Example runs on" %}{% list kind="labeled" %}<li><span>Example container</span>'
        '{% include "partials/_empty_state.html" with message="No example container is known." inline=True %}</li>'
        "<li><span>Example image</span>example-1.2.3</li>{% endlist %}{% endsection %}"
    ),
    # An absence that says why: what reads it, and when it first does.
    "absent": Example(
        '{% include "partials/_empty_state.html" with absent=absent %}',
        lambda: {"absent": NotRead("the example controller", missed(timedelta(minutes=5), 2), "in 40 minutes")},
    ),
}


# A calendar's sources, each a toggle in its color: one shown with what it
# shows, one hidden, one that could not be read; and a source's swatch.
CALENDAR_SOURCES = Example(
    context=lambda: {
        "sources": (
            SourceView(
                "example.shown",
                "Example shown",
                group="",
                slot=1,
                shown=True,
                description="Every example event, as it is planned.",
            ),
            SourceView(
                "example.hidden",
                "Example hidden",
                group="",
                slot=4,
                shown=False,
                description="Each example that ran.",
            ),
            SourceView(
                "example.failed",
                "Example unread",
                group="",
                slot=7,
                shown=True,
                failure="Example source did not answer in 5 s.",
            ),
        )
    },
)


# A month with days gone by, each kind of entry on them: their words are
# still links a reader follows, so they read as text in play does.
MONTH_GRID = Example(
    '{% section "Example month" %}{% include "partials/_month_grid.html" %}{% endsection %}',
    context=lambda: {"calendar": _month_gone_by()},
)


MONTH_GRID_STATES = {
    # A month compact, as the dashboard draws it beside its recent projects:
    # where things are, each a dot or a sliver, the day opening the rest.
    "compact": Example(
        '{% layout %}{% section "Example month 2" %}'
        '{% include "partials/_month_grid.html" with compact=True %}{% endsection %}'
        '{% section "Example projects" %}{% include "partials/_record_list.html" %}{% endsection %}{% endlayout %}',
        lambda: {
            "calendar": _month_gone_by(),
            "rows": [
                ListRow(
                    RowTitle(f"Example project {number}", f"/example/project-{number}/"),
                    detail="Software",
                    at=date(2026, 1, 20 - number),
                )
                for number in range(1, 7)
            ],
        },
    ),
    # A month as the calendar page draws it, the main of a `.split` beside a
    # flow of sections: the month takes the room, the sections keep their
    # basis beside it and pair up once they wrap under it.
    "split": Framed(
        '{% layout kind="split" %}{% section "Example month 3" %}{% include "partials/_month_grid.html" %}'
        '{% endsection %}{% layout aside=True %}{% section "Example identity 6" %}' + NARROW + "{% endsection %}"
        '{% section "Example link 6" %}' + NARROW + "{% endsection %}{% endlayout %}{% endlayout %}",
        lambda: {"calendar": _month_gone_by()},
    ),
    # A month beside a taller companion: its weeks share the room its card
    # is stretched to, so the month ends with the row.
    "beside-taller": Framed(
        '{% layout kind="split" %}{% section "Example month 4" %}{% include "partials/_month_grid.html" %}'
        '{% endsection %}{% section "Example records" %}' + NUMBERED.format(24) + "{% endsection %}{% endlayout %}",
        lambda: {"calendar": _month_gone_by()},
    ),
}


# A note in its own words with the names HQ knows in it as links, its
# line breaks kept, and a name with no break in it.
LINKED_TEXT = Example(
    context=lambda: {
        "parts": (
            "Deploys to ",
            EntityLink("example-host-one", "/example/host/", kind="machine", kind_label="machine"),
            " behind ",
            EntityLink("example-proxy", "/example/proxy/"),
            ".\nRestart it there after a change to example-configuration-with-a-long-unbroken-name.yaml.",
        )
    },
)


# Readings that need reading, each tone: one a link, one with its next
# step, one with neither a value nor an eyebrow.
INSIGHT_GRID = Example(
    '{% section "Example insights" %}'
    '{% include "partials/_insight_grid.html" with label="Example insights" %}{% endsection %}',
    context=lambda: {
        "items": [
            Insight(
                Tone.ATTENTION,
                "Example readiness",
                "Example records missing a category",
                "12",
                "Uncategorized example records are left out of every example total.",
                action="Give each one a category.",
                url="/example/records/",
            ),
            Insight(Tone.GOOD, "Example pace", "Example pace this month", "On track", "Ahead of the example plan."),
            Insight(
                Tone.SERIOUS,
                "Example spend",
                "An example reading with a title long enough to wrap on a phone",
                "$1,204.50",
                "Spent past the example budget by a margin worth reading about.",
            ),
            Insight(Tone.NEUTRAL, "", "An example reading with nothing to show", "", "An example interpretation."),
        ]
    },
)


INSIGHT_GRID_STATES = {
    # Insights standing under the page's own title, as a domain's mail stages
    # do, their titles a level under it; one wraps a long
    # reading, one carries its next step.
    "under-title": Example(
        '{% include "partials/_insight_grid.html" with label="Example stages" level=2 %}',
        lambda: {
            "items": [
                Insight(
                    Tone.NEUTRAL,
                    "Example receiving",
                    "Who accepts example mail?",
                    "mx1.example.com, mx2.example.com, mx3.example.com",
                    "Three example servers, tried in priority order.",
                ),
                Insight(
                    Tone.ATTENTION,
                    "Example enforcing",
                    "What happens to failing example mail?",
                    "Delivered anyway",
                    "Example failures are reported and delivered.",
                    action="Published but not enforcing: failures are delivered.",
                ),
            ]
        },
    ),
    # A one-word reading with no room beside its label in a narrow card: it
    # drops onto a line of its own, whole.
    "long-word": Example(
        '<div style="inline-size: 240px; max-inline-size: 100%">'
        '{% include "partials/_insight_grid.html" with label="Example states" level=2 %}</div>',
        lambda: {
            "items": [
                Insight(
                    Tone.ATTENTION,
                    "Example readiness",
                    "Is the example record ready?",
                    "Misconfigured",
                    "An example interpretation.",
                ),
            ]
        },
    ),
}


DOCUMENT_PICTURE = Example(context=lambda: {"src": static("img/logo.png"), "alt": "An example receipt"})


DOCUMENT_PICTURE_STATES = {
    # A picture of a document in a figure's section, square where its box is a
    # page's shape, so it sits at the top of the room held for it.
    "states": Example(
        '{% load static %}{% static "img/logo.png" as picture %}'
        '{% section "Example file" figure=True lede="example-receipt.png" %}'
        '{% include "partials/_document_picture.html" with src=picture alt="An example receipt" only %}'
        "{% endsection %}",
    ),
}


DOTS = Example(context=lambda: {"dots": runs()})
_DOTS_DRAWN = '{% include "partials/_dots.html" with dots=dots only %}'


DOTS_STATES = {
    # A whole of ten: the filled, then the hollow, then the one nothing read.
    "whole": Example(_DOTS_DRAWN, lambda: {"dots": hosts()}),
    # A history of nine, oldest first.
    "history": Example(
        _DOTS_DRAWN,
        lambda: {
            "dots": Dots(
                tuple(Dot(filled=index != 8, tip=f"Example run {index}") for index in range(1, 10)), ordered=True
            )
        },
    ),
    # A history in a table's cell.
    "in-a-row": Example(
        '{% section "Example work" %}{% data_table table %}{% endsection %}',
        lambda: {
            "table": table(
                "Example work",
                (Field("Name", kind="identifier"), "Runs"),
                ("example.read", Cell(piece=Piece(Partial.DOTS, {"dots": runs()}, words="Example runs"))),
            )
        },
    ),
}


PAGINATION_STATES = {
    # A list's pages, at a middle page, and on the first, which has none before it.
    "states": Example(
        '{% section "Example events" %}{% data_table table %}{% include "partials/_pagination.html" %}{% endsection %}',
        lambda: {**_paged(2), "table": table("Example events", ("Event",), ("Example event",))},
        address="/example/events/?q=example&page=2",
    ),
    "first": Example(
        '{% section "Example events 2" %}{% include "partials/_pagination.html" %}{% endsection %}',
        lambda: _paged(1),
        address="/example/events/",
    ),
}


PAGINATION = Example(context=PAGINATION_STATES["states"].given, address="/example/")


TABLE_TOOLBAR_STATES = {
    # A list's toolbar over its table: a search with words in it, a filter
    # with some of its options chosen, a toggle and a sort.
    "states": Example(
        '{% include "partials/_table_toolbar.html" %}{% data_table hosts %}',
        lambda: {
            "table": _toolbar(),
            "hosts": table(
                "Example hosts",
                (Field("Name", kind="identifier"), Field("State", kind="status")),
                ("example-01", "Online"),
                ("example-02", "Offline"),
            ),
        },
        address="/example/hosts/?q=example&kind=machine&subject=example/site&since=2026-01-05T09:30&stale=1",
    ),
}


# How old each provider's last reading is: folded as a grid, one of them
# out of date and one unreachable; one provider's as a sentence; and its
# age alone, in a heading's aside.
SWEEP_FRESHNESS = Example(context=lambda: {"facts": sweep_facts(_inventory())})


SWEEP_FRESHNESS_STATES = {
    "one": Example(
        '{% section "Example records 2" %}{% include "partials/_sweep_freshness.html" with only_kind="example.records" %}'
        "{% endsection %}",
        lambda: {"inventory": _inventory()},
    ),
}


# A horizon of dated events, more than one column holds on a wide
# screen: a link, one with a line under it and a badge, each tone.
TIMELINE = Example(
    context=lambda: {
        "timeline": Timeline(
            "Example horizon",
            "What is coming up for the example records.",
            (
                TimelineItem(date(2026, 1, 5), "Example renewal", url="/example/renewal/"),
                TimelineItem(
                    date(2026, 1, 19),
                    "Example certificate with a name long enough to wrap",
                    detail="example-host-01.example.com",
                    status=Tone.ATTENTION,
                    badge="Due soon",
                ),
                TimelineItem(date(2026, 2, 2), "Example review", detail="Every quarter", status=Tone.GOOD),
                TimelineItem(date(2026, 3, 16), "Example payment", status=Tone.SERIOUS, badge="Overdue"),
            ),
        )
    },
)


# Terms ahead, counted as terms: one under way, the rest not started.
TIMELINE_STATES = {
    "counted-as": Example(
        '{% include "partials/_timeline.html" %}',
        lambda: {
            "timeline": Timeline(
                "Example terms ahead",
                "",
                (
                    TimelineItem(date(2026, 1, 12), "Example spring term", detail="2 courses", status=Tone.ATTENTION),
                    TimelineItem(date(2026, 5, 18), "Example summer term", detail="1 course"),
                    TimelineItem(date(2026, 8, 24), "Example fall term", detail="2 courses"),
                ),
                noun="term",
            )
        },
    ),
}

# What a record is related to: a group whose ends each say who read them
# and when, one a single source read, and one of names alone.
RELATIONSHIPS = Example(
    context=lambda: {
        "relationships": Relationships(
            "example-host-01",
            groups=(
                RelationGroup(
                    "Reached through",
                    1,
                    (
                        Relationship(
                            EntityLink("example-proxy-01", "/example/proxy/", kind="machine"),
                            source=EntityLink("Example provider", "/example/provider/"),
                            observed_at=DRAWN_AT - timedelta(hours=3),
                        ),
                        Relationship(
                            EntityLink("example-proxy-02", "/example/proxy-2/", detail="an example record"),
                            source=EntityLink("Another example provider", "/example/provider-2/"),
                            observed_at=DRAWN_AT - timedelta(days=2),
                            stale=True,
                        ),
                    ),
                ),
                RelationGroup(
                    "Runs",
                    2,
                    tuple(
                        Relationship(
                            EntityLink(f"example-service-{number}", f"/example/service-{number}/"),
                            source=EntityLink("Example provider", "/example/provider/"),
                            observed_at=DRAWN_AT - timedelta(minutes=20),
                        )
                        for number in range(1, 6)
                    ),
                ),
                RelationGroup(
                    "Names",
                    3,
                    (Relationship(EntityLink("example.com")), Relationship(EntityLink("www.example.com"))),
                ),
            ),
            focus_url="/example/topology/",
        )
    },
)


# A share of the largest, then one too small to round up, which still shows.
METER = Example(
    '{% include "partials/_meter.html" with value=64 max=100 only %}'
    '{% include "partials/_meter.html" with value=0.4 max=100 only %}'
)
METER_STATES = {
    # Checks of two groups, each met, unmet or not read, as a repository's are.
    "marks": Example(
        '{% include "partials/_meter.html" with marks=marks label="4 of 5 checks pass; example is off" only %}',
        {
            "marks": (
                {"tone": Tone.GOOD, "group": "every"},
                {"tone": Tone.GOOD, "group": "every"},
                {"tone": Tone.SERIOUS, "group": "every"},
                {"tone": Tone.GOOD, "group": "public"},
                {"tone": Tone.NEUTRAL, "group": "public"},
            )
        },
    ),
}


def _read(label: str, state: str = "readable", records: int = 0, **given: Any) -> Read:
    """One thing an example connection reads, as its last sweep found it."""

    sight = Sight(
        f"example.{label.lower().replace(' ', '_')}", label, "reading", state, records, DRAWN_AT - timedelta(hours=1)
    )
    return Read(label, sight=sight, **given)


def _reads(*reads: Read) -> DataTable:
    """An example connection's Reads, each drawn as its part, opened where it says more."""

    pieces = Listed(
        *(Cell(piece=Piece(Partial.CONNECTION_READ, {"read": read}, read.label, more=read.opens)) for read in reads)
    )
    return table(
        "Example connections",
        (Field("Connection", kind="identifier"), Field("Reads", drop=3)),
        ("example-backups", Cell(parts=pieces, fit=True)),
    )


# A reading and the records its last sweep found, as a connection's row opens to it.
CONNECTION_READ = Example(context=lambda: {"read": _read("Example host", records=3)})

CONNECTION_READ_STATES = {
    # A connection's Reads in its row, opened: a reading no subject joins
    # with its newest record, a link among its words, and when it happened,
    # first on the open line; a count, a refusal, and one whose one record
    # is a page of HQ's, linked among the words that say what it holds.
    "newest": Example(
        "{% data_table table %}",
        lambda: {
            "table": _reads(
                _read(
                    "Example backup",
                    records=1,
                    newest=EntityLink(
                        "example-backup-01.tar.gz.age",
                        "https://example.com/backups/example-backup-01/",
                        external=True,
                        kind="example.backup",
                        detail="46 MB · 90 copies kept",
                    ),
                    newest_at=DRAWN_AT - timedelta(hours=7),
                ),
                _read("Example host", records=3),
                _read("Example zone", state="refused"),
                _read(
                    "Example settings",
                    records=1,
                    newest=EntityLink(
                        "example-tailnet", "/example/settings/", kind="example.settings", detail="4 devices"
                    ),
                ),
            )
        },
    ),
}


CHANGE_STATES = {
    # A value and the one that replaces it: as words, and as a cell's own
    # identifiers, one pair linking outside HQ and one too long to share a
    # line with its old value beside a note that asks for its whole length.
    "states": Example(
        '{% section "Example versions" %}<p>{% include "partials/_change.html" with from="1.2" to="1.4" %}</p>'
        "{% data_table table %}{% endsection %}",
        lambda: {"table": _images()},
    ),
}


ICON = Example(context={"name": "check-circle"})


ROW_FOLD = Example(context={"label": "Show all of example-host-01"})


WORK_QUEUE = Example(
    context=lambda: {"items": _problems("Example certificate expires soon", "Example backup is late"), "grouped": True}
)


# Where on the map to look around a row's subject, as every finding about a node carries them.
_INVESTIGATIONS = (
    read_link("topology", "Map neighborhood", "/example/topology/"),
    read_link("impact", "Impact", "/example/topology/?direction=outbound"),
)


def opened_problems() -> list[QueueItem]:
    """Rows that open onto what was read and what to do: commands whose
    labels differ in length, and one step alone between the facts and the
    reason it cannot be done from here."""

    pull = EntityLink(
        "example-org/example-app#26", "https://github.example/example-org/example-app/pull/26", external=True
    )
    facts = (
        ("Machine", EntityLink("example-host-01", "/example/machines/example-host-01/")),
        ("Pull request", pull),
        ("Waiting since", "Jan 3, 1:42 AM"),
        ("Packages", "example-kernel, example-libc"),
        ("Flagged by", Code("/run/reboot-required")),
    )
    return list(
        finding_rows(
            "example",
            "Example",
            (
                Finding(
                    rule="example",
                    subject="example-host-01",
                    severity=Tone.ATTENTION,
                    claim="Needs a restart",
                    subject_link=read_link("subject", HOST, HOST_PAGE),
                    gist="Waiting since Tuesday for openssl and the kernel.",
                    evidence=facts,
                    investigations=_INVESTIGATIONS,
                    offers=(read_link("open", "Open example-host-01", "/example/machines/example-host-01/"),),
                    fixes=(
                        *ByHand.on(
                            "example-host-01",
                            "Schedule restart",
                            "shutdown -r 03:00",
                            Why.NOT_GRANTED,
                        ),
                        *ByHand.on(
                            "example-host-01",
                            "Cancel restart",
                            "shutdown -c",
                            Why.NOT_GRANTED,
                            ("HQ reads the time back and shows it here.",),
                        ),
                    ),
                ),
                Finding(
                    rule="example",
                    subject="example.com",
                    severity=Tone.SERIOUS,
                    claim="Example certificate expired",
                    gist="Expired 2 days ago; it serves no name.",
                    evidence=(("Certificate", "example.com"), ("Held in", "example-proxy")),
                    fixes=(renew := Do("Renew the certificate where it is held.", label="Renew certificate"),),
                    remedy=Yours(renew, "HQ cannot renew this certificate."),
                ),
            ),
            {},
        )
    )


def _stands(row: Finding, standing: Standing, asked_by: str = "") -> dict[str, Stands]:
    """How the work ``row`` is of stands, as a page reads it."""

    return {
        finding_key(row): Stands(under_way=standing if standing.live else None, standing=standing, asked_by=asked_by)
    }


def _on_its_page() -> tuple[QueueItem, ...]:
    """A record's own page's rows, whose titles link nowhere: work whose latest
    word is said whole there, and a finding whose title says it all."""

    work = Finding(
        rule="example",
        subject="restart",
        claim="Example restart",
        severity=Tone.ATTENTION,
        gist="Restart example.service and read its health",
        primary=opens("Open run", "/jobs/runs/example-here/"),
    )
    alone = Finding(rule="example", subject="check", claim="An example check failed", severity=Tone.ATTENTION)
    return finding_rows(
        "example",
        "Example",
        (work, alone),
        _stands(work, Standing(RUNNING, url="/jobs/runs/example-here/"), "operator"),
    )


def _wrapping() -> dict[str, Any]:
    """The queue page's rows whose words do not fit a phone's line: one urgent
    whose title fills it, and one drawn from an old reading."""

    page, press = read_link("subject", HOST, HOST_PAGE), opens("Open example", HOST_PAGE)
    urgent = Finding(
        rule="example",
        subject="disk",
        claim="The example disk is nearly full",
        severity=Tone.SERIOUS,
        gist="56 MB free.",
        subject_link=page,
        primary=press,
    )
    late = Finding(
        rule="example",
        subject="backup",
        claim="Example backup is late",
        severity=Tone.ATTENTION,
        gist="Last taken 3 days ago; 2 of 5 copies failed.",
        observed_at=DRAWN_AT - timedelta(days=9),
        reads=BACKUP_KIND,
        subject_link=page,
        primary=press,
    )
    return {"items": list(finding_rows("example", "Example area", (urgent, late), {})), "triage": True}


def _opened(key: str) -> Callable[[], dict[str, Any]]:
    """What the first opened row's decision holds under ``key``, as its open line draws it."""

    return lambda: {key: decision(opened_problems()[0])[key]}


# What raised a row, opened by its urgency: its rule, severity and key, and how old its reading is.
ORIGIN_PANEL = Example(
    '{% include "partials/_urgency_pill.html" %}{% include "partials/_origin_panel.html" %}',
    lambda: {
        "item": decision(opened_problems()[0]),
        "facts": (Fact("Domain", "Example area"), Fact("Rule", Code("example.stale"))),
    },
)
# What was read: each label once, a record HQ has a page for and one outside it linked, then a value of
# several words beside one of several names, and a path a machine wrote, in code.
INSIGHT_FACTS = Example(
    context=lambda: {
        "facts": (
            Fact("Server", Linked("host-a", "/example/")),
            Fact("Source", Linked("1.2.1 release", "https://example.com/")),
            Fact("Checks", Listed("disk space", "memory and swap", join="dots")),
            Fact("Path", Code("/srv/example/compose.yaml")),
        )
    }
)
# Two commands, the second with its note.
OPERATOR_STEPS = Example(context=_opened("steps"))
# The pages HQ draws an icon for, each with its words, then one it names in words alone.
ICON_LINKS = Example(context=_opened("links"))
ICON_LINKS_STATES = {
    # Only pages HQ draws an icon for.
    "icons": Example(
        '{% include "partials/_icon_links.html" %}',
        lambda: {"links": [asdict(link) for link in _INVESTIGATIONS]},
    ),
}


# What a held request's Approve says while a run holds what it would run on (``approvals._unappliable``).
RUN_IN_THE_WAY = Linked("Waiting on 6c0017f7", "/jobs/runs/example-running/")


def _glance() -> dict[str, Any]:
    """The dashboard's short queue: rows of work titled by what the work is and where, two held
    ones an agent asked for, the second's Approve refused while a run holds its machine, and
    one a person ran in each state its run stands in (waiting,
    running, done, failed), each one line
    whatever its latest word says, then two failing runs, the first being run again, its
    standing linked to that run."""

    held, behind = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000009"
    asked, waiting = (
        Finding(
            "approval",
            request,
            title,
            Tone.ATTENTION,
            said,
            primary=opens("", page),
            held=True,
        )
        for request, title, said in (
            (held, "Edit a record on photos.example.com", "2 changes: answer, managed by HQ"),
            (behind, "Write a note on example-host-02", "Note: Ready for tonight"),
        )
        for page in (reverse("approvals:request", kwargs={"approval_id": request}),)
    )
    approved = [
        Finding(
            "approval",
            f"00000000-0000-4000-8000-00000000000{at}",
            f"Restart a service on example-host-0{at}",
            Tone.SERIOUS if state == FAILED else Tone.ATTENTION,
            said,
            primary=opens("Open run", f"/jobs/runs/example-{state}/"),
        )
        for at, state, said in (
            (2, QUEUED, "Approved by example-operator"),
            (3, RUNNING, "Restart example.service"),
            (4, DONE, "example.service restarted and healthy"),
            (5, FAILED, "Upgrade packages: the package index could not be read"),
        )
    ]
    run = opens("Open run", "https://github.example/runs/1")
    again = Standing(RUNNING, "Running the failing job again", url="/jobs/runs/example-again/")
    failing = [
        Finding("example", n, f"{n} is failing", Tone.SERIOUS, "Failing job: test", primary=run)
        for n in ("example-app", "example-site")
    ]
    stands = _stands(failing[0], again)
    for each in (asked, waiting):
        waits = Standing(IDLE, word=Held.NEEDS_APPROVAL, url=each.primary.url if each.primary else "")
        stands |= _stands(each, waits, "example-agent")
    for each, state in zip(approved, (QUEUED, RUNNING, DONE, FAILED), strict=True):
        # A person who ran it themselves, named in one word, drawn as quiet as an agent's name.
        stands |= _stands(each, Standing(state, url=f"/jobs/runs/example-{state}/"), "operator")
    first, second, *rest = finding_rows("example", "Example", (asked, waiting, *approved, *failing), stands)
    in_the_way = Refused(RUN_IN_THE_WAY, settles=False)
    items = [
        {**first, "actions": [asdict(_decision_link(held, decision)) for decision in DECISIONS]},
        {
            **second,
            "actions": [
                asdict(_decision_link(behind, each, in_the_way if each == APPROVE else None)) for each in DECISIONS
            ],
        },
        *rest,
    ]
    return {"items": items, "grouped": True, "triage": True, "glance": True}


def _unreadable() -> dict[str, Any]:
    """Three sections whose items could not be read: two raised one error, said as one row
    naming both, and one raised another, each opening its error's page on Errors.

    Each error is stated, never raised, so drawing it logs and keeps nothing."""

    raised = (
        ("example.ledger", "Example ledger", RuntimeError("The example store answered 503.")),
        ("example.notes", "Example notes", RuntimeError("The example store answered 503.")),
        ("example.photos", "Example photos", ValueError("The example reading names no album.")),
    )

    def unreadable(source_id: str, label: str, error: Exception) -> Callable[[], Iterable[Finding]]:
        kept = ServerError(error_id=f"example-{type(error).__name__.lower()}", **ServerError.told(error))
        return lambda: unreadable_attention(source_id, label, kept)

    gathered = gather_attention(
        (source_id, label, unreadable(source_id, label, error), ()) for source_id, label, error in raised
    )
    return {"items": gathered_rows(gathered, {}), "grouped": True}


WORK_QUEUE_STATES = {
    # Sections that could not be read, one row for each error.
    "unreadable": Example('{% include "partials/_work_queue.html" %}', _unreadable),
    # The dashboard's form, each row's meaning on its title's line.
    "glance": Example('{% include "partials/_work_queue.html" %}', _glance),
    # Rows whose words take a second line on a phone, Dismiss their last press.
    "wrapping": Example('{% include "partials/_work_queue.html" %}', _wrapping),
    # Rows opened as the queue page draws them: what each opens onto starts
    # where its title does, commands in one column, a lone step close.
    "opened": Example(
        '{% include "partials/_work_queue.html" %}', lambda: {"items": opened_problems(), "grouped": True}
    ),
    # Under a section's heading, the queue's one Refresh at its end, beside
    # what the heading says, where no row draws its own; the last says no more
    # than its title, its Dismiss beside it.
    "refresh": Example(
        '{% section "Example" counts=items %}{% include "partials/_work_queue.html" %}'
        '{% aside %}{% include "partials/_work_queue.html#refresh" %}{% endsection %}',
        lambda: {
            "items": [
                *_problems("Example certificate expires soon", "Example backup is late"),
                *_on_its_page(),
            ],
            "grouped": True,
            "here": True,
            "triage": True,
            "refresh": Ask(CONTROLLER_REFRESH.words(), "/example/read/", title="Reads it again now."),
        },
    ),
}
