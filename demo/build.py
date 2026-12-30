"""Builds the public demo: HQ's pages for the example data, saved as a static site.

A test (``mise run demo:build``) only so it gets a throwaway database, seeded
with the set ``HQ_DEMO_SEED`` names and crawled from the dashboard into
``HQ_DEMO_OUT``; crawling is safe since a GET changes nothing in HQ. What a
static host can't do, and how the build makes up for each, is How a page is
built in ``demo/README.md``.
"""

import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager, suppress
from email.message import Message
from functools import cache
from html import escape, unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import override
from urllib.parse import parse_qsl, urldefrag, urlencode, urljoin, urlsplit

from django.conf import settings
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
lazy from django.contrib.staticfiles.storage import staticfiles_storage

from demo import first_glance
from demo.examples import own
from hq.platform.application.command_center import command_center, connected
from hq.platform.application.decisions import item_anchor
from hq.platform.application.fragments import regions
from hq.platform.application.security import web_principal
from hq.platform.core import seeds
from hq.platform.core.example_estate import REQUEST, SSO, doors
from hq.platform.core.example_estate.names import HQ, HQ_SOURCE
from hq.platform.core.example_estate.testing import as_production
from hq.platform.core.middleware import DEMO_SESSION_KEY
from hq.platform.core.static import COPIES

OUT = Path(os.environ.get("HQ_DEMO_OUT") or Path(settings.BASE_DIR) / "var" / "demo")
# Pages that need sign-in, an API token or an outside provider.
_SKIPPED = ("/accounts/", "/oidc/", "/api/v2/", "/static/", "/csp-report/", "/admin/", "/media/", "/_internal-media/")
# Stops a chain of ever-new addresses (a day linking the next) from running
# forever. A crawl that reaches it fails, naming what it left unsaved, since
# every address a page names must be in the demo; the estate's pages are far
# fewer.
_MOST_PAGES = 5000
# An image a page draws from one of HQ's own addresses, not a static file.
_PICTURE = re.compile(r'(<img\b[^>]*\ssrc=")(/(?!static/)[^"#?]*/)(")')
# Inserted right after the charset tag, before HQ's own scripts.
_INJECT = '<script src="/static/js/demo-theme.js"></script><script defer src="/static/js/demo.js"></script>'
# A static page has no response to draw a nonce for: one saved into the HTML is
# public and repeats on every visit, so it admits nothing an attacker could not
# copy (web.dev's strict CSP guide: a nonce for server-rendered pages, a hash
# for static ones). The demo has no inline script to hash, and its origin
# serves only what the build wrote, so its script-src is HQ's without the
# nonce and 'strict-dynamic': the same-origin files, under 'self'.
# https://web.dev/articles/strict-csp
_PER_RESPONSE_SOURCES = re.compile(r"\s+(?:'nonce-[^']*'|'strict-dynamic')")
_NONCE_ATTR = re.compile(r'(<script\b[^>]*?)\snonce="[^"]*"')
_CHARSET = '<meta charset="utf-8">'
# A saved copy has no HQ behind it to hear what commits (core.live), so the
# build neither saves its stream's address nor reads it as a script's answer.
_LIVE_STREAM = re.compile(r'\sdata-live="[^"]*"')
# Directives a meta tag can't carry; browsers ignore them there and say so.
_HEADER_ONLY = ("frame-ancestors", "report-uri", "report-to", "sandbox")
# A sort is the same rows again: not saved, and demo.js says it has no answer.
_SAME_ROWS = {"sort"}
# The pages of a list saved, from its first.
_MOST_PAGES_OF_A_LIST = 6
# The most query answers kept, so a page of many links cannot fill the demo.
_MOST_VARIANTS = 2500
# How many saved copies from a page an address with a query is still saved:
# the copies a page links, and those they link in turn (the months either
# side of today, a command a search found).
_COPY_DEPTH = 2
# A trace of the Map links one more for each card, way and step, each a map of
# its own, so those a page links are saved, and none that a copy does.
_ON_PAGES_ALONE = {"focus"}
# Searches answered, past each word the command center offers or suggests:
# each word of a page's name, up to this many.
_MOST_SEARCHES = 200
_TITLE = re.compile(r"<title>(.*?)(?: · [^<]*)?</title>", re.DOTALL)
_WORD = re.compile(r"[a-z0-9][a-z0-9.-]{2,}")
# The words the command center suggests trying, quoted in its box's placeholder.
_SUGGESTED = re.compile(r"“([^”]+)”")
_FORMS = {"Add", "Delete", "Edit", "Import", "Look", "New", "Publish", "Refresh", "Remove", "Sync", "Upload", "What"}
_FILLER = {"and", "but", "the", "you", "your", "for", "off", "has", "why", "every", "actually", "itself", "finds"}
# What the API reference says of the server it names.
_NO_SERVER = "The example HQ this demo was saved from. It does not exist, so a request sent from here is not answered."
# Headers that describe one response, not HQ's policy.
_PER_RESPONSE = {"set-cookie", "content-length", "content-type", "date", "vary", "expires", "cache-control"}


