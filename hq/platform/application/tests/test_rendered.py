"""Every page, as rendered, against the rules a page cannot be allowed to break.

The interface checks read source, and source can say one thing in many ways; a
page is one thing. This signs in, seeds the example estate with each installed
extension's demo beside it, starts from every route that takes no argument and
follows the links it finds, so detail pages are reached without anyone listing
them. The plugin check crawls the pages an extension reaches the same way
(``installed_pages``).

Every page it reaches must answer, and each must have one heading, no form inside a form, no id used
twice, a place for each link and control that names one, a dialog for each control that opens one,
no problem loose between its cards, no record kind said by its id, and no em dash or count that disagrees with its noun ("1 resources",
"account(s)") in what it says. No template asks a record for a name it has not got, which Django
draws as nothing. No answer, a fragment's included, writes a style: HQ's policy takes one only from
a sheet of its own origin.

Drawing them runs every derivation the host declares, each refused a table it did not name
(``SEVERINO_STRICT_READS``), and each answer is stored, read back equal and held until the clock it
read would move it.

Each installed extension answers its part of the shared pages from what is stored.

A viewer then opens each address that crawl asked, and each their own pages
link to: every one answers, if only to refuse them, and every link they are drawn opens. So do they
in a demo, where none holds a private value (``test_private_fields.told_in_a_demo``).
"""

import logging
import pickle
import re
import sys
from collections import Counter, deque
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import is_dataclass
from html.parser import HTMLParser
from unittest import mock
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.http import HttpResponse
from django.template import VariableDoesNotExist
from django.test import Client, TestCase, override_settings, tag
from django.urls import resolve, reverse
from django.utils import timezone
from django.views.generic.base import TemplateResponseMixin

from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.api.testing import ContractClient
from hq.platform.api.tests.tokens import ISSUER, RESOURCE, _serving, _token
from hq.platform.core import derived_cache, page_costs, revisions, seeds
from hq.platform.core.example_estate.agents import example_viewer
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.testing import SignedInTestCase

from .. import answer_clock, automation_sources, derivations, derived_store, expiry, moments
from ..calendar import calendar_sources
from ..pages import Page
from ..plugin_testing import HALF_A_YEAR, providers_derived_again
from ..plugins import installed_plugins
from ..projection import projection_scope
from ..record_pages import RecordListMixin, RecordPageMixin
from ..routes import routed
from .addresses import address
from .test_private_fields import told_in_a_demo

# Routes that are not pages: machine endpoints, downloads, polled status, and
# anything that acts when fetched.
SKIPPED = re.compile(
    r"^/(api|mcp|static|media|accounts|oidc|health|csp-report)/"
    r"|/(export|download|file|report|count|glance|logout|refresh|callback|complete|status)/"
    r"|\.(json|csv|md|pem|txt|ics)$"
)
# Past any estate's pages: a crawl that gets here is following addresses that never end.
PAGE_LIMIT = 2000

# Words ending in "s" that are not plurals, so "1 needs" and "1 status" pass.
NOT_PLURAL = frozenset(
    {
        "access",
        "across",
        "address",
        "alias",
        "always",
        "analysis",
        "applies",
        "bonus",
        "canvas",
        "class",
        "does",
        "focus",
        "has",
        "is",
        "its",
        "less",
        "lens",
        "news",
        "needs",
        "pass",
        "plus",
        "process",
        "series",
        "status",
        "this",
        "unless",
        "was",
        "yes",
        "ms",
    }
)
_CELLS = frozenset({"th", "td", "dt", "dd", "li", "h1", "h2", "h3", "h4", "p"})
ONE_PLURAL = re.compile(r"(?<![\d.,:/-])\b1 ([a-z]+s)\b")
BRACKETED = re.compile(r"[a-z]\((?:s|es|ies)\)")
# A record kind as code names it, which a page says by its label.
KIND = re.compile(rf"\b(?:{'|'.join(re.escape(kind) for kind in sorted(PROVIDERS) if '.' in kind)})\b")
# The tables a stored answer and its freshness are kept in.
STORE = ("hq_derived", "core_revision")


