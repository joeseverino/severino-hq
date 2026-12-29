"""The examples of a page's own parts: its head, its asks, its frame and its dialogs."""

from typing import Any
lazy from dataclasses import replace
lazy from datetime import UTC, datetime, timedelta
lazy from uuid import UUID

lazy from django.contrib.auth import get_user_model
lazy from django.contrib.messages import ERROR, INFO, SUCCESS, WARNING
lazy from django.contrib.messages.storage.base import Message
lazy from django.contrib.sessions.backends.base import SessionBase
lazy from django.http import HttpRequest
lazy from django.test import RequestFactory

from hq.platform.core.part_examples import charts, forms
from hq.platform.core.template_parts import Example
lazy from hq.domains.jobs.models import Job, JobState
lazy from hq.platform.application.absence import Unreadable
lazy from hq.platform.application.appearance import THEME_CHOICES, Theme
lazy from hq.platform.application.asks import DONE, FAILED, QUEUED, RUNNING, WAITING, Ask, Standing
lazy from hq.platform.application.command_center import DiscoveryItem
lazy from hq.platform.application.display_words import Code
lazy from hq.platform.application.freshness import CURRENT, NEVER, STALE, Freshness, ReadCadence
lazy from hq.platform.application.labels import Listed
lazy from hq.platform.application.linked import Linked
lazy from hq.platform.application.page_body import (
    Asked,
    Band,
    Choice,
    Confirm,
    Empty,
    Filters,
    Form,
    Notice,
    Part,
    Readout,
    Section,
    Select,
    Split,
    Switch,
    charted,
    listed,
)
lazy from hq.platform.application.pages import Page, PageAction, PageVisit
lazy from hq.platform.application.pieces import Partial
lazy from hq.platform.application.quoted import Quoted
lazy from hq.platform.application.request.channel import TAILNET_CHANNEL
lazy from hq.platform.application.tables import Cell, DataTable, Fact, Field, Piece, Row
lazy from hq.platform.application.tone import Tone
lazy from hq.platform.application.ui import PageNavigation, PageSection, button_classes
lazy from hq.platform.core import source
lazy from hq.platform.core.oidc import SIGNED_IN_SESSION_KEY
lazy from hq.platform.core.part_examples.moment import DRAWN_AT
lazy from hq.platform.core.templatetags.action_tags import MOST_BESIDE


def _asked(label: str, *asks: Ask) -> dict[str, DataTable]:
    """A table named ``label`` of a connection for each ask, its read asked from its row."""

    rows = tuple(
        Row((Cell(name),), asks=(ask,)) for name, ask in zip(("example-main", "example-backup"), asks, strict=False)
    )
    return {"table": DataTable(label, (Field("Name", kind="identifier"),), rows)}


def _signed_in() -> dict[str, Any]:
    """What the page frame reads of a signed-in example operator's request,
    as the context processors hand it to base.html: the sections, a group of
    them among them, the bar's button look, the theme and its choices, the connection's channel and
    Notifications' count."""

    return {
        "SITE_NAME": "Example HQ",
        "user": get_user_model()(
            username="example-operator", first_name="Example", last_name="Operator", is_staff=True
        ),
        "nav_entries": (
            {"kind": "item", "label": "Dashboard", "url": "dashboard", "active": True},
            {
                "kind": "group",
                "label": "Example section",
                "active": False,
                "items": (
                    {"label": "Example search", "url": "search", "active": False},
                    {"label": "Example notifications", "url": "notifications", "active": False},
                ),
            },
        ),
        "bar_button": button_classes("bar"),
        "THEME": Theme.SYSTEM,
        "THEME_CHOICES": THEME_CHOICES,
        "CONNECTION_CHANNEL": {"label": TAILNET_CHANNEL.label, "tone": TAILNET_CHANNEL.tone(tailnet_here=True)},
        "agents_paused": False,
        "notification_count": 3,
        "show_notification_count": True,
    }


