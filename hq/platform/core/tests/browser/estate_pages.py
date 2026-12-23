"""The example estate's pages, asked of HQ as production asks them: every
page the navigation reaches, a record's page of each kind, one of each route
those lead to, and each part and picture a page fetches, answered as the
browser is handed them; and each press a page draws, pressed (``press_each``)."""

import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import cache
from html import unescape
from typing import Any, NamedTuple
from urllib.parse import urljoin, urlsplit

from django.conf import settings
from django.test import Client
from django.urls import Resolver404, resolve, reverse
lazy from django.db import transaction

from hq.platform.application.markup_testing import Element, all_elements, select, within
from hq.platform.application.url_query import with_query
from hq.platform.application.web_writes import RETRY_KEY_FIELD
from hq.platform.core.tests.browser.answers import answered
lazy from hq.platform.application import fragments
lazy from hq.platform.application.domains import domain_navigation
lazy from hq.platform.core import redirects, seeds
lazy from hq.platform.core.example_estate import REQUEST
lazy from hq.platform.core.example_estate.names import MACHINE, SERVICES
lazy from hq.platform.core.example_estate.network import ZONE_KEY
lazy from hq.platform.core.example_estate.records import RUNBOOKS, SERVER_ASSET, SWITCH_ASSET, UNFILED_RECEIPT, WRITEUPS
lazy from hq.platform.core.example_estate.testing import as_production, sign_in

# The API reference mounts a vendored viewer, whose markup is not HQ's to hold
# to these rules.
_NOT_HQS_MARKUP = {"api_reference:reference"}
# Reached from the header on every page rather than from the navigation.
_HEADER = ("action_items",)

_EMBEDDED = re.compile(r'<img\b[^>]*\ssrc="(/[^"/][^"]*)"')
_HREF = re.compile(r'\shref="([^"#]+)')


def links_in(address: str, bodies: Iterable[str]) -> list[str]:
    """Every link ``bodies`` hold, drawn at ``address``, as an address."""

    return [urljoin(address, unescape(href)) for body in bodies for href in _HREF.findall(body)]


def record_address(link: str) -> str | None:
    """``link``'s path where it is HQ's page of one record, else None."""

    parts = urlsplit(link)
    if parts.scheme or parts.netloc or not parts.path.startswith("/") or parts.path.startswith(settings.STATIC_URL):
        return None
    try:
        match = resolve(parts.path)
    except Resolver404:
        return None
    return parts.path if match.args or match.kwargs else None


def each_route(start: Sequence[str], links: Callable[[str], Iterable[str]]) -> Iterator[str]:
    """Breadth first from ``start``, one record's page of each route none of
    them is of, by address, ``links`` asked of each only once the walk reaches
    it: a route draws its records alike, and a route has no second page to
    lead on to, so the walk ends though a calendar's day links the next
    without end. The one walk of the estate the layout gate reads and dev:look
    names a page from."""

    routes = {resolve(urlsplit(address).path).view_name for address in start}
    queue = list(start)
    for address in queue:
        for record in dict.fromkeys(filter(None, map(record_address, links(address)))):
            if (route := resolve(record).view_name) not in routes:
                routes.add(route)
                queue.append(record)
                yield record


def embedded_of(pages, ask):
    """Each picture ``pages`` draw from HQ's own records (a receipt's file),
    by its address, as the server answers it: a browser asks for it as the
    page loads."""

    addresses = {
        unescape(url) for page in pages for url in _EMBEDDED.findall(page) if not url.startswith(settings.STATIC_URL)
    }
    asked = {url: ask(url) for url in sorted(addresses)}
    return {(url, ""): answered(response) for url, response in asked.items() if response.status_code == 200}