def _routes():
    """Every route, with the path it answers: each argument a value its converter takes."""

    for route in routed():
        if "(?P" in route.path:
            yield route, ""
            continue
        yield route, re.sub(r"[\^$]", "", address(route.path))


def _page_routes():
    """Every route that takes no argument, as its path."""

    for route, path in _routes():
        if path and "<" not in route.path and not SKIPPED.search(path):
            yield path


# Elements with no end tag, so never left open.
_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)


# The attributes that name other elements of the page by their ids: what a control
# opens, sends or drives, and what an element is said by. One naming none does nothing.
_POINTS = ("for", "form", "list", "popovertarget", "commandfor", "aria-controls", "aria-labelledby", "aria-describedby")


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.form_depth = 0
        self.nested_forms = 0
        self.ids: dict[str, int] = {}
        self.h1 = 0
        self.links: list[str] = []
        # Each id an element names, with the attribute that names it.
        self.named: dict[str, str] = {}
        self.text: list[str] = []
        self._hidden = 0
        # Open elements, each with its classes.
        self._open: list[tuple[str, list[str]]] = []
        self.unwrapped_tables = 0
        # Whether a card has opened, less the problems' own place above the page,
        # and how many problems stand outside every card, after one.
        self._carded = False
        self.loose = 0
        # Whether it names the pages it opens from.
        # Each element that writes a style the policy refuses.
        self.styled: list[str] = []
        # Each stop for the keyboard that no reader sees.
        self.unseen: list[str] = []
        # Each open template, marked when it is a shadow root. What a shadow
        # root holds is a tree of its own (the Design page's examples, each in
        # the frame the component catalog holds it to): its headings, ids,
        # forms, links and styles are no part of the page's.
        self._templates: list[bool] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "table" and "data-table" in classes and not self._within("table-scroll"):
            self.unwrapped_tables += 1
        if tag not in _VOID:
            self._open.append((tag, classes))
        if tag in {"script", "style", "template"}:
            self._hidden += 1
        if tag == "template":
            self._templates.append("shadowrootmode" in attrs)
        if any(self._templates):
            return
        if tag == "style":
            self.styled.append("<style>")
        elif "style" in attrs:
            self.styled.append(f'<{tag} style="{(attrs["style"] or "")[:80]}">')
        if "visually-hidden" in classes and attrs.get("tabindex") == "0":
            self.unseen.append(f'<{tag} class="{attrs["class"]}">')
        if tag == "form":
            self.form_depth += 1
            self.nested_forms += self.form_depth > 1
        if tag == "h1":
            self.h1 += 1
        self._carded = self._carded or ("card" in classes and attrs.get("id") != "problems-here")
        self.loose += "data-notification-row" in attrs and self._carded and not self._within("card")
        if attrs.get("id"):
            self.ids[attrs["id"]] = self.ids.get(attrs["id"], 0) + 1
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        # What a closed control opens may be drawn only as it opens.
        if attrs.get("aria-expanded") != "false":
            self.named.update((name, f"<{tag} {by}>") for by in _POINTS for name in (attrs.get(by) or "").split())
            if opens := attrs.get("data-modal-open"):
                self.named[f"modal-{opens}"] = f"<{tag} data-modal-open>"

    def _within(self, css: str) -> bool:
        return any(css in classes for _tag, classes in self._open)

    def handle_endtag(self, tag):
        # A cell's words end with it, so a heading's count never reads as the
        # number of what the next cell names ("Events 1", "photos.example.com").
        if tag in _CELLS:
            self.text.append(" | ")
        for index in range(len(self._open) - 1, -1, -1):
            if self._open[index][0] == tag:
                del self._open[index:]
                break
        if tag in {"script", "style", "template"}:
            self._hidden = max(self._hidden - 1, 0)
        if tag == "template" and self._templates:
            self._templates.pop()
            return
        if tag == "form" and not any(self._templates):
            self.form_depth = max(self.form_depth - 1, 0)

    def handle_data(self, data):
        if not self._hidden:
            self.text.append(data)