def _wanted(path: str) -> bool:
    return path.startswith("/") and not path.startswith(_SKIPPED)


def query_key(path: str, query: str) -> str:
    """One address however its query was written: its pairs in order, empty
    ones left out. ``demo-theme.js`` keys the same way."""

    pairs = sorted((name, value) for name, value in parse_qsl(query, keep_blank_values=True) if value)
    return f"{path}?{urlencode(pairs)}" if pairs else path


def _pairs(address: str) -> list[tuple[str, str]]:
    return parse_qsl(urlsplit(address).query)


def _variant_worth_saving(address: str) -> bool:
    pairs = dict(_pairs(address))
    if not _wanted(address) or not pairs or pairs.keys() & _SAME_ROWS:
        return False
    page = pairs.get("page", "1")
    return page.isdigit() and int(page) <= _MOST_PAGES_OF_A_LIST


def _but_its_page(address: str) -> str:
    return query_key(urlsplit(address).path, urlencode([pair for pair in _pairs(address) if pair[0] != "page"]))


def _offered_words(owner) -> set[str]:
    """Each word of the name of everything the command center offers the
    owner (each command, page, connection, view and check), read from
    the declarations it searches, so typing one finds what it names; none
    is left out as filler, since a name may start with one."""

    principal = web_principal(owner)
    offered = (*command_center("", principal=principal).values(), connected(principal))
    return {word for items in offered for item in items for word in _WORD.findall(item.label.lower())}