def fragments_of(client, address, page, answers, ask):
    """Every part the page at ``address`` fetches into itself, and the parts
    inside those, by address and part name, as the server answers them."""

    pending = [(address, page)]
    while pending:
        at, body = pending.pop()
        for url, name in fragments.regions(body, at):
            if (url, name) in answers:
                continue
            headers = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest", **({"HTTP_X_FRAGMENT": name} if name else {})}
            response = ask(client, url, **headers)
            if response.status_code == 200:
                answers[url, name] = answered(response)
                pending.append((url, answers[url, name]))


def navigation() -> list[str]:
    """Every page the navigation declares, and the header's, by address."""

    routes = [entry.route for entry in domain_navigation() if entry.route not in _NOT_HQS_MARKUP]
    return list(dict.fromkeys(reverse(route) for route in (*routes, *_HEADER)))


class Redirected(Exception):
    """A page that leaves HQ or redirects back to itself, so it lands on no page of HQ's."""


def landing(ask: Callable[[str], Any], address: str) -> str:
    """The page ``address`` lands on: each redirect within HQ followed to the page that answers.

    A navigation entry may be a stop on the way (Domains goes straight to a domain), and a list
    of pages names the page a reader reaches, which is the one a gate draws and perf measures."""

    return next(iter(landings(ask, [address])))


def landings[T](ask: Callable[[str], T], addresses: Sequence[str]) -> dict[str, T]:
    """Each of ``addresses`` as the page it lands on, once each, in order, with
    the answer it landed on, so a page is asked for once."""

    landed: dict[str, T] = {}
    for address in addresses:
        page, answer, to = redirects.follow(ask, address)
        if to:
            raise Redirected(f"{address} lands on no page of HQ's: {page} redirects to {to}")
        landed.setdefault(page, answer)
    return landed


def ask_as_production(client, url, **headers):
    """``url`` asked of HQ the way production asks it, its redirect answered
    rather than followed: as ``client`` asks, or as the estate's reader does
    where it says nothing of how."""

    return client.get(url, secure=True, **(client.defaults or REQUEST), **headers)


@contextmanager
def owner_client(seed: str = "showcase") -> Iterator[Client]:
    """A client signed in as the owner of ``seed`` built in this database, asking as that set's
    reader does (``Seed.request``) and answered as production answers, everything it built rolled back when the block ends."""

    with transaction.atomic(), as_production(), seeds.built(seed) as owner:
        client = Client(**seeds.get(seed).request())
        sign_in(client, owner)
        yield client
        transaction.set_rollback(True)


def records() -> list[str]:
    """A record's page of each kind the navigation lists: the machine, the
    service with the longest name, its container (which has an upgrade to
    make), the zone, a message with the page that deletes it, HQ's project
    (the one every other kind is about), the server as an asset and its
    expense and receipt, the switch nothing else is about (its name holds
    markup) with the page that deletes it, the receipt not yet filed (a
    picture) and the expense its match page offers, a runbook and a writeup;
    then each one an installed extension's demo names (``seeds.demo_pages``)."""

    hostname, container, *_ = max(SERVICES, key=lambda service: len(service[0]))
    return [
        reverse("control_plane:machine", kwargs={"name": MACHINE}),
        reverse("control_plane:service", kwargs={"hostname": hostname}),
        reverse("control_plane:detail", kwargs={"key": f"{container}-container"}),
        reverse("control_plane:detail", kwargs={"key": ZONE_KEY}),
        reverse("contacts:detail", args=[1]),
        reverse("contacts:delete", args=[1]),
        reverse("projects:detail", kwargs={"slug": "hq"}),
        reverse("assets:detail", kwargs={"slug": SERVER_ASSET}),
        reverse("expenses:detail", args=[1]),
        reverse("receipts:detail", args=[1]),
        reverse("assets:detail", kwargs={"slug": SWITCH_ASSET}),
        with_query(reverse("command", args=["asset.delete"]), {"target": SWITCH_ASSET}),
        reverse("receipts:detail", args=[UNFILED_RECEIPT]),
        reverse("receipts:match", args=[UNFILED_RECEIPT]),
        reverse("docs_index:detail", kwargs={"doc_id": RUNBOOKS[0][0]}),
        reverse("content:detail", kwargs={"slug": WRITEUPS[0][0]}),
        *seeds.demo_pages(),
    ]


