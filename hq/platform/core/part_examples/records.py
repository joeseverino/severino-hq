"""The examples of the parts that draw records: lists, readings, calendars and changes."""

from typing import Any
lazy from collections.abc import Callable, Iterable, Mapping
lazy from dataclasses import asdict
lazy from datetime import UTC, date, datetime, timedelta

lazy from django.templatetags.static import static

from hq.platform.application.action_links import read_link
from hq.platform.application.linked import Linked
from hq.platform.application.outward_links import HQ_OWN, OUTSIDE
from hq.platform.application.tables import Fact
from hq.platform.application.tone import Tone
from hq.platform.core.part_examples import NARROW, NUMBERED, Framed, hosts, runs, table
from hq.platform.core.template_parts import Example
lazy from hq.domains.control_plane.models import ApprovalState
lazy from hq.domains.control_plane.observations.r2 import BACKUP_KIND
lazy from hq.platform.application.absence import NOT_SET_UP, DoesNotApply, NoneHeld, NotRead
lazy from hq.platform.application.approvals import APPROVE, DECISIONS, MOVED, _decision_link
lazy from hq.platform.application.asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Ask, Standing
lazy from hq.platform.application.cadence import CONTROLLER_REFRESH
lazy from hq.platform.application.calendar import (
    CalendarEvent,
    CalendarMonth,
    CalendarSource,
    SourceView,
    calendar_month,
)
lazy from hq.platform.application.card_items import Insight
lazy from hq.platform.application.connections.context import Read
lazy from hq.platform.application.connections.credential_sight import Sight
lazy from hq.platform.application.dashboard import finding_rows, gathered_rows, offered_rows
lazy from hq.platform.application.decisions import decision
lazy from hq.platform.application.display_words import Code
lazy from hq.platform.application.drawings import AllocationBar, Dot, Dots, Share
lazy from hq.platform.application.entity_links import EntityLink
lazy from hq.platform.application.findings.fold import finding_key
lazy from hq.platform.application.findings.model import Finding, Level, opens
lazy from hq.platform.application.findings.steps import ByHand, Do, OfferedPress, Why, Yours
lazy from hq.platform.application.findings.told import Told
lazy from hq.platform.application.freshness import missed
lazy from hq.platform.application.instances import Stands
lazy from hq.platform.application.integration_specs import ListSort
lazy from hq.platform.application.labels import Listed
lazy from hq.platform.application.pieces import Partial
lazy from hq.platform.application.plugins import gather_notifications, unreadable_notification
lazy from hq.platform.application.record_errors import Refused
lazy from hq.platform.application.routes import reverse
lazy from hq.platform.application.security import cli_principal, internal_principal
lazy from hq.platform.application.short_lists import short_list
lazy from hq.platform.application.tables import Cell, DataTable, Field, Piece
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
    return calendar_month(month, reader=internal_principal("examples"), today=today, sources=sources)


# The thing an example page of problems is about, and its page.
HOST = "example-host-01"
HOST_PAGE = f"/example/{HOST}/"


def _rows(findings: Iterable[Finding], stands: Mapping[str, Stands] | None = None) -> list[Told]:
    """``findings`` as an operator's rows of Notifications, the work each is of standing as ``stands`` says."""

    return offered_rows(finding_rows("example", "Example", findings, stands or {}), cli_principal())


def _problems(*claims: str, about: str = HOST, family: str = "", status: Tone = Tone.ATTENTION) -> list[Told]:
    """Notifications' items about a thing, each with its meaning: on that
    thing's page each says its claim alone, and elsewhere the thing's name
    leads it."""

    rows = _rows(
        Finding(
            rule="example",
            subject=f"{about} {claim}",
            crossed=Level(status),
            claim=claim,
            gist="Last read 3 hours ago; 2 of 5 checks failed.",
            subject_link=read_link("subject", about, f"/example/{about}/"),
        )
        for claim in claims
    )
    return [{**row, "family": family} for row in rows]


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
        (
            "example-host-02",
            Cell(NotRead("Example")),
            Cell.saying(Listed("example-net", NotRead("Example"))),
            "example-project",
        ),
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