class _Read(HTMLParser):
    """What ``markup``, shown at ``address``, asks HQ for: each address it
    links, and each choice of a filter, one at a time (a checkbox ticked, an
    option of a select chosen), resolved as a browser resolves it and without
    its ``#``; each address a script reads, in whatever attribute holds one;
    the order its list is drawn in, which its filter and search send with
    them; and the words its search box suggests. A region's own address
    (data-fragment) is saved as its part, as is each answer a press places
    in a region."""

    def __init__(self, address: str, markup: str) -> None:
        super().__init__()
        self.links: list[str] = []
        self.reads: list[str] = []
        self.sort = ""
        self.suggested: list[str] = []
        # Each press answered in place: its address and the region it names, and each region's part.
        self._presses: list[tuple[str, str]] = []
        self._parts: dict[str, str] = {}
        self._address = address
        # The GET form around a field, and the select around an option.
        self._form: str | None = None
        self._select = ""
        self.feed(_LIVE_STREAM.sub("", own(markup)))

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        given = {name: value or "" for name, value in attrs}
        name, value = given.get("name", ""), given.get("value", "")
        if "href" in given:
            self._link(given["href"])
        self.reads += [
            held
            for attribute, held in given.items()
            if attribute.startswith("data-") and not attribute.startswith("data-fragment") and held.startswith("/")
        ]
        if origin := given.get("data-origin"):
            self._presses.append((origin, ""))
        if tag == "a" and given.get("href") and (region := given.get("data-fragment-target")):
            self._presses.append((urldefrag(given["href"]).url, region))
        if "data-fragment" in given and "id" in given:
            self._parts[given["id"]] = given.get("data-fragment-name", "")
        if tag == "form":
            asks = given.get("method", "get").lower() == "get"
            self._form = given.get("action") or urlsplit(self._address).path if asks else None
        elif tag == "select":
            self._select = name
        elif tag == "option":
            self._choice(self._select, value)
            if self._select == "sort" and "selected" in given:
                self.sort = value
        elif tag == "input" and given.get("type") == "checkbox":
            self._choice(name, value)
        if "data-command-center-input" in given:
            self.suggested += _SUGGESTED.findall(given.get("placeholder", ""))

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._form = None

    def _choice(self, name: str, value: str) -> None:
        # A copy's filter sends what it already holds too, one of too many pairs to save.
        if self._form is not None and name and value and "?" not in self._address:
            self._link(f"{self._form}?{urlencode({name: value})}")

    def _link(self, href: str) -> None:
        address = urldefrag(urljoin(self._address, href)).url
        if address.startswith("/"):
            self.links.append(address)

    def pressed(self) -> list[tuple[str, str]]:
        """Each answer a press places in a region, as ``regions`` says one."""

        return [(address, self._parts.get(region, "")) for address, region in self._presses]

    def paths(self) -> list[str]:
        """The pages it leads to: each address without its query, which a
        saved copy answers. A workflow step's press opens its form only from
        the link of an instance (``sequences.taken_by``), so its page is saved
        from the first one named."""

        flows = [link for link in self.links if link.startswith("/commands/") and "flow" in dict(_pairs(link))]
        return [*(urlsplit(address).path for address in (*self.links, *self.reads)), *flows]


# Icons a browser asks for at the site root, by their own names.
_ROOT_ICONS = ("favicon.ico", "apple-touch-icon.png")
# Redirect page, since a static host can't send a redirect.
# It says it is drawn in either scheme, so a dark reader is not shown a white
# page for the moment before it moves on.
_MOVED = (
    '<!doctype html><meta charset="utf-8"><meta name="color-scheme" content="light dark">'
    '<meta http-equiv="refresh" content="0; url={target}"><link rel="canonical" href="{target}">'
)


def _is_page(response) -> bool:
    kind = response.get("Content-Type", "")
    return "text/html" in kind or (not kind and response.content.lstrip()[:15].lower().startswith(b"<!doctype html"))


def _write(path: str, content: bytes, *, page: bool = True) -> None:
    """Save a page as ``path/index.html``, or a file under its own name."""

    relative = path.strip("/")
    target = OUT / relative / "index.html" if page or path.endswith("/") or not relative else OUT / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)


class _Browser(Client):
    """Asks over HTTPS, as every request to HQ in production does."""

    def get(self, path, *args, **kwargs):
        kwargs.setdefault("secure", True)
        return super().get(path, *args, **kwargs)


def _save_download(address: str, response, downloads: dict[str, dict[str, str]]) -> bool:
    """A CSV, JSON or receipt file, under a name a static host serves as that
    type; False for one with a query HQ does not send as an attachment.

    An address ending in ``/`` would be served as a page, so the file is saved
    beside it with its extension and the address redirects to it. A static
    host answers an address with a query as the address without it, so an
    export with one (a year's) is saved under a name of its own. Each file HQ
    sends as an attachment goes in ``downloads`` with the name it is sent
    under, which its links are given (``_mark_downloads``).
    """

    disposition = Message()
    disposition["Content-Disposition"] = response.get("Content-Disposition", "")
    attached = disposition.get_content_disposition() == "attachment"
    content = b"".join(response.streaming_content) if response.streaming else response.content
    path, query = urlsplit(address)[2:4]
    name = disposition.get_filename() or Path(path.rstrip("/")).name
    if query and not attached:
        return False
    if query:
        target = f"/__downloads/{len(downloads)}/{name}"
    elif path.endswith("/"):
        target = path.rstrip("/") + (mimetypes.guess_extension(response.get("Content-Type", "").split(";")[0]) or "")
        _write(path, _MOVED.format(target=target).encode())
    else:
        target = path
    _write(target, content, page=False)
    if attached:
        downloads[query_key(path, query)] = {"file": target, "name": name}
    return True