def _draws_records(view) -> bool:
    """Whether ``view`` draws a page of one record, or a kind's list, from its kind's read."""

    if not isinstance(view, type):
        return False
    return issubclass(view, RecordListMixin) or (
        issubclass(view, RecordPageMixin) and issubclass(view, TemplateResponseMixin)
    )


def _pages_linked(links) -> Iterator[tuple[str, str]]:
    """Each page of this site ``links`` lead to, as its path and query."""

    for href in links:
        parts = urlsplit(href)
        if not (parts.scheme or parts.netloc or SKIPPED.search(parts.path)) and parts.path.startswith("/"):
            yield parts.path, parts.query


def _leads_nowhere(href: str, at: str, crawled: Mapping[str, _Page]) -> bool:
    """Whether a link on the page ``at`` names a place, by its id, that the page it opens lacks."""

    parts = urlsplit(href)
    if parts.scheme or parts.netloc or parts.query or not parts.fragment:
        return False
    opened = crawled.get(parts.path or at)
    return opened is not None and parts.fragment not in opened.ids


class _NotThere(logging.Handler):
    """Each name a template asked a record for that its type has not got, as
    Django logs the lookup it then draws as nothing: a field renamed or
    dropped, and still drawn from."""

    def __init__(self, found: set[str]):
        super().__init__(logging.DEBUG)
        self.found = found

    def emit(self, record):
        error = record.exc_info[1]
        if isinstance(error, VariableDoesNotExist) and is_dataclass(held := error.params[1]):
            self.found.add(f"a template asks {type(held).__qualname__} for {error.params[0]}, which it has not got")


class Crawl:
    """Every page the signed-in ``client`` reaches from the routes that take no argument."""

    # What each page is read into, and whether it is asked over HTTPS.
    page_type = _Page
    secure = False

    def crawl(self, refused: list[str], asked: set[str] | None = None):
        """Each page and its path; what fails is added to ``refused``, and each address read to ``asked``."""

        routes = self.starts()
        queue = deque(sorted(routes))
        seen = set[str]() if asked is None else asked
        while queue:
            path = queue.popleft()
            if len(seen) == PAGE_LIMIT:
                raise AssertionError(f"The crawl read {PAGE_LIMIT} pages and still had {path} to read.")
            if path in seen or SKIPPED.search(path):
                continue
            seen.add(path)
            response = self.client.get(path, secure=self.secure)
            if response.status_code in {301, 302, 303, 307, 308}:
                queue.append(urlsplit(response["Location"]).path)
                continue
            # A route that refuses a GET is an action, not a page (GetHasNoEffectTests).
            if response.status_code == 405 and path in routes:
                continue
            if response.status_code != 200:
                refused.append(f"{path}: answered {response.status_code}")
                continue
            if "text/html" not in response.get("Content-Type", ""):
                continue
            html = response.content.decode()
            page = self.page_type()
            page.feed(html.replace("<wbr>", ""))  # a place a name may break parts no word
            if page.styled:
                refused.append(f"{path}: writes a style the policy refuses: {', '.join(page.styled[:5])}")
            head = response.context.get("page") if response.context else None
            if isinstance(head, Page) and head.title in dict(head.trail):
                refused.append(f"{path}: its trail repeats its title, {head.title!r}")
            # A fragment fetched into another page (a deferred panel) is judged
            # as part of that page, not as a page of its own.
            if "<main" in html:
                yield path, page
            queue.extend(
                to for to, query in _pages_linked(page.links) if not query and to not in seen and self.follows(path, to)
            )

    def failing(self, addresses: Iterable[str]) -> list[str]:
        """What fails as the signed-in ``client`` opens ``addresses`` and what
        its own pages link to: an address that answers with a failure, or a
        link to a page that does not open."""

        self.client.raise_request_exception = False
        answers: dict[str, int] = {}
        linked: dict[str, str] = {}
        queue = deque(sorted(addresses))
        while queue:
            path = queue.popleft()
            if path in answers:
                continue
            response = self.client.get(path, secure=self.secure, follow=True)
            answers[path] = response.status_code
            if response.status_code != 200 or "text/html" not in response.get("Content-Type", ""):
                continue
            page = self.page_type()
            page.feed(response.content.decode())
            onward = {to: path for to, _query in _pages_linked(page.links) if self.follows(path, to)}
            linked = onward | linked
            queue.extend(onward)
        return [
            *(f"{path}: answered {status}" for path, status in answers.items() if status >= 500),
            *(f"{at}: links to {to}, which answered {answers[to]}" for to, at in linked.items() if answers[to] != 200),
        ]

    def starts(self) -> set[str]:
        """The addresses the crawl begins from."""

        return set(_page_routes())

    def follows(self, at: str, to: str) -> bool:
        """Whether the crawl goes on from the page at ``at`` to the one it links at ``to``."""

        return True