def _palette() -> dict[str, Any]:
    """Command Center's results for a term, as the search page hands them to
    the palette: the estate first, a group of records found by their words,
    then the commands, with more matches than it shows."""

    def found(kind: str, label: str, summary: str, destination: str, *badges: str) -> DiscoveryItem:
        return DiscoveryItem(kind, label, label, summary, "/example/", destination, badges)

    return {
        "q": "example",
        "palette_estate": [
            {
                "key": "estate",
                "label": "Machines, services and domains",
                "items": (
                    found("machine", "example-host-01", "An example machine", "Machine", "Online"),
                    found("service", "example.example.com", "An example service", "Service", "Public", "Proxied"),
                ),
            }
        ],
        "palette_search_groups": [
            {
                "scope": "projects",
                "label": "Projects",
                "items": (
                    {
                        "title": "Example project with a long descriptive name",
                        "badge": "example-01",
                        "url": "/example/",
                        "timestamp": datetime(2026, 3, 2, 9, 30, tzinfo=UTC),
                        "snippet": (("An ", False), ("example", True), (" line the search found.", False)),
                    },
                ),
            }
        ],
        "palette_groups": [
            {
                "key": "commands",
                "label": "Commands",
                "items": (found("command", "Example removal", "Remove an example and its history", "Command"),),
            }
        ],
        "palette_count": 4,
        "match_total": 9,
    }


# The page frame's header, as every signed-in page draws it: the sections,
# the doorway to search, Notifications' count and the person's menu, whose
# popovers the survey opens. Its long name is cut beside the mark; a short
# one fits whole on a phone's bar.
SITE_HEADER = Example(context=_signed_in, address="/example/", frame="before")

SITE_HEADER_STATES = {
    "short-name": Example(
        '{% include "partials/_site_header.html" %}',
        context=lambda: {**_signed_in(), "user": get_user_model()(username="ex", is_staff=True)},
        address="/example/",
        frame="before",
    ),
    # A session signed in hours before the catalog's moment, which the
    # person's menu says in hours.
    "signed-in-hours": Example(
        '{% include "partials/_site_header.html" %}',
        context=lambda: {**_signed_in(), "request": _signed_in_hours_ago(5)},
        frame="before",
    ),
}


def _signed_in_hours_ago(hours: int) -> HttpRequest:
    """The example operator's request at /example/, its session signed in ``hours`` before ``DRAWN_AT``."""

    request = RequestFactory().get("/example/")
    request.user = _signed_in()["user"]
    request.session = SessionBase()
    request.session[SIGNED_IN_SESSION_KEY] = (DRAWN_AT - timedelta(hours=hours)).isoformat()
    return request


def _stacked() -> tuple[Section, ...]:
    return (
        Section("Example one", Cell("An example line in the first section.")),
        Section("Example two", Cell("An example line in the second section.")),
    )


def _refused() -> Ask:
    return Ask("Update example", "/example/", refusal="Its connection is off.", fix_url="/example/setup/")


PAGE_BODIES = Example("{% page_bodies body %}", lambda: {"body": _stacked()})


MODAL = Example(
    '<a href="/example/" data-modal-open="example">Open</a>'
    '{% include "partials/_modal.html" with id="example" title="Example dialog" bodies=body %}',
    context=lambda: {"body": (Empty("No example yet."),)},
)


MODAL_STATES = {
    # Reference text behind an info button in a section's body (partials/_about.html).
    "about": Example(
        '{% section "Example endpoint" %}<p>An example line of prose in the frame.</p>'
        '{% include "partials/_about.html" with id="example-about" title="Example notes"'
        ' lede="An example lede, the line under the dialog\'s title." bodies=body %}{% endsection %}',
        context=lambda: {"body": (Cell("An example paragraph of reference text."),)},
    ),
    # A form its body holds, framed by the dialog alone.
    "form": Example(
        '<a href="/example/" data-modal-open="example-form">Open</a>'
        '{% include "partials/_modal.html" with id="example-form" title="Example dialog" '
        'body_template="partials/_form.html" %}',
        context=forms.FORM.context,
    ),
    # Sections its body stacks, framed by the dialog alone, a stack gap apart.
    "sections": Example(
        '<a href="/example/" data-modal-open="example-sections">Open</a>'
        '{% include "partials/_modal.html" with id="example-sections" title="Example dialog" bodies=body %}',
        context=lambda: {"body": _stacked()},
    ),
}