def opened() -> list[str]:
    """Each page drawn with a folded part open, at the address its placeholder
    falls back to (``data-fragment-fallback``): loaded as a reader first meets
    it, the fold stays closed and its part is never drawn."""

    agents = reverse("agent_policy")
    return [f"{agents}?open=mcp_endpoint", f"{agents}?open=every_rule"]


def estate_pages() -> list[str]:
    """The pages of the example estate the gate and dev:look's ``all`` walk
    from (``each_route``), by address: the navigation's, each with its folded
    parts open, then a record's page of each kind."""

    return [*navigation(), *opened(), *records()]


def render_estate():
    """The estate's pages (``estate_pages``), one record's page of each route
    they lead to (``each_route``), and every part the browser will ask for,
    rendered for the estate's owner the way production asks:
    ``(paths, {(address, part): body})``."""

    def ask(client, url, **headers):
        return client.get(url, secure=True, follow=True, **headers)

    answers = {}
    links: dict[str, list[str]] = {}
    with owner_client() as client:

        def drawn(path, response=None):
            """Whether ``path`` is a page, asked unfollowed (or its answer so
            asked): a page in the list is the page itself, never a redirect to
            one, nor a part another page fetches, whose answer the browser is
            handed as it is."""

            if (path, "") in answers:
                return False
            if response is None:
                response = ask_as_production(client, path)
            if response.status_code != 200 or "html" not in response.get("Content-Type", ""):
                # A file it streams stays open until read to its end, where the
                # test client closes it and keeps the database the estate is
                # built in open.
                response.getvalue()
                return False
            answers[path, ""] = answered(response)
            held = set(answers)
            fragments_of(client, path, answers[path, ""], answers, ask)
            links[path] = links_in(path, [answers[path, ""], *(answers[key] for key in answers.keys() - held)])
            return True

        landed = landings(lambda address: ask_as_production(client, address), estate_pages())
        paths = list(landed)
        for path, response in landed.items():
            if not drawn(path, response):
                raise AssertionError(f"{path} answered with no page")
        # Each record the walk names is drawn as it is named, before the walk asks for its links.
        paths += [path for path in each_route(paths, lambda address: links.get(address, ())) if drawn(path)]
        answers |= embedded_of(list(answers.values()), lambda url: ask(client, url))
    return paths, answers


# What a form sends beside a press's own values that is drawn anew on every
# page, so one press drawn on two pages is the same press.
_DRAWN_ANEW = frozenset({"csrfmiddlewaretoken", RETRY_KEY_FIELD, "next"})


@dataclass(frozen=True, slots=True)
class Press:
    """One press a page draws enabled: the page, its words, where it posts and
    what it sends there, the page's shared form included."""

    page: str
    label: str
    url: str
    sends: tuple[tuple[str, str], ...]

    @property
    def same(self) -> tuple[str, tuple[tuple[str, str], ...]]:
        """What it asks wherever it is drawn: where it posts and what it sends of its own."""

        return self.url, tuple(each for each in self.sends if each[0] not in _DRAWN_ANEW)


def _sent(fields: Iterable[Element]) -> tuple[tuple[str, str], ...]:
    return tuple((field.attrs["name"], field.attrs.get("value", "")) for field in fields if field.attrs.get("name"))


def presses_on(address: str, body: str, parts: Iterable[str] = ()) -> list[Press]:
    """Every press the page at ``address`` draws enabled, in its own body or
    a part it fetches: a button that posts the page's shared form
    (``{% button %}``), or one in a form of its own that sends only what it
    holds (``post-form``)."""

    shared = _sent(field for field in within(body, "id", "hq-post") if field.tag == "input")
    return [press for each in (body, *parts) for press in _drawn_presses(address, each, shared)]