_HREF_ANY = re.compile(r'href="(/[^"#]*)"')


def _mark_downloads(downloads: dict[str, dict[str, str]]) -> None:
    """Each link to a file HQ sends as an attachment, on every saved page and
    answer, leads to the saved file and saves it under HQ's name for it, as
    HQ's own header has the browser do."""

    def marked(found: re.Match) -> str:
        parts = urlsplit(unescape(found.group(1)))
        saved = downloads.get(query_key(parts.path, parts.query))
        return f'href="{escape(saved["file"])}" download="{escape(saved["name"])}"' if saved else found.group(0)

    for page in OUT.rglob("*.html"):
        text = page.read_text(encoding="utf-8")
        if (changed := _HREF_ANY.sub(marked, text)) != text:
            page.write_text(changed, encoding="utf-8")


@cache
def _repository() -> str:
    """The repository this demo is built from: GitHub Actions says so, and a
    checkout's origin does locally. Blank when neither does."""

    if repository := os.environ.get("GITHUB_REPOSITORY", ""):
        return f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{repository}"
    try:
        origin = subprocess.run(
            ["git", "remote", "get-url", "origin"], capture_output=True, text=True, check=True, cwd=settings.BASE_DIR
        ).stdout.strip()
    except OSError, subprocess.CalledProcessError:
        return ""
    found = re.match(r"(?:git@github\.com:|https://github\.com/)([^/]+/[^/]+?)(?:\.git)?$", origin)
    return f"https://github.com/{found.group(1)}" if found else ""


def _real_docs(page: str) -> str:
    """Links into HQ's docs point at the real ones. The showcase's own HQ stays
    example data: its commit and image are made up, so only the docs move."""

    repository = _repository()
    return page.replace(f"{HQ_SOURCE}/blob/main/docs/", f"{repository}/blob/main/docs/") if repository else page


def _meta_policy(response) -> str:
    """HQ's CSP for this response, as a meta tag, so the browser enforces on
    each page the policy HQ sends for its route, less what only a response
    drawn per request can carry."""

    kept = [
        _PER_RESPONSE_SOURCES.sub("", directive.strip())
        for directive in response.get("Content-Security-Policy", "").split(";")
        if directive.strip() and directive.split()[0] not in _HEADER_ONLY
    ]
    return f'<meta http-equiv="Content-Security-Policy" content="{escape("; ".join(kept))}">' if kept else ""


def _save_headers(response) -> None:
    """The headers HQ sent, for the connection panel to show."""

    sent = {name.lower(): value for name, value in response.headers.items() if name.lower() not in _PER_RESPONSE}
    # Set by the proxy in front of HQ, which the demo's HQ is shown behind.
    sent.setdefault("x-served-by", HQ)
    (OUT / "__fragments__").mkdir(exist_ok=True)
    (OUT / "__fragments__" / "headers.json").write_text(json.dumps(sent, indent=1), encoding="utf-8")


@contextmanager
def _hashed_static():
    """Static files collected and named by content, as the image build does it.

    Pages then link ``app.3f2a1b9c.css``, so a new build is never read from a
    stale cache of the last one.
    """

    root = Path(tempfile.mkdtemp())
    storages = {**settings.STORAGES, "staticfiles": {"BACKEND": "hq.platform.core.static.HashedStaticStorage"}}
    with override_settings(STATIC_ROOT=root, STORAGES=storages):
        call_command("collectstatic", interactive=False, verbosity=0)
        yield root