# A calendar's sources, each a toggle in its color: one shown, one
# hidden, one that could not be read; and a source's swatch.
CALENDAR_SOURCES = Example(
    context=lambda: {
        "sources": (
            SourceView(
                "example.shown",
                "Example shown",
                group="",
                slot=1,
                shown=True,
            ),
            SourceView(
                "example.hidden",
                "Example hidden",
                group="",
                slot=4,
                shown=False,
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
LINK_CHIPS = Example(
    '{% section "Example links" %}{% include "partials/_link_chips.html" %}{% endsection %}',
    lambda: {
        "links": (
            {"label": "Example page", "sub": "an example of HQ's own", "href": "/example/", "where": HQ_OWN},
            {"label": "Example site", "sub": "", "href": "https://example.com/", "where": OUTSIDE},
        )
    },
)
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
        '{% section "Example projects" %}{% data_table projects %}{% endsection %}{% endlayout %}',
        lambda: {
            "calendar": _month_gone_by(),
            "projects": short_list(
                "Example projects",
                (
                    (
                        Cell(f"Example project {number}", f"/example/project-{number}/").beside("Software"),
                        date(2026, 1, 20 - number),
                    )
                    for number in range(1, 7)
                ),
            ),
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
    # A whole of ten: the healthy, a serious one, one that needs attention, an empty one, then one nothing checks.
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


CONNECTION_ABILITY = Example(
    context={"state": {"available": True, "proven": True, "ability": {"label": "Example write"}}}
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


CHANGE = Example(context={"from": "1.2", "to": "1.4"})

CHANGE_STATES = {
    # A cell's own identifiers, one pair linking outside HQ and one too long to share a
    # line with its old value beside a note that asks for its whole length.
    "states": Example(
        '{% section "Example versions" %}{% data_table table %}{% endsection %}',
        lambda: {"table": _images()},
    ),
}


ICON = Example(context={"name": "check-circle"})


ROW_FOLD = Example(context={"label": "Show all of example-host-01"})


NOTIFICATIONS = Example(
    context=lambda: {"items": _problems("Example certificate expires soon", "Example backup is late"), "grouped": True}
)


# Where on the map to look around a row's subject, as every finding about a node carries them.
_INVESTIGATIONS = (
    read_link("topology", "Map", "/example/topology/"),
    read_link("impact", "Impact", "/example/topology/?direction=inbound"),
)


def opened_problems() -> list[Told]:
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
    return _rows(
        (
            Finding(
                rule="example",
                subject="example-host-01",
                crossed=Level(Tone.ATTENTION),
                claim="Needs a restart",
                subject_link=read_link("subject", HOST, HOST_PAGE),
                gist="Waiting since Tuesday for openssl and the kernel.",
                evidence=facts,
                subject_reads=_INVESTIGATIONS,
                offers=(
                    *_INVESTIGATIONS,
                    read_link("open", "Open example-host-01", "/example/machines/example-host-01/"),
                ),
                steps=(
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
                crossed=Level(Tone.SERIOUS),
                claim="Example certificate expired",
                gist="Expired 2 days ago; it serves no name.",
                evidence=(("Certificate", "example.com"), ("Held in", "example-proxy")),
                steps=(renew := Do("Renew the certificate where it is held.", label="Renew certificate"),),
                remedy=Yours(renew),
            ),
        )
    )


def _stands(row: Finding, standing: Standing, asked_by: str = "") -> dict[str, Stands]:
    """How the work ``row`` is of stands, as a page reads it."""

    return {
        finding_key(row): Stands(under_way=standing if standing.live else None, standing=standing, asked_by=asked_by)
    }


def _on_its_page() -> list[Told]:
    """A record's own page's rows, whose titles link nowhere: work whose latest
    word is said whole there, and a finding whose title says it all."""

    work = Finding(
        rule="example",
        subject="restart",
        claim="Example restart",
        crossed=Level(Tone.ATTENTION),
        gist="Restart example.service and read its health",
        primary=opens("Open run", "/jobs/runs/example-here/"),
    )
    alone = Finding(rule="example", subject="check", claim="An example check failed", crossed=Level(Tone.ATTENTION))
    return _rows((work, alone), _stands(work, Standing(RUNNING, url="/jobs/runs/example-here/"), "operator"))


def _wrapping() -> dict[str, Any]:
    """The Notifications page's rows whose words do not fit a phone's line: one urgent
    whose title fills it, one drawn from an old reading, and one whose sentence holds a word longer
    than the line."""

    page, press = read_link("subject", HOST, HOST_PAGE), opens("Open example", HOST_PAGE)
    urgent = Finding(
        rule="example",
        subject="disk",
        claim="The example disk is nearly full",
        crossed=Level(Tone.SERIOUS),
        gist="56 MB free.",
        subject_link=page,
        primary=press,
    )
    late = Finding(
        rule="example",
        subject="backup",
        claim="Example backup is late",
        crossed=Level(Tone.ATTENTION),
        gist="Last taken 3 days ago; 2 of 5 copies failed.",
        observed_at=DRAWN_AT - timedelta(days=9),
        reads=BACKUP_KIND,
        subject_link=page,
        primary=press,
    )
    unbroken = Finding(
        rule="example",
        subject="image",
        claim="Example image refused",
        crossed=Level(Tone.ATTENTION),
        gist=f"HQ refuses registry.example.com/{'example-' * 12}app.",
        subject_link=page,
        primary=press,
    )
    return {"items": _rows((urgent, late, unbroken)), "triage": True}


def _opened(key: str) -> Callable[[], dict[str, Any]]:
    """What the first opened row's decision holds under ``key``, as its open line draws it."""

    return lambda: {key: decision(opened_problems()[0])[key]}


# What raised a row, as its panel holds it: its rule, severity and key, and how old its reading is.
ORIGIN_PANEL = Example(
    '{% include "partials/_origin_panel.html#raised" %}',
    lambda: {
        "item": {"observed_at": DRAWN_AT, "since": DRAWN_AT},
        "facts": (
            Fact("Why", "Example.service failed 3 hours ago."),
            Fact("Domain", "Example area"),
            Fact("Rule", Listed("Example stale", Code("example.stale"), join="spaced")),
            Fact("Severity", Cell.state(Tone.ATTENTION.urgency)),
            Fact("Key", Code(f"example:finding:example.stale:{HOST}")),
        ),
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
# Two commands, the second with its note, then a press.
OPERATOR_STEPS = Example(
    context=lambda: {
        "steps": (*_opened("steps")()["steps"], OfferedPress(read_link("example.read", "Refresh", "/example/"))),
        "place": "example",
    }
)
# The pages HQ draws an icon for, each with its words, then one it names in words alone.
ICON_LINKS = Example(context=_opened("links"))
ICON_LINKS_STATES = {
    # Only pages HQ draws an icon for.
    "icons": Example(
        '{% include "partials/_icon_links.html" %}',
        lambda: {"links": [asdict(link) for link in _INVESTIGATIONS]},
    ),
}


def _glance() -> dict[str, Any]:
    """The dashboard's short list: rows of work titled by what the work is and where, two held
    ones an agent asked for, the second's Approve refused since what it changes moved, and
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
            Level(Tone.ATTENTION),
            said,
            primary=opens("", page),
            held=True,
        )
        for request, title, said in (
            (held, "Edit an internal DNS record: photos.example.com", "2 changes: answer, managed by HQ"),
            (behind, "Write a note on example-host-02", "Note: Ready for tonight"),
        )
        for page in (reverse("approvals:request", kwargs={"approval_id": request}),)
    )
    approved = [
        Finding(
            "approval",
            f"00000000-0000-4000-8000-00000000000{at}",
            f"Restart a service on example-host-0{at}",
            Level(Tone.SERIOUS if state == FAILED else Tone.ATTENTION),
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
        Finding("example", n, f"{n} is failing", Level(Tone.SERIOUS), "Failing job: test", primary=run)
        for n in ("example-app", "example-site")
    ]
    stands = _stands(failing[0], again)
    for each in (asked, waiting):
        waits = Standing(IDLE, word=ApprovalState.PENDING, url=each.primary.url if each.primary else "")
        stands |= _stands(each, waits, "example-agent")
    for each, state in zip(approved, (QUEUED, RUNNING, DONE, FAILED), strict=True):
        # A person who ran it themselves, named in one word, drawn as quiet as an agent's name.
        stands |= _stands(each, Standing(state, url=f"/jobs/runs/example-{state}/"), "operator")
    first, second, *rest = _rows((asked, waiting, *approved, *failing), stands)
    moved = Refused(MOVED)
    items = [
        {**first, "presses": [asdict(_decision_link(held, decision)) for decision in DECISIONS]},
        {
            **second,
            "presses": [asdict(_decision_link(behind, each, moved if each == APPROVE else None)) for each in DECISIONS],
        },
        *rest,
    ]
    return {"items": items, "grouped": True, "triage": True, "glance": True}


def _held_to_two() -> dict[str, Any]:
    """The dashboard's rows with more to say than their line holds: a failing check whose
    cause is a long line of its own, and one whose two presses are refused for one reason."""

    run = opens("Open run", "https://github.example/runs/1")
    said = (
        "Failing job: test (at Run the example suite). AssertionError: the example service answered 503 on"
        " /example/health/ and /example/ready/ in 12 of 12 tries, so no page of it was checked against its"
        " declared address, its certificate or the time it took to answer."
    )
    failing = Finding("example", "app", "example-app: Failing on main", Level(Tone.SERIOUS), said, primary=run)
    held = "00000000-0000-4000-8000-000000000010"
    refused = Finding(
        "approval", held, "Apply the example setup: Example change", Level(Tone.ATTENTION), "Preview failed", held=True
    )
    first, second = _rows((failing, refused))
    presses = [asdict(_decision_link(held, each, Refused(MOVED))) for each in DECISIONS]
    return {"items": [first, {**second, "presses": presses}], "grouped": True, "triage": True, "glance": True}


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
        return lambda: unreadable_notification(source_id, label, kept)

    gathered = gather_notifications(
        (source_id, label, unreadable(source_id, label, error), ()) for source_id, label, error in raised
    )
    return {"items": offered_rows(gathered_rows(gathered, {}), cli_principal()), "grouped": True}


NOTIFICATIONS_STATES = {
    # Sections that could not be read, one row for each error.
    "unreadable": Example('{% include "partials/_notifications.html" %}', _unreadable),
    # The dashboard's form, each row's meaning on its title's line.
    "glance": Example('{% include "partials/_notifications.html" %}', _glance),
    # A sentence too long for its row, held to two lines, and two presses refused for one reason, said once.
    "held": Example('{% include "partials/_notifications.html" %}', _held_to_two),
    # Rows whose words take a second line on a phone, Dismiss their last press.
    "wrapping": Example('{% include "partials/_notifications.html" %}', _wrapping),
    # Rows opened as the Notifications page draws them: what each opens onto starts
    # where its title does, commands in one column, a lone step close.
    "opened": Example(
        '{% include "partials/_notifications.html" %}', lambda: {"items": opened_problems(), "grouped": True}
    ),
    # Under a section's heading, Notifications' one Refresh at its end, beside
    # what the heading says, where no row draws its own; the last says no more
    # than its title, its Dismiss beside it.
    "refresh": Example(
        '{% section "Example" counts=items %}{% include "partials/_notifications.html" %}'
        '{% aside %}{% include "partials/_notifications.html#refresh" %}{% endsection %}',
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