def _drawn_presses(address: str, body: str, shared: tuple[tuple[str, str], ...]) -> list[Press]:
    drawn = all_elements(body)
    found = []
    for button in drawn:
        if button.tag != "button" or "disabled" in button.attrs:
            continue
        if button.attrs.get("form") == "hq-post" and "formaction" in button.attrs:
            found.append(Press(address, button.words, button.attrs["formaction"], (*shared, *_sent((button,)))))
            continue
        form = next((each for each in reversed(button.ancestors) if each.tag == "form"), None)
        if form is None or "post-form" not in form.classes:
            continue
        held = (field for field in drawn if field.tag == "input" and any(each is form for each in field.ancestors))
        found.append(Press(address, button.words, form.attrs["action"], (*_sent(held), *_sent((button,)))))
    return [replace(press, url=urljoin(address, unescape(press.url))) for press in found]


@dataclass(frozen=True, slots=True)
class Rest:
    """Where a press rests once the browser has followed every answer: the
    page and its status, or the refusal a page's script is told in its place,
    and whether that page asks for the same press again with no result."""

    address: str
    status: int
    refusal: str = ""
    asks_again: bool = False

    @property
    def wrong(self) -> str:
        """What a person would meet there that no press may leave them on, "" for nothing."""

        if self.status >= 500 or (self.status >= 400 and not self.refusal):
            return f"{self.address} answered {self.status}"
        if self.status in (301, 302, 303, 307, 308) and not urlsplit(self.address).netloc:
            return f"{self.address} redirects without landing"
        return f"{self.address} asks for it again" if self.asks_again else ""


def pressed(client: Client, press: Press) -> Rest:
    """``press`` sent as a page's script sends it, and its answer followed as
    the browser follows it (``fragment.js``): a redirect to the page it lands
    on, else the answer said on the page it was pressed on."""

    sent: dict[str, list[str]] = {}
    for name, value in press.sends:
        sent.setdefault(name, []).append(value)
    answer = client.post(press.url, sent, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
    if not answer.get("Location"):
        said = " ".join(answer.content.decode().split()) if answer.status_code >= 400 else ""
        return Rest(press.page, answer.status_code, said)
    address, page, out = redirects.follow(client.get, urljoin(press.url, answer["Location"]))
    # A file it streams stays open until read to its end.
    body = page.getvalue()
    if out:
        return Rest(out, page.status_code)
    # The page the press posts to, drawn again with no result, is the form or
    # the confirmation that asked for it.
    again = urlsplit(address).path == urlsplit(press.url).path and not select(body, "id", "command-result")
    return Rest(address, page.status_code, asks_again=again)


class Pressed(NamedTuple):
    """How many presses a walk pressed, and what is wrong where each that
    rests wrong rests (``Rest.wrong``), by its page and words."""

    pressed: int
    wrong: dict[str, str]


def press_each(pages: Mapping[str, Sequence[str]], fresh: Callable[[], Client]) -> Pressed:
    """Each press ``pages`` draw (by address, the body drawn there, then each
    part it fetches) pressed once, from the first page that draws it, by a
    client ``fresh`` signs in, everything it changed rolled back before the next."""

    found: dict[Any, Press] = {}
    for address, (body, *parts) in pages.items():
        for press in presses_on(address, body, parts):
            found.setdefault(press.same, press)
    wrong = {}
    for press in found.values():
        with transaction.atomic():
            if said := pressed(fresh(), press).wrong:
                wrong[f"{press.page} {press.label}"] = said
            transaction.set_rollback(True)
    return Pressed(len(found), wrong)


@cache
def estate_once():
    """``render_estate`` once a process, so a worker handed both of the
    estate's sweeps builds it once; it is rolled back once rendered."""

    paths, answers = render_estate()
    return tuple(paths), frozendict(answers)