def _inject(page: str, response, *, address: str = "") -> bytes:
    """A page as the demo serves it: HQ's policy for its route, the address a
    saved copy stands for, and the demo's scripts, after the charset."""

    shown = f'<meta name="hq-demo-address" content="{escape(address)}">' if address else ""
    page = _LIVE_STREAM.sub("", _NONCE_ATTR.sub(r"\1", _real_docs(page)))
    return page.replace(_CHARSET, _CHARSET + _meta_policy(response) + shown + _INJECT, 1).encode()


def _hold_copies(routes: dict) -> None:
    """Each saved page holds the copies of its own address with a query, the
    order its list is drawn in and, for the search page, the words searched.
    A static host serves every query that page, and ``demo-theme.js`` reads
    them before the page is drawn, so it opens the copy with nothing shown."""

    held: dict[str, dict] = {}
    for key, target in routes["variants"].items():
        held.setdefault(urlsplit(key).path, {})[key] = target
    for path in held.keys() | routes["sorts"].keys():
        page = OUT / path.strip("/") / "index.html"
        own = {
            "variants": held.get(path, {}),
            "sorts": {path: routes["sorts"][path]} if path in routes["sorts"] else {},
        }
        if path == "/search/":
            own |= {"searches": routes["searches"]}
        if (own["variants"] or own["sorts"]) and page.is_file():
            meta = f'<meta name="hq-demo-copies" content="{escape(json.dumps(own))}">'
            page.write_text(page.read_text(encoding="utf-8").replace(_INJECT, meta + _INJECT, 1), encoding="utf-8")


class _Offered:
    """What the crawled pages offer that has a query: links (Show all, a day,
    an event), a filter's on-or-off choices, the words of each page's name and
    those the command center suggests, to search for, and the order each list
    is drawn in."""

    def __init__(self, searched: set[str]) -> None:
        # Each address, and the fewest saved copies between it and a page.
        self.variants: dict[str, int] = {}
        self.words: set[str] = set()
        self.suggested: set[str] = set()
        # Each word the command center's own offers are named with.
        self.searched = searched
        self.sorts: dict[str, str] = {}
        # The files HQ sends as attachments, by address: where each is saved and its name.
        self.downloads: dict[str, dict[str, str]] = {}

    def read(self, address: str, page: str, *, depth: int = 1) -> _Read:
        """What ``page`` at ``address`` offers; ``depth`` is how many copies
        from a page its addresses with a query are, one for a page's own."""

        found = _Read(address, page)
        for link in found.links:
            if _variant_worth_saving(link) and (depth == 1 or not _ON_PAGES_ALONE & dict(_pairs(link)).keys()):
                self.variants[link] = min(depth, self.variants.get(link, depth))
        self.suggested.update(found.suggested)
        if found.sort:
            self.sorts.setdefault(urlsplit(address).path, found.sort)
        title = _TITLE.search(page)
        name = unescape(title.group(1)) if title else ""
        # A form's name is what it does ("Edit app-host"); what it is about is named on its own page.
        if name and name.split()[0] not in _FORMS:
            self.words.update(word for word in _WORD.findall(name.lower()) if word not in _FILLER)
        return found


def _unsaved_copies(offered: _Offered, tried: dict[str, int]) -> list[str]:
    """The offered addresses with a query still to copy: each within
    _COPY_DEPTH of a page and nearer one than when it was last asked for,
    nearest first."""

    return sorted(
        (
            address
            for address, depth in offered.variants.items()
            if depth <= _COPY_DEPTH and depth < tried.get(address, _COPY_DEPTH + 1)
        ),
        key=lambda address: (offered.variants[address], address),
    )