# A trail of steps a word of two letters long: each is a small target, so
# the survey's small targets hold it by its spacing from the next, the
# slash between them belonging to neither.
PAGE_HEAD = Example(
    context=lambda: {
        "page": Page(
            title="Example page",
            trail=(("Ex", "/example/"), ("Ex", "/example/ex/"), ("Example", "/example/ex/example/")),
        )
    },
    heads_the_page=True,
)


PAGE_HEAD_STATES = {
    # A page that names more controls beside its title (``page_beside``): a
    # decision's controls side by side, folded into the menu where the head
    # is too narrow for them.
    "many-actions": Example(
        '{% include "partials/_page_head.html" %}',
        lambda: {
            "page": Page(
                title="Example playbooks",
                actions=(
                    Ask("Example read", "/example/refresh/", title="Reads the example repository again."),
                    PageAction("View diff", "/example/scan/"),
                    PageAction._built(label="Adopt all", url="/example/adopt/", method="post"),
                    PageAction._built(label="Reject all", url="/example/reject/", method="post"),
                ),
            ),
            "page_beside": MOST_BESIDE,
            "page_status": ("Commit 0123456 on main by example-maintainer, adopted today",),
        },
        heads_the_page=True,
    ),
    # Every kind of control a head draws, beside its title and in its menu,
    # each a row at the menu's one inset: a link, a post of its own form (the
    # first the menu copies), one through the page's shared form, a dialog's
    # opener, an ask and one refused.
    "every-kind": Example(
        '{% include "partials/_page_head.html" %}',
        lambda: {
            "page": Page(
                title="Example decisions",
                actions=(
                    PageAction("View example", "/example/view/"),
                    PageAction._built(
                        label="Adopt all", url="/example/adopt/", method="post", sends={"variant": "all", "at": "1"}
                    ),
                    PageAction._built(label="Reject all", url="/example/reject/", method="post"),
                    PageAction("Edit example", "/example/edit/", modal="example-edit"),
                    Ask("Example read", "/example/refresh/", title="Reads the example repository again."),
                    PageAction("Example refused", "/example/refused/", refusal="Example reason."),
                ),
            ),
            "page_beside": MOST_BESIDE,
            # The page its own form returns to.
            "request": RequestFactory().get("/example/"),
        },
        heads_the_page=True,
    ),
}


# Each tone of a message's line, as a post's outcome is said, drawn where the
# entry stands: the page's list stands them in the window's corner, where
# four would stack over the entries around them.
MESSAGES = Example(
    '{% list %}{% include "partials/_messages.html#lines" %}{% endlist %}',
    context=lambda: {
        "messages": [
            Message(level, f"An example {name} message.")
            for level, name in ((SUCCESS, "success"), (INFO, "info"), (WARNING, "warning"), (ERROR, "error"))
        ]
    },
)


# An error page, which titles itself outside the page frame: one with the
# search field, as a missing page offers it, and one naming the request
# id its log line carries, long enough to break at its dots.
ERROR_PAGE = Example(
    context={
        "code": "404",
        "title": "Page not found",
        "body": "The example link may be old, or what it pointed to was deleted.",
        "search": True,
    },
    heads_the_page=True,
)


ERROR_PAGE_STATES = {
    "request": Example(
        '{% include "partials/_error_page.html" with code="500" title="Something went wrong" '
        'body="The example error is in the log. Trying again is safe." request_id=request_id %}',
        {"request_id": "example-0123abcd.4567ef89.0123abcd4567"},
        heads_the_page=True,
    ),
    "linked": Example(
        '{% include "partials/_error_page.html" with code="500" title="Something went wrong" '
        'body="The example error is in the log. Trying again is safe." request_id=request_id error_url=error_url %}',
        {"request_id": "example-0123abcd.4567ef89.0123abcd4567", "error_url": "/errors/example-0123abcd/"},
        heads_the_page=True,
    ),
}


