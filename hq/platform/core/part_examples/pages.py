"""The examples of a page's own parts: its head, its asks, its frame and its dialogs."""

from typing import Any
lazy from datetime import UTC, datetime, timedelta
lazy from uuid import UUID

lazy from django.contrib.auth import get_user_model
lazy from django.contrib.messages import ERROR, INFO, SUCCESS, WARNING
lazy from django.contrib.messages.storage.base import Message
lazy from django.contrib.sessions.backends.base import SessionBase
lazy from django.http import HttpRequest
lazy from django.template import engines
lazy from django.test import RequestFactory

from hq.platform.core.part_examples import DRAWN_AT, forms
from hq.platform.core.template_parts import Example
lazy from hq.domains.jobs.models import Job, JobState
lazy from hq.platform.application.absence import Unreadable
lazy from hq.platform.application.appearance import THEME_CHOICES, Theme
lazy from hq.platform.application.asks import DONE, FAILED, QUEUED, RUNNING, WAITING, Ask, Standing
lazy from hq.platform.application.command_center import DiscoveryItem
lazy from hq.platform.application.freshness import CURRENT, NEVER, STALE, Freshness, ReadCadence
lazy from hq.platform.application.pages import Page, PageAction, PageVisit
lazy from hq.platform.application.request.channel import TAILNET_CHANNEL
lazy from hq.platform.application.service_context import ServiceSection
lazy from hq.platform.application.tables import Cell, DataTable, Row, TableColumn
lazy from hq.platform.application.ui import PageNavigation, PageSection, button_classes
lazy from hq.platform.core import source
lazy from hq.platform.core.oidc import SIGNED_IN_SESSION_KEY
lazy from hq.platform.core.templatetags.action_tags import MOST_BESIDE


def _asked(label: str, *asks: Ask) -> dict[str, DataTable]:
    """A table named ``label`` of a connection for each ask, its read asked from its row."""

    rows = tuple(
        Row((Cell(name),), asks=(ask,)) for name, ask in zip(("example-main", "example-backup"), asks, strict=False)
    )
    return {"table": DataTable(label, (TableColumn("Name", kind="identifier"),), rows)}


def _signed_in() -> dict[str, Any]:
    """What the page frame reads of a signed-in example operator's request,
    as the context processors hand it to base.html: the sections, a group of
    them among them, the bar's button look, the theme and its choices, the connection's channel and
    the queue's count."""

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
                    {"label": "Example queue", "url": "action_items", "active": False},
                ),
            },
        ),
        "bar_button": button_classes("bar"),
        "THEME": Theme.SYSTEM,
        "THEME_CHOICES": THEME_CHOICES,
        "CONNECTION_CHANNEL": TAILNET_CHANNEL,
        "agents_paused": False,
        "profile_action_count": 3,
        "show_action_count": True,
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
                "items": (found("command", "Example restart", "Restart an example service", "Command"),),
            }
        ],
        "palette_count": 4,
        "match_total": 9,
    }


# The page frame's header, as every signed-in page draws it: the sections,
# the doorway to search, the queue's count and the person's menu, whose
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


MODAL = Example(
    '<a href="/example/" data-modal-open="example">Open</a>'
    '{% include "partials/_modal.html" with id="example" title="Example dialog" '
    'body_template="partials/_empty_state.html" %}',
    context={"message": "No example yet."},
)


MODAL_STATES = {
    # Reference text behind an info button in a section's body (partials/_about.html).
    "about": Example(
        '{% section "Example endpoint" %}<p>An example line of prose in the frame.</p>'
        '{% include "partials/_about.html" with id="example-about" title="Example notes"'
        ' lede="An example lede, the line under the dialog\'s title." body_template="partials/_empty_state.html"'
        ' message="An example paragraph of reference text." %}{% endsection %}'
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
        '{% include "partials/_modal.html" with id="example-sections" title="Example dialog" body_template=body %}',
        context=lambda: {
            "body": engines["django"].from_string(
                '{% section "Example one" %}<p>An example line in the first section.</p>{% endsection %}'
                '{% section "Example two" %}<p>An example line in the second section.</p>{% endsection %}'
            )
        },
    ),
}