# What reads the clock for a derivation, and holds its answer to the moment it read.
_CLOCK_PRIMITIVES = frozenset(
    each.__file__ for each in (answer_clock, derivations, derived_store, derived_cache, moments, expiry)
)


@contextmanager
def _answers_held(problems: list[str]) -> Iterator[Counter[str]]:
    """How many times each derivation runs in the block, begun with nothing
    stored; one whose answer is not read back as it was, or that reads the
    clock past the primitives, so that nothing says when it lapses, is added to ``problems``."""

    now, pickled, host = timezone.now, derived_store.pickled, str(settings.BASE_DIR / "hq")
    found: set[str] = set()

    def read():
        caller = sys._getframe(1)
        while caller.f_code.co_filename == timezone.__file__:
            caller = caller.f_back
        where, frame = caller.f_code.co_filename, answer_clock.FRAME.get()
        # A test's clock stands in for the cache's, which stamps what it stores.
        ours = where.startswith(host) and not where.endswith("testing.py")
        if frame is not None and ours and where not in _CLOCK_PRIMITIVES:
            found.add(f"{where.removeprefix(host)}:{caller.f_lineno} reads the clock itself inside {frame.name}")
        return now()

    def kept(value):
        if (stored := pickled(value)) is None or pickle.loads(stored) != value:
            found.add(f"a derived {type(value).__qualname__} is not read back as it was: {value!r:.200}")
        return stored

    caches[derived_cache.CACHE_ALIAS].clear()
    with (
        mock.patch.object(timezone, "now", read),
        mock.patch.object(derived_store, "pickled", kept),
        derivations.counting() as (ran, _served),
    ):
        yield ran
    problems.extend(sorted(found))


def _answers_of_extensions() -> Iterator[str]:
    """Each part of a shared page an installed extension does not answer from
    what is stored, and each calendar source that reads its rows one at a time
    or names an event twice."""

    for plugin in installed_plugins():
        yield from (f"{plugin.id}: {again}" for again in providers_derived_again(plugin.id))
    today = timezone.localdate()
    named: Counter[str] = Counter()
    for _domain, source in calendar_sources():
        derivations.forget()
        with projection_scope(), page_costs.sending() as sent:
            named.update(event.id for event in source.events(today - HALF_A_YEAR, today + HALF_A_YEAR))
            # Keeping its answer is the store's own work, a few statements for each thing kept.
            again = [sql for sql in page_costs.repeats(sent) if not any(table in sql for table in STORE)]
        if again:
            yield f"calendar {source.id}: a statement for each event, where one reads the window's rows: {again[0]}"
    yield from (f"calendar event {event}: named {times} times" for event, times in named.items() if times > 1)