# A saved copy's About dialog body: what to try, its own pages as chips,
# and who made it.
DEMO_ABOUT = Example(context=lambda: {"saved_copy": DRAWN_AT})
# As a trial and a seeded scratch server say it, which keep nothing.
DEMO_ABOUT_STATES = {"running": Example('{% include "partials/_demo_about.html" %}', lambda: {"saved_copy": None})}


# A saved copy's footer, which says from the page's corner what it is, and
# the About dialog its control opens.
DEMO_FOOT = Example(frame="after", context=lambda: {"HQ_REPOSITORY": source.REPOSITORY, "saved_copy": DRAWN_AT})
DEMO_FOOT_STATES = {
    "running": Example(
        '{% include "partials/_demo_foot.html" %}',
        lambda: {"HQ_REPOSITORY": source.REPOSITORY, "saved_copy": None},
        frame="after",
    )
}


# Command Center's palette as its dialog opens on it, waiting for its
# results; its results for a term, each kind of group with more than it
# shows; and a term nothing answers.
COMMAND_CENTER_STATES = {
    "results": Example('{% include "partials/_command_center.html#results" %}', _palette),
    "empty": Example('{% include "partials/_command_center.html#results" %}', {"q": "example-none"}),
}


ASK = Example(context=lambda: {"ask": ASK_STATES["states"].given()["idle"]})