class DemoBuild(TestCase):
    """A test only so it gets its own database."""

    def test_build(self):
        with suppress(FileNotFoundError):
            shutil.rmtree(OUT)
        OUT.mkdir(parents=True)
        seed = os.environ.get("HQ_DEMO_SEED") or "showcase"
        # A saved copy: what a page says about the reader is an example, not
        # the reader's, and each page says what the copy is.
        with (
            as_production(),
            override_settings(SEVERINO_RENDERED_COPY=True),
            seeds.built(seed) as owner,
            _hashed_static() as collected,
        ):
            kept = first_glance.settle(owner) if seed in first_glance.ESTATES else []
            # Each thing left to do on purpose by where it is in Notifications, for the checks.
            (OUT / "__fragments__").mkdir()
            (OUT / "__fragments__" / "on-purpose.json").write_text(json.dumps({item_anchor(key): key for key in kept}))
            # Everything the estate raises, by the same anchors, so the checks know a problem drawn anywhere.
            raised = first_glance.raised(owner)
            (OUT / "__fragments__" / "raised.json").write_text(json.dumps({item_anchor(key): key for key in raised}))
            client = _Browser(**REQUEST)
            # Through the sign-in's own door, as the owner's browser signs in.
            with doors.page(doors.SIGN_IN):
                client.force_login(owner, backend=SSO)
            # Demo data on for every page.
            session = client.session
            session[DEMO_SESSION_KEY] = True
            session.save()
            self._crawl(client, collected, _offered_words(owner))

    def _crawl(self, client: Client, collected: Path, searched: set[str]) -> None:
        fragments: dict[str, str] = {}
        offered = _Offered(searched)
        seen: set[str] = set()
        self._walk(client, ["/"], seen, fragments, offered)
        variants = self._save_variants(client, offered, fragments, seen)
        (OUT / "__fragments__").mkdir(exist_ok=True)
        (OUT / "__fragments__" / "index.json").write_text(json.dumps(fragments, indent=1), encoding="utf-8")
        (OUT / "__fragments__" / "variants.json").write_text(json.dumps(variants, indent=1), encoding="utf-8")
        _hold_copies(variants)
        _mark_downloads(offered.downloads)
        self._copy_static(collected)
        self._copy_root(client)
        self.assertGreater(len(seen), 20)

    def _walk(self, client: Client, queue: list[str], seen: set[str], fragments: dict, offered: _Offered) -> None:
        """Save every page reachable from ``queue`` that is not saved yet."""

        while queue:
            path = queue.pop(0)
            if path in seen or not _wanted(path):
                continue
            self.assertLess(len(seen), _MOST_PAGES, f"the crawl reached its bound with {path} and more unsaved")
            seen.add(path)
            queue.extend(self._visit(client, path, fragments, offered))

    def _visit(self, client: Client, path: str, fragments: dict, offered: _Offered) -> list[str]:
        """Save what ``path`` answers (a page, a move to another, a download)
        and return the addresses the crawl goes on to from it."""

        address, path = path, urlsplit(path).path
        if address != path and (OUT / path.strip("/") / "index.html").is_file():
            return []
        response = client.get(address)
        if response.status_code in (301, 302) and _wanted(response["Location"]):
            target = urlsplit(response["Location"]).path
            _write(path, _MOVED.format(target=target).encode())
            return [target]
        if response.status_code != 200:
            return []
        if not _is_page(response):
            _save_download(path, response, offered.downloads)
            return []
        return self._save_page(client, path, response, fragments, offered)

    def _save_page(self, client: Client, path: str, response, fragments: dict, offered: _Offered) -> list[str]:
        """Save one page and its partial loads, and return what they link to,
        the partial loads' links first."""

        if not (OUT / "__fragments__" / "headers.json").exists():
            _save_headers(response)
        page = response.content.decode()
        links: list[str] = []
        for fragment in self._save_fragments(client, path, page, fragments):
            links += offered.read(path, fragment).paths()
        links += offered.read(path, page).paths()
        page = _PICTURE.sub(lambda found: self._save_picture(client, found), page)
        _write(path, _inject(page, response))
        return links

    def _save_picture(self, client: Client, found: re.Match) -> str:
        """An image HQ answers at an address of its own, saved under its type's
        extension, which the tag then names: an <img> follows no redirect page."""

        address = unescape(found.group(2))
        response = client.get(address)
        kind = response.get("Content-Type", "").split(";")[0]
        if response.status_code != 200 or not kind.startswith("image/"):
            return found.group(0)
        target = address.rstrip("/") + (mimetypes.guess_extension(kind) or "")
        # django-stubs types every test client response as non-streaming.
        streamed = response.streaming_content if response.streaming else (response.content,)  # type: ignore[attr-defined]
        _write(target, b"".join(streamed), page=False)
        return f"{found.group(1)}{target}{found.group(3)}"

    def _save_fragments(self, client: Client, address: str, page: str, fragments: dict[str, str]) -> list[str]:
        """Save each partial-load response of the page at ``address``, and the
        regions inside those and those its presses fill, and return them so the crawl follows their links."""

        saved: list[str] = []
        pending = [(address, page)]
        while pending:
            at, body = pending.pop()
            for url, name in (*regions(own(body), at), *_Read(at, body).pressed()):
                if not _wanted(urlsplit(url).path):
                    continue
                answer = self._save_answer(client, url, name, fragments)
                if answer is not None:
                    saved.append(answer)
                    pending.append((url, answer))
        return saved

    def _save_answer(self, client: Client, url: str, name: str, fragments: dict[str, str]) -> str | None:
        """One partial-load response, kept under its address and part; None
        when it is kept already or does not answer."""

        parts = urlsplit(url)
        key = f"{query_key(parts.path, parts.query)}|{name}"
        if key in fragments:
            return None
        response = client.get(
            url, headers={"X-Requested-With": "XMLHttpRequest", **({"X-Fragment": name} if name else {})}
        )
        if response.status_code != 200:
            return None
        file = f"{len(fragments)}.html"
        (OUT / "__fragments__").mkdir(exist_ok=True)
        # A view that has no part by the region's name answers its whole page,
        # where fragment.js finds the region by its id; saved, that page is
        # served as a page is.
        (OUT / "__fragments__" / file).write_bytes(_inject(response.content.decode(), response))
        fragments[key] = f"/__fragments__/{file}"
        return response.content.decode()

    def _save_variants(self, client: Client, offered: _Offered, fragments: dict[str, str], seen: set[str]) -> dict:
        """Every address with a query the pages offered, up to _COPY_DEPTH
        copies from a page, saved as a page under ``__q/``, and each page
        those copies link that no page did (a search's results, an audit
        entry on a filtered day); and a search for each word of the pages'
        names, in the command center too. The list ``demo-theme.js`` reads."""

        searches = sorted(
            {
                *offered.suggested,
                *offered.searched,
                *sorted(offered.words - offered.suggested - offered.searched)[:_MOST_SEARCHES],
            }
        )
        for word in searches:
            offered.variants.setdefault(f"/search/?{urlencode({'q': word})}", 1)
        variants: dict[str, str] = {}
        # Each address asked for, and how far from a page it was then: one
        # found nearer later (a page reached from a copy links it) is read again.
        tried: dict[str, int] = {}
        # The command center's answers come once, after the first copies.
        palette = searches
        while pending := _unsaved_copies(offered, tried):
            tried.update((address, offered.variants[address]) for address in pending)
            links = self._save_copies(client, pending, variants, fragments, offered)
            for word in palette:
                links += self._save_palette(client, word, fragments, offered)
            palette = []
            self._walk(client, links, seen, fragments, offered)
        return {
            "variants": variants,
            "searches": searches,
            "sorts": offered.sorts,
            "most_pages": _MOST_PAGES_OF_A_LIST,
        }

    def _save_palette(self, client: Client, word: str, fragments: dict[str, str], offered: _Offered) -> list[str]:
        """Save the command center's answer for ``word``, a copy's worth from
        a page, and return the pages it leads to."""

        answer = self._save_answer(client, f"/search/?{urlencode({'q': word})}", "results", fragments) or ""
        return offered.read("/search/", answer, depth=2).paths()

    def _save_copies(
        self, client: Client, asked: list[str], variants: dict[str, str], fragments: dict[str, str], offered: _Offered
    ) -> list[str]:
        """Save each address in ``asked`` not saved yet, and the pages of each
        list it draws, as a page under ``__q/``, up to the most the demo
        keeps. What each copy offers goes to ``offered``, a copy further from
        a page than it; the pages each copy and its answers lead to are returned."""

        links: list[str] = []
        for address in asked:
            parts = urlsplit(address)
            key = query_key(parts.path, parts.query)
            further = offered.variants.get(address, _COPY_DEPTH) + 1
            if key in variants:
                offered.read(address, (OUT / variants[key].strip("/") / "index.html").read_text(), depth=further)
                continue
            if len(variants) >= _MOST_VARIANTS:
                continue
            response = client.get(address)
            a_file = response.status_code == 200 and not _is_page(response)
            if a_file and _save_download(address, response, offered.downloads):
                continue
            if response.status_code != 200 or not _is_page(response):
                continue
            target = f"/__q/{len(variants)}/"
            page = response.content.decode()
            for answer in self._save_fragments(client, address, page, fragments):
                links += offered.read(address, answer, depth=further).paths()
            read = offered.read(address, page, depth=further)
            links += read.paths()
            _write(target, _inject(page, response, address=key))
            variants[key] = target
            # A filtered list has pages of its own, as far from a page as it.
            for number in read.links:
                if _variant_worth_saving(number) and _but_its_page(number) == _but_its_page(address):
                    offered.variants[number] = min(further - 1, offered.variants.get(number, further))
                    asked.append(number)
        return links

    def _copy_static(self, collected: Path) -> None:
        """HQ's collected static files, as production names them, plus demo.js.

        Compressed copies are left out: GitHub Pages compresses what it serves.
        So are originals a hashed copy stands in for, but the icons a browser
        asks for at the root by name.
        """

        # An original that has a hashed copy is never linked: pages name the copy.
        named = json.loads((collected / "staticfiles.json").read_text(encoding="utf-8"))["paths"]
        unlinked = {collected / original for original in named} - {collected / "img" / icon for icon in _ROOT_ICONS}
        for source in collected.rglob("*"):
            if source.is_file() and source.suffix not in COPIES.values() and source not in unlinked:
                target = OUT / "static" / source.relative_to(collected)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
        for script in ("demo.js", "demo-theme.js"):
            shutil.copyfile(Path(__file__).with_name(script), OUT / "static" / "js" / script)

    def _copy_root(self, client: Client) -> None:
        """Copy the icons, the API document, the speculation rules and the liveness check."""

        # By the collected name: only content-named copies are kept.
        for icon in _ROOT_ICONS:
            # django-stubs types the storage as the base Storage; HQ configures ManifestStaticFilesStorage.
            shutil.copyfile(OUT / "static" / staticfiles_storage.stored_name(f"img/{icon}"), OUT / icon)  # type: ignore[attr-defined]
        # The API docs page loads this. HQ names no server, so Scalar offers
        # the page's own origin, which in the demo is GitHub Pages: it is
        # named as the example HQ the pages were saved from instead.
        document = client.get("/api/v2/openapi.json")
        if document.status_code == 200:
            served = json.loads(document.content)
            served["servers"] = [{"url": f"https://{HQ}", "description": _NO_SERVER}]
            _write("/api/v2/openapi.json", json.dumps(served).encode(), page=False)
        # GitHub Pages answers an address it has no file for with this.
        missing = client.get("/__not-in-the-demo__/")
        if missing.status_code == 404 and _is_page(missing):
            (OUT / "404.html").write_bytes(_inject(missing.content.decode(), missing))
        rules = client.get("/speculation-rules.json")
        if rules.status_code == 200:
            (OUT / "speculation-rules.json").write_bytes(rules.content)
        # The connection panel times a round trip to this.
        live = client.get("/health/live/")
        if live.status_code == 200:
            _write("/health/live/", live.content, page=False)
        # Stops GitHub Pages from processing the files.
        (OUT / ".nojekyll").write_text("", encoding="utf-8")