# A trail of steps a word of two letters long: each is a small target, so
# the survey's small targets hold it by its spacing from the next, the
# slash between them belonging to neither.
PAGE_HEAD = Example(
    context=lambda: {
        "page": Page(
            title="Example",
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
            "page_aside": "control_plane/_playbooks_read.html",
            "sources": {
                "catalog": {"branch": "main", "author": "example-maintainer", "created_at": DRAWN_AT},
                "revision": "0123456789ab",
                "scan": True,
            },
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
        '{% include "partials/_error_page.html" with code="500" title="Something broke" '
        'body="The example error is in the log. Trying again is safe." request_id=request_id %}',
        {"request_id": "example-0123abcd.4567ef89.0123abcd4567"},
        heads_the_page=True,
    ),
    "linked": Example(
        '{% include "partials/_error_page.html" with code="500" title="Something broke" '
        'body="The example error is in the log. Trying again is safe." request_id=request_id error_url=error_url %}',
        {"request_id": "example-0123abcd.4567ef89.0123abcd4567", "error_url": "/errors/example-0123abcd/"},
        heads_the_page=True,
    ),
}


# A saved copy's About dialog body: what to try, its own pages as chips,
# and who made it.
DEMO_ABOUT = Example(context=lambda: {"saved_copy": DRAWN_AT})


# A saved copy's footer, which says from the page's corner what it is, and
# the About dialog its control opens.
DEMO_FOOT = Example(frame="after", context=lambda: {"HQ_REPOSITORY": source.REPOSITORY, "saved_copy": DRAWN_AT})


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
    # Beside a section's heading, as a queue's Refresh is: under way, saying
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
    # Waiting in a head with no reading line, with a long sentence, said on
    # one line in the gap beneath the head and cut there.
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


READING_AGE_STATES = {
    # A reading's age in each state that says something: a heartbeat on
    # time, out of date, a try that failed, the moment alone, none, and none
    # with why. Any other reading on time says nothing.
    "states": Example(
        '{% section "Example readings 4" %}{% facts %}'
        '{% fact "Example heartbeat" %}{% include "partials/_reading_age.html" with reading=heartbeat only %}{% endfact %}'
        '{% fact "Example stale" %}{% include "partials/_reading_age.html" with reading=stale only %}{% endfact %}'
        '{% fact "Example failing" %}{% include "partials/_reading_age.html" with reading=stale tried=tried only %}'
        "{% endfact %}"
        '{% fact "Example moment" %}{% include "partials/_reading_age.html" with at=at only %}{% endfact %}'
        '{% fact "Example never" %}{% include "partials/_reading_age.html" with reading=never only %}{% endfact %}'
        '{% fact "Example unread" %}{% include "partials/_reading_age.html" with unread=unread only %}{% endfact %}'
        "{% endfacts %}{% endsection %}",
        lambda: {
            "unread": Unreadable("The registry keeps ghcr.io/example/app private"),
            "never": Freshness(NEVER, None, ReadCadence(timedelta(minutes=5), timedelta(minutes=10)), by="Example"),
            "heartbeat": Freshness(
                CURRENT,
                DRAWN_AT - timedelta(minutes=1),
                ReadCadence(timedelta(hours=1), timedelta(hours=1), heartbeat=True),
            ),
            "tried": DRAWN_AT - timedelta(minutes=1),
            "stale": Freshness(
                STALE, DRAWN_AT - timedelta(days=3), ReadCadence(timedelta(hours=1), timedelta(hours=1))
            ),
            "at": DRAWN_AT - timedelta(hours=2),
        },
    ),
}


VISIT_REFRESH_STATES = {
    # A page that asks for its readings when opened: the note that ends its
    # head's first line, and a region that fills itself holding its own.
    "states": Example(
        '{% include "partials/_page_head.html" %}{% include "partials/_visit_refresh.html" with visit=page_visit %}'
        '{% section "Example host 2" %}<p>An example line.</p>{% endsection %}',
        lambda: {
            "page": Page(title="Example host 2", trail=(("Example machines", "/example/"),)),
            "page_visit": PageVisit("machine", "example-host-01"),
        },
        heads_the_page=True,
    ),
    # Its readings refused, said in a sentence longer than the offer of a
    # newer reading: whole where the line has the room, cut where it has not.
    "failed": Example(
        '{% include "partials/_page_head.html" %}{% include "partials/_visit_refresh.html" with visit=page_visit %}',
        lambda: {
            "page": Page(title="Example host 3", trail=(("Example machines", "/example/"),)),
            "page_visit": PageVisit("machine", "example-host-03"),
            "visit_standing": Standing(FAILED, note="The example host can't be read again: this is as it was saved."),
        },
        heads_the_page=True,
    ),
    "region": Example(
        '{% card element="div" data_example_region=True %}{% include "partials/_visit_refresh.html" with '
        'subject="page" name="example" refresh="[data-example-region]" %}<p>An example line.</p>{% endcard %}'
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


def _sections() -> dict[str, tuple[ServiceSection, ...]]:
    """A detail page's bands: one wide table whose rows are the latest of
    more, a short one, and a folded one of readouts."""

    runs = ServiceSection(
        "example-runs",
        "Example runs",
        ("Run", "State", "Started", "Took", "Host", "Note"),
        tuple(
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
        more_label="All runs",
        more_url="/example/runs/",
    )
    ports = ServiceSection("example-ports", "Example ports", ("Port", "Open to"), ((Cell("443"), Cell("Everyone")),))
    readouts = ServiceSection(
        "example-config",
        "Example configuration",
        ("Name",),
        ((Cell("example.conf"),),),
        readouts=(("example.conf", "listen 443\nserver_name example.com"),),
        folded=True,
    )
    return {"sections": (runs, ports, readouts)}


# A detail page's bands ({% include "partials/_page_sections.html" %}), the
# wide ones drawn ahead of the short ones.
PAGE_SECTIONS = Example(
    '{% include "partials/_page_sections.html" with spans_row=True %}'
    '{% include "partials/_page_sections.html" with spans_row=False %}',
    _sections,
)