ASK_STATES: dict[str, Example] = {
    # A "do this now" control in a section's body: one never pressed, beside
    # one whose work ended and says how.
    "states": Example(
        '{% section "Example readings 2" %}<p>{% include "partials/_ask.html" with ask=idle %}</p>'
        '<p>{% include "partials/_ask.html" with ask=done %}</p>{% endsection %}',
        lambda: {
            "idle": Ask("Read example-host-01", "/example/read/", title="Reads example-host-01 again."),
            "done": Ask(
                "Read example-host-01",
                "/example/read/",
                standing=Standing(DONE, note="Read 12 example records.", since=DRAWN_AT - timedelta(minutes=3)),
            ),
        },
    ),
    # While its work is under way: busy, its elapsed time ticking, a region
    # of its page asked for again as what it is drawn from changes.
    "running": Example(
        '{% section "Example readings 3" %}{% include "partials/_ask.html" with ask=ask %}{% endsection %}',
        lambda: {
            "ask": Ask(
                "Read example-host-01",
                "/example/read/",
                standing=Standing(
                    RUNNING,
                    note="Reading every example record example-host-01 holds, which takes a minute.",
                    since=DRAWN_AT - timedelta(seconds=40),
                    percent=40,
                ),
                follows="estate",
                primary=True,
            )
        },
    ),
    # In a row's cell, where its button says it failed and its sentence
    # opens under the row: one that failed with a long sentence.
    "in-a-row": Example(
        '{% section "Example connections 1" %}{% data_table table %}{% endsection %}',
        lambda: _asked(
            "Example connections 1",
            Ask(
                "Example read",
                "/example/read/",
                standing=Standing(
                    FAILED,
                    note="The example provider refused the credential, so nothing was read this time.",
                    since=DRAWN_AT - timedelta(minutes=8),
                ),
                compact=True,
            ),
        ),
    ),
    # Refused in a row's cell: its word after its button, its reason a press
    # of the word away, there and on the line the row opens to.
    "in-a-row-refused": Example(
        '{% section "Example connections 3" %}{% data_table table %}{% endsection %}',
        lambda: _asked(
            "Example connections 3",
            Ask(
                "Example approve",
                "/example/approve/",
                refusal="Its example checks are not passing. Approve it once they pass.",
                primary=True,
                compact=True,
            ),
        ),
    ),
    # In rows: one never pressed beside one whose press is answered, neither
    # row keeping a line for what its ask says, so a press moves nothing.
    "in-rows-idle-and-answered": Example(
        '{% section "Example connections 2" %}{% data_table table %}{% endsection %}',
        lambda: _asked(
            "Example connections 2",
            Ask("Example read", "/example/read/", title="Reads example-main again.", compact=True),
            Ask(
                "Example read",
                "/example/read-backup/",
                standing=Standing(DONE, note="Read 12 example records.", since=DRAWN_AT - timedelta(minutes=3)),
                compact=True,
            ),
        ),
    ),
    # Waiting its turn, given a sentence that only says its word again: its
    # button busy, and no line under the row.
    "waiting": Example(
        '{% section "Example feeds 1" %}{% data_table table %}{% endsection %}',
        lambda: _asked(
            "Example feeds 1",
            Ask(
                "Example read",
                "/example/read/",
                standing=Standing(QUEUED, note=WAITING, since=DRAWN_AT - timedelta(seconds=20)),
                follows="estate",
                compact=True,
            ),
        ),
    ),
    # Beside a section's heading, as the notifications' Refresh is: under way, saying
    # so before its button on the button's line, until its read's wait ends.
    "in-a-section-aside": Example(
        '{% section "Example problems 1" %}<p>Example problem</p>'
        '{% aside %}{% include "partials/_page_action.html" with action=ask only %}{% endsection %}',
        lambda: {
            "ask": Ask(
                "Example read",
                "/example/read/",
                standing=Standing(
                    RUNNING,
                    note="Refreshing…",
                    since=DRAWN_AT - timedelta(seconds=33),
                    until=DRAWN_AT + timedelta(minutes=14),
                ),
                follows="estate",
                compact=True,
            )
        },
    ),
    # The same once its wait ended with nobody answering: what failed, linked
    # to where it is looked into.
    "in-a-section-aside-unanswered": Example(
        '{% section "Example problems 2" %}<p>Example problem</p>'
        '{% aside %}{% include "partials/_page_action.html" with action=ask only %}{% endsection %}',
        lambda: {
            "ask": Ask(
                "Example read",
                "/example/read/",
                standing=Standing(
                    FAILED,
                    note="The controller did not answer within 15 minutes.",
                    since=DRAWN_AT - timedelta(minutes=16),
                    url="/example/controller/",
                ),
                compact=True,
            )
        },
    ),
    # As a page's own action, beside a link, in its head.
    "in-the-head": Example(
        '{% include "partials/_page_head.html" %}',
        lambda: {
            "page": Page(
                title="Example host",
                actions=(
                    Ask("Example read", "/example/read/", title="Reads example-host-01 again."),
                    PageAction("Example edit", "/example/edit/"),
                ),
            )
        },
        heads_the_page=True,
    ),
    # Ended badly on a page a trail leads to, with a long sentence, cut to the
    # room the trail leaves on its line.
    "in-the-head-trail": Example(
        '{% include "partials/_page_head.html" %}',
        lambda: {
            "page": Page(
                title="example-proxy",
                trail=(("Example machines", "/example/machines/"), ("example-host-01", "/example/host/")),
                actions=(
                    Ask(
                        "Example start",
                        "/example/start/",
                        standing=Standing(
                            FAILED,
                            note="The example host did not answer, so nothing was started on it and nothing changed.",
                            since=DRAWN_AT - timedelta(minutes=16),
                            url="/example/run/",
                        ),
                    ),
                    PageAction("Example edit", "/example/edit/"),
                ),
            )
        },
        heads_the_page=True,
    ),
    # Waiting in a head with no trail and no reading line, with a long
    # sentence, cut to the room between the title and its controls.
    "in-the-head-waiting": Example(
        '{% include "partials/_page_head.html" %}',
        lambda: {
            "page": Page(
                title="Example playbooks",
                actions=(
                    Ask(
                        "Example read",
                        "/example/refresh/",
                        standing=Standing(
                            QUEUED,
                            note=(
                                "Nothing has taken it; it last took work 3 hours ago. On the example host, "
                                "example-host automation starts the worker or says what it lacks."
                            ),
                            since=DRAWN_AT - timedelta(minutes=4),
                        ),
                        follows="estate",
                    ),
                ),
            )
        },
        heads_the_page=True,
    ),
    # Refused beside the title, its reason a page's real length: said whole
    # at the head's foot, wrapping where a phone's head is narrower.
    "in-the-head-refused": Example(
        '{% include "partials/_page_head.html" %}',
        lambda: {
            "page": Page(
                title="Example connections",
                lede="Example banks HQ reads.",
                actions=(
                    PageAction(
                        "Connect an example",
                        "/example/connect/",
                        primary=True,
                        refusal="HQ has no example sign-in. HQ has no key to open the stored example sign-ins.",
                    ),
                ),
            )
        },
        heads_the_page=True,
    ),
}


