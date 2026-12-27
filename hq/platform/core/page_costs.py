"""What each page costs to draw, rendered in this process on its own database: the queries it
makes, the records its tables hold and the HTML it sends.

`manage.py page_costs` walks it for perf and for a release's rehearsal on a copy of production's
data (controller/host/rehearse.go), so the numbers come from the measured release's own code. A
repeat of a statement is a query the page runs again for another row (N+1), so
`repeated_queries` grows with the rows a page draws. A page is measured settled: on an ask that
derives nothing, after another that did not, so what it sent is its own (``cost``).

The walk reads as the active operator who signed in last, through a session of its own that
records no sign-in, lasts minutes at most, is deleted when the walk ends and is never printed, and
asks as a browser does through HQ's proxy: over HTTPS, at the site's own host. A starting web
process visits the listed pages the same way once (``visit_listed``).
"""

import gc
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import timedelta
from html.parser import HTMLParser
from importlib import import_module
from typing import Any, NamedTuple, override

lazy from django.conf import settings
lazy from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, get_user_model
lazy from django.db import connection
lazy from django.test import Client
lazy from django.utils import timezone

lazy from hq.platform.application.derivations import DERIVATIONS, counting
lazy from hq.platform.application.derived_flight import behind_requests
lazy from hq.platform.application.derived_store import storing
lazy from hq.platform.application.pages import listed_routes
lazy from hq.platform.application.plugins import installed_plugins
lazy from hq.platform.application.request.identity import signed_in
lazy from hq.platform.application.role_choices import Role
lazy from hq.platform.application.routes import reverse
lazy from hq.platform.core import redirects, revisions

host = logging.getLogger("severino.host")

# How long the walk's session could sign a request in, were the process to end before it deletes it.
LASTS = timedelta(minutes=5)
# Why a walk measured nothing, in the document it writes.
NO_OPERATOR = "no active operator to sign in as"
SIGNED_OUT = "the walk was answered signed out"
# Elements that never hold others, so never close.
_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)
# The most times a page is asked for it to settle (``cost``).
ASKS = 4
# The table a statement writes.
_WRITES = re.compile(r'\s*(?:INSERT|REPLACE|UPDATE|DELETE)\b[^"]*"(\w+)"', re.IGNORECASE)
# A table body's rows that are no record: a group's heading, and the line held beneath an open row.
_NOT_RECORDS = frozenset({"row-group", "row-detail"})
# A group's heading is drawn once for many records, so its markup is the page's, not a record's.
_GROUPING = frozenset({"row-group"})
# The page a start leaves to its first reader: it draws HQ's whole API document, for a few seconds
# every reader would share the interpreter with, and is the page opened least.
_UNVISITED = "api_reference:reference"


def listed_pages() -> list[str]:
    """The address of each page a reader finds by the navigation or the header."""

    return list(dict.fromkeys(reverse(route) for route in listed_routes()))


def walk(pages: list[str]) -> dict[str, Any]:
    """The document `page_costs` prints: the release's revision, the extensions it composed, and
    each page's costs by its address, or why none was measured."""

    said: dict[str, Any] = {
        "revision": settings.SEVERINO_HQ_REVISION,
        "extensions": [{"id": plugin.id, "version": plugin.version} for plugin in installed_plugins()],
        "pages": {},
    }
    try:
        with closing(as_operator(pages)) as asked:
            said["pages"] = {page: cost(client, page) for page, client in asked}
    except _NoOperator:
        return said | {"unread": NO_OPERATOR}
    except _SignedOut:
        return said | {"unread": SIGNED_OUT}
    return said


def visit_listed(between: Callable[[], bool] = lambda: True) -> int:
    """Ask each listed page but the API reference once, behind every reader's request, while
    ``between``, run before each, says to go on; how many were asked. A starting process does, so
    no reader's visit is its first (ahead.keeping), what it has loaded by the end is left out of
    later collections (``_keep_loaded``), and a handover and a release's rehearsal wait for what it
    logs then (controller/host/run.go, webVisited)."""

    started, visited = time.monotonic(), 0
    pages = [page for page in listed_pages() if page != reverse(_UNVISITED)]
    try:
        with closing(as_operator(pages, between)) as asked:
            for page, client in asked:
                with behind_requests():
                    visits(client, page)
                visited += 1
    except _NoOperator:
        host.info("ahead.first_visits_no_operator")
    finally:
        _keep_loaded()
        host.info("ahead.first_visits pages=%d ms=%d", visited, (time.monotonic() - started) * 1000)
    return visited