# The machine API configured, so the guide to adding an agent is drawn whole.
@tag("walk")
@override_settings(OIDC_ISSUER=ISSUER, SEVERINO_API_RESOURCE=RESOURCE)
class RenderedPageTests(Crawl, SignedInTestCase):
    # The failure is the list of what the pages got wrong, said whole.
    maxDiff = None
    # The data set its pages are drawn over, or none.
    seed = "showcase"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        if cls.seed:
            with throwaway_media():
                seeds.plant(cls.seed, cls.user)

    def expects(self, route) -> bool:
        """Whether the crawl must reach ``route``: a page of a record kind, or its list, is never listed here."""

        return _draws_records(route.view)

    def derived(self) -> set[str]:
        """Every derivation the crawl must run: each the host declares, less
        those it declares as it meets a provider or a rule, which learn what they read."""

        return {
            name
            for name, declared in derivations.DERIVATIONS.items()
            if self.seed
            and declared.compute.__module__.startswith("hq.")
            and not declared.learns
            and not name.startswith("test.")
        }

    def test_every_page_keeps_the_rules(self):
        problems: list[str] = []
        crawled: dict[str, _Page] = {}
        missing: set[str] = set()
        lookups = logging.getLogger("django.template")
        self.enterContext(mock.patch.multiple(lookups, handlers=[_NotThere(missing)], propagate=False))
        self.addCleanup(lookups.setLevel, lookups.level)
        lookups.setLevel(logging.DEBUG)
        asked: set[str] = set()
        with _answers_held(problems) as ran:
            crawled.update(self.crawl(problems, asked))
            # Two answers no page asks: the count a page polls, and the held runs a waiting playbook scan ends.
            self.client.get(reverse("notification_count"))
            with projection_scope():
                automation_sources._ends()
        self.assertEqual(self.derived() - ran.keys(), set(), "no page asks these derivations")
        for path, page in crawled.items():
            text = " ".join(" ".join(page.text).split())
            if page.h1 != 1:
                problems.append(f"{path}: {page.h1} h1 elements")
            if page.nested_forms:
                problems.append(f"{path}: a form inside a form")
            if page.unseen:
                problems.append(f"{path}: the keyboard stops where nothing shows: {', '.join(page.unseen[:5])}")
            # A table is the one thing allowed to scroll sideways, and only
            # inside its own scroll box: unwrapped, a phone scrolls the page.
            if page.unwrapped_tables:
                problems.append(f"{path}: a data table outside .table-scroll")
            doubled = sorted(name for name, count in page.ids.items() if count > 1)
            if doubled:
                problems.append(f"{path}: ids used twice: {', '.join(doubled[:5])}")
            problems.extend(
                f"{path}: {by} names {name}, which that page does not have"
                for name, by in page.named.items()
                if name not in page.ids
            )
            if page.loose:
                problems.append(f"{path}: {page.loose} problems outside a card, below one")
            if said := KIND.search(text):
                problems.append(f"{path}: says the kind {said.group()}, not its label")
            if "\u2014" in text:
                at = text.index("\u2014")
                problems.append(f"{path}: em dash in {text[max(at - 30, 0) : at + 30]!r}")
            # "-ous" words are adjectives ("1 serious"), not plurals.
            problems.extend(
                f'{path}: "1 {noun}"'
                for noun in ONE_PLURAL.findall(text)
                if noun not in NOT_PLURAL and not noun.endswith("ous")
            )
            if BRACKETED.search(text):
                problems.append(f"{path}: plural in brackets: {BRACKETED.search(text).group()!r}")
        problems.extend(
            f"{path}: links to {href}, a place that page does not have"
            for path, page in crawled.items()
            for href in sorted(set(page.links))
            if _leads_nowhere(href, path, crawled)
        )
        reached = {resolve(path).view_name for path in crawled}
        self.assertEqual({route.name for route in routed() if self.expects(route)} - reached, set())
        if self.seed:
            # The layout gate and dev:look read each page a demo names, one no list links to included.
            problems.extend(
                f"{address}: a demo names it, and it answered {answered}"
                for address in seeds.demo_pages()
                if address not in asked and (answered := self.client.get(address).status_code) != 200
            )
            problems.extend(_answers_of_extensions())
            problems.extend(f"in a demo, {each}" for each in told_in_a_demo(self, asked))
            # Last, once the demo's edits have left runs of records a viewer is told of nowhere.
            self.client.force_login(example_viewer())
            problems.extend(f"as a viewer, {each}" for each in self.failing(asked))
        self.assertEqual([*problems, *sorted(missing)], [])


