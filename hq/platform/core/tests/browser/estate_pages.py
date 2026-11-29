"""The example estate's pages, asked of HQ as production asks them: every
page the navigation reaches, a record's page of each kind, and each part and
picture a page fetches, answered as the browser is handed them."""

import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from functools import cache
from html import unescape
from types import MappingProxyType
from typing import Any

from django.conf import settings
from django.test import Client
from django.urls import reverse
lazy from django.db import transaction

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


def navigation():
    """Every page the navigation declares, and the header's, by address."""

    routes = [entry.route for entry in domain_navigation() if entry.route not in _NOT_HQS_MARKUP]
    return list(dict.fromkeys(reverse(route) for route in (*routes, *_HEADER)))


class Redirected(Exception):
    """A page that leaves HQ or redirects back to itself, so it lands on no page of HQ's."""


def landing(ask: Callable[[str], Any], address: str) -> str:
    """The page ``address`` lands on: each redirect within HQ followed to the page that answers.

    A navigation entry may be a stop on the way (Domains goes straight to a domain), and a list
    of pages names the page a reader reaches, which is the one a gate draws and perf measures."""

    landed, _, to = redirects.follow(ask, address)
    if to:
        raise Redirected(f"{address} lands on no page of HQ's: {landed} redirects to {to}")
    return landed


def landings(ask: Callable[[str], Any], addresses: Sequence[str]) -> list[str]:
    """Each of ``addresses`` as the page it lands on, once each, in order."""

    return list(dict.fromkeys(landing(ask, address) for address in addresses))


def ask_as_production(client, url, **headers):
    """``url`` asked of HQ the way production asks it, its redirect answered rather than followed."""

    return client.get(url, secure=True, **REQUEST, **headers)


@contextmanager
def owner_client(seed: str = "showcase") -> Iterator[Client]:
    """A client signed in as the owner of ``seed`` built in this database, answered as production
    answers, everything it built rolled back when the block ends."""

    with transaction.atomic(), as_production(), seeds.built(seed) as owner:
        client = Client()
        sign_in(client, owner)
        yield client
        transaction.set_rollback(True)


def records():
    """A record's page of each kind the navigation lists: the machine, the
    service with the longest name, its container (which has an upgrade to
    make), the zone, a message with the page that deletes it, HQ's project
    (the one every other kind is about), the server as an asset and its
    expense and receipt, the switch nothing else is about, the receipt not
    yet filed (a picture) and the expense its match page offers, a runbook
    and a writeup; then each one an installed extension's demo names
    (``seeds.demo_pages``)."""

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
        reverse("receipts:detail", args=[UNFILED_RECEIPT]),
        reverse("receipts:match", args=[UNFILED_RECEIPT]),
        reverse("docs_index:detail", kwargs={"doc_id": RUNBOOKS[0][0]}),
        reverse("content:detail", kwargs={"slug": WRITEUPS[0][0]}),
        *seeds.demo_pages(),
    ]


def opened():
    """Each page drawn with a folded part open, at the address its placeholder
    falls back to (``data-fragment-fallback``): loaded as a reader first meets
    it, the fold stays closed and its part is never drawn."""

    agents = reverse("agent_policy")
    return [f"{agents}?endpoint=1", f"{agents}?all=1"]


def estate_pages():
    """Every page of the example estate the gate reads and dev:look's ``all``
    stands for, by address: the navigation's, each with its folded parts open,
    then a record's page of each kind."""

    return [*navigation(), *opened(), *records()]


def render_estate():
    """The navigation's pages, and every page and part the browser will ask
    for, rendered for the estate's owner the way production asks:
    ``(paths, {(address, part): body})``."""

    def ask(client, url, **headers):
        return client.get(url, secure=True, follow=True, **REQUEST, **headers)

    answers = {}
    with owner_client() as client:
        paths = landings(lambda address: ask_as_production(client, address), estate_pages())
        for path in paths:
            # Asked as listed, unfollowed: a page in the list is the page itself, never a redirect to one.
            response = ask_as_production(client, path)
            if response.status_code != 200:
                raise AssertionError(f"{path} answered {response.status_code}")
            answers[path, ""] = answered(response)
            fragments_of(client, path, answers[path, ""], answers, ask)
        answers |= embedded_of(list(answers.values()), lambda url: ask(client, url))
    return paths, answers


@cache
def estate_once():
    """``render_estate`` once a process, so a worker handed both of the
    estate's sweeps builds it once; it is rolled back once rendered."""

    paths, answers = render_estate()
    return tuple(paths), MappingProxyType(answers)