def _keep_loaded() -> None:
    """Leave what this process has loaded out of every collection to come.

    A full collection walks every object the collector tracks while every thread waits, and most
    of them, the modules, models, routes and templates, live as long as the process. A frozen
    object is still freed when its last reference goes. Only a cycle among them never is, so what
    is already garbage is collected first.
    """

    gc.collect()
    gc.freeze()


def as_operator(pages: list[str], between: Callable[[], bool] = lambda: True) -> Generator[tuple[str, Client]]:
    """Each of ``pages`` while ``between``, run before each, says to go on, with a client that
    reads as the active operator who signed in last."""

    operator = (
        get_user_model()
        ._default_manager.filter(person_role__role=Role.OPERATOR, is_active=True)
        .order_by("-last_login", "pk")
        .first()
    )
    if operator is None:
        raise _NoOperator
    session = _session(operator)
    client = Client(HTTP_HOST=settings.SEVERINO_SITE_HOST, raise_request_exception=False)
    client.cookies[settings.SESSION_COOKIE_NAME] = session.session_key
    try:
        for page in pages:
            if not between():
                return
            yield page, client
    finally:
        session.delete()


def _session(user):
    """A saved session that reads as ``user``'s, made without signing them in.

    Saved, because a page reads its session from the store by its cookie, and with single sign-on
    on, one whose renewal is due ends where nothing renews it (``oidc.HQSessionRenewal``),
    whoever the request names. ``login`` would record a sign-in on every walk."""

    session = import_module(settings.SESSION_ENGINE).SessionStore()
    session[SESSION_KEY] = user._meta.pk.value_to_string(user)
    session[BACKEND_SESSION_KEY] = settings.AUTHENTICATION_BACKENDS[0]
    session[HASH_SESSION_KEY] = user.get_session_auth_hash()
    # As a moment: a number of seconds would start again at each save.
    session.set_expiry(timezone.now() + LASTS)
    session["oidc_id_token_expiration"] = session.get_expiry_date().timestamp()
    session.save()
    return session


class _NoOperator(Exception):
    """No active operator to read the pages as."""


class _SignedOut(Exception):
    """A page answered someone other than the operator the walk signed in as, so its costs would
    be a signed-out reader's."""


def cost(client: Client, page: str) -> dict[str, int | str]:
    """What ``page`` costs once an ask of it and the one before derived nothing.

    An ask that derives cannot stand for it: the derivation's queries are not the page's, and the
    page finds some of its own reads already made. Nor can the first after it, which has yet to
    read its stored answers together. A page that does not settle within ``ASKS`` says which
    derivation kept running (``unsettled``) and what moved it (``moved``)."""

    quiet, again, before = False, ("", ""), _Ask({}, {}, [])
    # No reader waits on the walk, so what it derives is stored once its turn to write comes.
    with storing():
        for _ in range(ASKS):
            found = revisions.read()
            with counting() as (ran, _served):
                response, requests = visits(client, page)
            if signed_in(response.wsgi_request) is None:
                raise _SignedOut(page)
            ask = _Ask(found.counts if found is not None else {}, ran, requests)
            if ran:
                again = _kept_running(ask, before)
            elif quiet:
                again = ("", "")
                break
            quiet, before = not ran, ask
    body = response.getvalue()
    rows = data_rows(body.decode("utf-8", errors="replace"))
    return {
        "status": response.status_code,
        "queries": queries(*requests),
        "repeated_queries": sum(repeats(sent).total() for sent in requests),
        "rows": rows.records,
        "html_bytes": len(body),
        "row_html_bytes": rows.html_bytes,
        "unsettled": again[0],
        "moved": again[1],
    }


class _Ask(NamedTuple):
    """One ask of a page: the tables' revisions as it began, what it derived, and each request's statements."""

    revisions: Mapping[str, int]
    ran: Mapping[str, int]
    sent: list[Counter[str]]