class EmptyPageTests(RenderedPageTests):
    """The same pages before HQ holds anything, as a new install shows them."""

    seed = ""

    def expects(self, route):
        """A page of one record is reached through a record, and there is none."""

        return "<" not in route.path and super().expects(route)


def _declares_no_get(route) -> bool:
    """Whether a route's view says it answers no GET: an endpoint's methods, or a view class's."""

    methods = getattr(route.pattern.callback, "__hq_methods__", None)
    if methods is not None:
        return "GET" not in methods
    view = route.view
    return isinstance(view, type) and not ("get" in view.http_method_names and hasattr(view, "get"))


def _get(client: Client, path: str, **extra) -> tuple[HttpResponse, list[str]]:
    """``client``'s GET of ``path``, and each table it wrote."""

    before = revisions.read().counts
    response = client.get(path, **extra)
    after = revisions.read().counts
    return response, sorted(table for table in before.keys() | after.keys() if before.get(table) != after.get(table))


def _refused(response: HttpResponse) -> bool:
    """A method refusal, or the sign-in gate turning away somebody who has not signed in."""

    if response.status_code == 405:
        return True
    return response.status_code == 302 and response["Location"].startswith(settings.LOGIN_URL)


# The machine API configured, so its routes answer as they do when served.
@tag("walk")
@override_settings(OIDC_ISSUER=ISSUER, SEVERINO_API_RESOURCE=RESOURCE)
class GetHasNoEffectTests(TestCase):
    """A GET to a route that answers only POST is refused and writes nothing, whoever sends it.

    The routes are the URL configuration's, an installed extension's included.
    Which answer only POST is each one's own answer to an operator's GET, and a
    view that says it answers no GET is held to answering so.
    """

    maxDiff = None

    def walked(self):
        """The routes walked, each with the path it answers."""

        return _routes()

    def assert_walked(self, actions: int) -> None:
        self.assertTrue(actions, "The walk found no route that answers only POST.")

    def test_a_get_to_an_action_is_refused_and_writes_nothing(self):
        operator = Client(raise_request_exception=False)
        operator.force_login(get_user_model().objects.create_superuser("example-operator"))
        anonymous = Client(raise_request_exception=False)
        problems: list[str] = []
        actions = 0
        for route, path in self.walked():
            if not path:
                problems.append(f"{route.path}: no argument the walk can fill")
                continue
            answer, wrote = _get(operator, path)
            if answer.status_code != 405:
                if _declares_no_get(route):
                    problems.append(f"{path}: says it answers no GET, and answered one {answer.status_code}")
                continue
            actions += 1
            callers = [("an operator", answer, wrote), ("somebody signed out", *_get(anonymous, path))]
            if hasattr(route.pattern.callback, "__hq_methods__"):
                # Its answer held to the API's document as well, as every API test's is.
                with _serving():
                    bearer = _get(ContractClient(), path, headers={"Authorization": f"Bearer {_token()}"})
                callers.append(("an agent", *bearer))
            for caller, response, tables in callers:
                if not _refused(response):
                    problems.append(f"{path}: a GET from {caller} answered {response.status_code}")
                if tables:
                    problems.append(f"{path}: a GET from {caller} wrote {', '.join(tables)}")
        self.assert_walked(actions)
        self.assertEqual(problems, [])