# A job under way, as far along as it knows; one waiting its turn, which
# knows nothing yet; one that failed with a long note.
JOB_PROGRESS = Example(
    context=lambda: {
        "job": Job(
            id=UUID(int=1),
            kind="example.import",
            label="Example import",
            state=JobState.RUNNING,
            percent=40,
            note="Read 40 of 100 example rows.",
            created_at=DRAWN_AT,
            heartbeat_at=DRAWN_AT,
        )
    },
)


JOB_PROGRESS_STATES = {
    "waiting": Example(
        '{% include "partials/_job_progress.html" %}',
        lambda: {"job": Job(id=UUID(int=2), kind="example.import", label="Example import", created_at=DRAWN_AT)},
    ),
    "failed": Example(
        '{% include "partials/_job_progress.html" %}',
        lambda: {
            "job": Job(
                id=UUID(int=3),
                kind="example.import",
                label="Example import of a file with a name long enough to wrap",
                state=JobState.FAILED,
                error="The example file has no header row, so none of its rows could be read as example records.",
                created_at=DRAWN_AT,
            )
        },
    ),
}


def _reading_ages() -> tuple[Fact, ...]:
    hourly = ReadCadence(timedelta(hours=1), timedelta(hours=1))
    stale = Freshness(STALE, DRAWN_AT - timedelta(days=3), hourly)
    ticking = replace(hourly, heartbeat=True)
    never = Freshness(NEVER, None, ReadCadence(timedelta(minutes=5), timedelta(minutes=10)), by="Example")
    tried = {"reading": stale, "tried": DRAWN_AT - timedelta(minutes=1)}
    return (
        Fact("Example heartbeat", Cell.reading(reading=Freshness(CURRENT, DRAWN_AT - timedelta(minutes=1), ticking))),
        Fact("Example stale", Cell.reading(reading=stale)),
        Fact("Example failing", Cell(piece=Piece(Partial.READING_AGE, tried, words="Could not be read"))),
        Fact("Example moment", Cell.reading(at=DRAWN_AT - timedelta(hours=2))),
        Fact("Example never", Cell.reading(reading=never)),
        Fact("Example unread", Cell.reading(unread=Unreadable("The registry keeps ghcr.io/example/app private"))),
    )


READING_AGE = Example(context=lambda: {"at": DRAWN_AT - timedelta(hours=2)})

READING_AGE_STATES = {
    # A reading's age in each state that says something: a heartbeat on
    # time, out of date, a try that failed, the moment alone, none, and none
    # with why. Any other reading on time says nothing.
    "states": Example(
        '{% section "Example readings 4" %}{% facts items=readings %}{% endsection %}',
        lambda: {"readings": _reading_ages()},
    ),
}


VISIT_REFRESH_STATES = {
    # A page that asks for its readings when opened: the note that ends its
    # head's first line.
    "states": Example(
        '{% include "partials/_page_head.html" %}{% include "partials/_visit_refresh.html" with visit=page_visit %}'
        '{% section "Example host 2" %}<p>An example line.</p>{% endsection %}',
        lambda: {
            "page": Page(title="Example host 2", trail=(("Example machines", "/example/"),)),
            "page_visit": PageVisit("machine", "example-host-01"),
        },
        heads_the_page=True,
    ),
    # Its readings refused: whole where the trail leaves the room, cut where
    # it does not.
    "failed": Example(
        '{% include "partials/_page_head.html" %}{% include "partials/_visit_refresh.html" with visit=page_visit %}',
        lambda: {
            "page": Page(title="Example host 3", trail=(("Example machines", "/example/"),)),
            "page_visit": PageVisit("machine", "example-host-03"),
            "visit_standing": Standing(FAILED, note="The example host can't be read again: this is as it was saved."),
        },
        heads_the_page=True,
    ),
    # A region that fills itself, its readings refused: said on the title's line of the page around it.
    "region": Example(
        '{% include "partials/_page_head.html" %}{% card element="div" data_example_region=True %}'
        '{% include "partials/_visit_refresh.html" with visit=page_visit refresh="[data-example-region]" %}'
        "<p>An example line.</p>{% endcard %}",
        lambda: {
            "page": Page(title="Example host 4"),
            "view": {"panel": "example"},
            "page_visit": PageVisit("page", "example"),
            "visit_standing": Standing(FAILED, note="The example host can't be read again: this is as it was saved."),
        },
        heads_the_page=True,
    ),
}