def _kept_running(ask: _Ask, before: _Ask) -> tuple[str, str]:
    """A derivation ``ask`` ran, and the tables it reads that something other
    than the page wrote since ``before``: none where it ran on both all the
    same, which is the release's own fault, an answer it never keeps."""

    wrote = {found[1] for sent in before.sent for sql in sent if (found := _WRITES.match(sql))}
    written = {name for name, count in ask.revisions.items() if count != before.revisions.get(name)} - wrote
    moved = {name: ", ".join(sorted(filter(DERIVATIONS[name].reads_table, written))) for name in ask.ran}
    unkept = next((name for name in ask.ran if name in before.ran and not moved[name]), "")
    first = next(iter(ask.ran))
    return (unkept, "") if unkept else (first, moved[first] or "the clock")


def visits(client: Client, page: str) -> tuple[Any, list[Counter[str]]]:
    """The answer ``page`` lands on, and what each request it took sent: a page that
    redirects to another is two visits, and a repeat is within one. A redirect out of HQ is the
    answer, which the test client would otherwise ask of HQ under another host, as would a
    redirect to HQ's own address."""

    requests: list[Counter[str]] = []

    def ask(address: str):
        with sending() as sent:
            requests.append(sent)
            return client.get(address, secure=True)

    return redirects.follow(ask, page)[1], requests


@contextmanager
def sending() -> Iterator[Counter[str]]:
    """Each SQL statement the block sends, by its text before its parameters,
    and how many times: a statement sent again for another row is a repeat."""

    sent: Counter[str] = Counter()

    def record(execute, sql, params, many, context):
        sent[sql] += 1
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record):
        yield sent


def queries(*sent: Counter[str]) -> int:
    """Every statement ``sending`` counted."""

    return sum(each.total() for each in sent)


def repeats(sent: Counter[str]) -> Counter[str]:
    """Each statement ``sending`` counted more than once, by its text, and how many times after
    the first: the one definition of a repeat, which the release record and the page budgets read."""

    return Counter({sql: times - 1 for sql, times in sent.items() if times > 1})


class Rows(NamedTuple):
    """The records a page's tables hold, and the bytes of HTML their rows take, each record's
    held-back line included: what the page spends per record, apart from what it spends once."""

    records: int
    html_bytes: int


class _Rows(HTMLParser):
    """Counts the records a reader meets in a page's tables, as the browser gates select them
    (`main .data-table > tbody > tr`), leaving out the rows that hold no record of their own, and
    measures the HTML of every row a record draws."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.html = html
        self.line_starts = [0, *(index + 1 for index, char in enumerate(html) if char == "\n")]
        self.open: list[tuple[str, frozenset[str]]] = []
        self.rows = 0
        # The depth in ``open`` of the row being measured, and where in the text it starts.
        self.measuring: tuple[int, int] | None = None
        self.row_bytes = 0

    def _offset(self) -> int:
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = frozenset((dict(attrs).get("class") or "").split())
        if tag == "tr" and self._in_body():
            self.rows += 0 if classes & _NOT_RECORDS else 1
            if not classes & _GROUPING:
                self.measuring = (len(self.open), self._offset())
        if tag not in _VOID:
            self.open.append((tag, classes))

    def _in_body(self) -> bool:
        return (
            len(self.open) >= 2
            and self.open[-1][0] == "tbody"
            and self.open[-2][0] == "table"
            and "data-table" in self.open[-2][1]
            and any(tag == "main" for tag, _ in self.open)
        )

    @override
    def handle_endtag(self, tag: str) -> None:
        for depth in range(len(self.open) - 1, -1, -1):
            if self.open[depth][0] == tag:
                del self.open[depth:]
                if self.measuring and depth <= self.measuring[0]:
                    end = self.html.find(">", self._offset()) + 1 or len(self.html)
                    self.row_bytes += len(self.html[self.measuring[1] : end].encode())
                    self.measuring = None
                return


def data_rows(html: str) -> Rows:
    """The records the tables of a page's main region hold, and the HTML their rows take."""

    reader = _Rows(html)
    reader.feed(html)
    reader.close()
    return Rows(reader.rows, reader.row_bytes)