PAGE_NAVIGATION = Example(context=lambda: {"navigation": PAGE_NAVIGATION_STATES["states"].given()["page"].navigation})


PAGE_NAVIGATION_STATES: dict[str, Example] = {
    # A dense page's map, more links than a phone's row holds, over the
    # sections it opens.
    "states": Example(
        '{% include "partials/_page_head.html" %}{% include "partials/_page_navigation.html" with '
        "navigation=page.navigation %}{% for item in page.navigation.items %}"
        "{% section item.label id=item.id %}<p>An example line.</p>{% endsection %}{% endfor %}",
        lambda: {
            "page": Page(
                title="Example host",
                navigation=PageNavigation(
                    tuple(
                        PageSection(f"example-{number}", label)
                        for number, label in enumerate(
                            (
                                "Overview",
                                "Example readings 5",
                                "Example containers 3",
                                "Example certificates",
                                "Relationships",
                                "Example history",
                            )
                        )
                    )
                ),
            )
        },
        heads_the_page=True,
    ),
}


def _sections() -> dict[str, tuple[Part, ...]]:
    """A page's body: the facts it opens with, a table whose rows are the
    latest of more, a short one, one folded readout, a notice with its press and a quiet line."""

    runs = listed(
        ("Run", "State", "Started", "Took", "Host", "Note"),
        (
            (
                Cell(f"example-run-{at}", f"/example/runs/{at}/"),
                Cell.state(JobState.SUCCEEDED),
                Cell("2 hours ago"),
                Cell("40 s"),
                Cell("example-host-01"),
                Cell("An example note."),
            )
            for at in range(1, 4)
        ),
    )
    ports = listed(("Port", "Open to"), ((Cell("443"), Cell("Everyone")),))
    review = PageAction("Review and decide", "/example/approvals/")
    stop = PageAction("Stop example", "/example/stop/", boxed=True)
    return {
        "sections": (
            Notice("Example change waiting for your approval", "Nothing is written yet.", (review,)),
            Section("Example service", (Fact("Runs on", "example-host-01"), Fact("Version", Code("2.4.1")))),
            Section("Installed on", (Fact("Example proxy", "example-host-01"),), presses=(review, stop)),
            Section("Example runs", runs, more=Linked("All runs", "/example/runs/")),
            Section("Example ports", ports),
            Section("example.conf", Readout("listen 443\nserver_name example.com"), folded=True),
            Cell("Kept for 30 days."),
        )
    }


PAGE_SECTIONS = Example("{% page_sections sections %}", _sections)
PAGE_SECTIONS_STATES = {
    # A page that is one table, which its title heads, and the reference under it, which keeps its own heading.
    "table": Example(
        "{% page_sections sections %}",
        lambda: {
            "sections": (
                listed(("Example host", "Role"), ((Cell("example-host-01"), Cell("Proxy")),)),
                Cell("Read 5 minutes ago."),
                Section("Example readings", Band((Fact("Example hosts", "1"),)), folded=True),
            )
        },
    ),
    # A list something narrows.
    "filters": Example(
        "{% page_sections sections %}",
        lambda: {
            "sections": (
                Filters(
                    clear="/example/",
                    filtered=True,
                    shown=1,
                    total=3,
                    selects=(
                        Select("role", (("proxy", "Proxy"), ("store", "Store")), "proxy", "Example role", "role"),
                    ),
                    search="Filter by name",
                    says="1 needs attention.",
                ),
                listed(("Example host", "Role"), ((Cell("example-host-01"), Cell("Proxy")),)),
            )
        },
    ),
    # A fold whose body is read once it is opened, as it stands read.
    "asked": Example(
        "{% page_sections sections %}",
        lambda: {"sections": (Section("Example server", Asked("example_server", Cell("Reached.")), folded=True),)},
    ),
    # A page that is one form, and a section that holds one.
    "form": Example(
        "{% page_sections sections %}",
        lambda: {
            "sections": (
                Form(forms.ExampleForm(), "Save example", cancel="/example/", note="Saved for every example."),
                Section("Example lookup", Form(forms.ExampleForm(), "Look up", method="get")),
            )
        },
    ),
    # Headings a playbook or a person wrote: a role's task, twice, and figures, marks or another script alone.
    "named": Example(
        "{% page_sections sections %}",
        lambda: {
            "sections": tuple(
                Section(heading, Readout("changed: [example-host-01]"), folded=True)
                for heading in ("example_role : Copy", "example_role : Copy", "2024", "***", "Пример")
            )
        },
    ),
    # Figures that lead on keep their heading; a line of counts and a run of charts name themselves.
    "charts": Example(
        "{% page_sections sections %}",
        lambda: {
            "sections": (
                Section("Example week", Band((Fact("Hosts", 3),), size="lead"), more=Linked("All hosts", "/example/")),
                Section("Example counts", Band((Fact("Updates", 3), Fact("Releases", 7)), size="line")),
                *(charted(charts.readings(title, "", "Easy", "Hard")) for title in ("Example pace", "Example load")),
            )
        },
    ),
    # A choice of the page's view, over its headline figures, under a notice of several lines.
    "switched": Example(
        "{% page_sections sections %}",
        lambda: {
            "sections": (
                Notice("Example runs ended badly", ("Failed: one example", "Stopped: another"), tone="error"),
                Switch(
                    "Example window",
                    (Choice("7 days", "?days=7", current=True, count=12), Choice("28 days", "?days=28", count=0)),
                ),
                Section("Example traffic", Band((Fact("Views", 1234), Fact("Visits", 321)), size="large")),
            )
        },
    ),
    # What a press that cannot be taken back does, over it.
    "confirm": Example(
        "{% page_sections sections %}",
        lambda: {
            "sections": (
                Confirm(
                    (
                        Cell(
                            "Deletes",
                            parts=Listed(Cell("example-host-01", name=True), Cell("permanently."), join="spaced"),
                        ),
                    ),
                    PageAction("Delete example", "/example/", primary=True),
                    "/example/",
                ),
            )
        },
    ),
    # A main part with what stands beside it, a fold open from the start, and a notice whose press is refused.
    "beside": Example(
        "{% page_sections sections %}",
        lambda: {
            "sections": (
                Notice("Example host is behind", "It is one release back.", (_refused(),)),
                Split(
                    Section("Example month", Cell("What the page is about."), moment=DRAWN_AT.date(), when="month"),
                    (
                        *_stacked(),
                        Section(
                            "Example record", (Fact("Requested by", Quoted("example-agent")),), folded=True, opened=True
                        ),
                    ),
                ),
            )
        },
    ),
    # A page opened to ask what it lists: its search takes the keyboard and answers under it.
    "asks": Example(
        "{% page_sections sections %}",
        lambda: {
            "sections": (
                Filters(search="Search", query="example", asks=True, says="1 match"),
                Section("Example results", listed(("Example host",), ((Cell("example-host-01"),),))),
            )
        },
    ),
    # A page with nothing to show, filled by its own way, and a section with nothing in it.
    "empty": Example(
        "{% page_sections sections %}",
        lambda: {
            "page": Page(title="Example hosts", actions=(PageAction("Add a host", "/example/add/", primary=True),)),
            "sections": (Empty("No example hosts yet."), Section("Example grants", Empty("No example grants."))),
        },
    ),
}
STATUS_LINE = Example(
    "{% status_line parts %}",
    lambda: {
        "parts": (
            Cell.toned("Running", Tone.GOOD),
            "An example role",
            Listed(Cell("Tailnet", muted=True), Cell("192.0.2.10", readout=True), join="spaced"),
        )
    },
)
