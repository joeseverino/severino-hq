"""An install without most of HQ's tools never reads the name of one it lacks.

The ``small`` set is a set-up HQ with single sign-on, a DNS server, Caddy and
one machine. Every page its owner can reach is crawled as a reader on the home
network, and a sentence that names a tool that is not here fails.
"""

import re

from django.template import Variable
from django.test import Client, TestCase, override_settings, tag
from django.urls import resolve

from hq.domains.control_plane.connection_kinds import connection_kinds
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import as_production, sign_in
from hq.platform.core.testing import connection, declare

from ..checks import Reading, Standing
from ..inventory_testing import store
from ..page_reads import here, page_here
from ..report_testing import report_connections
from ..routes import routed
from ..security_checks import Inputs, advanced, security_checks
from ..services import find_service
from ..tone import Tone
from .test_rendered import Crawl, _Page

# The words that name each tool the install lacks.
ABSENT = re.compile(
    r"tailnet|tailscale|magicdns|wireguard|\bderp\b|1password(?! · \d+ need no key)|cloudflare|\br2\b|github|docker|portainer"
    r"|\bcontainers?\b",
    re.IGNORECASE,
)
# What the Connections page offers to add, the one place that offers a tool.
CATALOG = "connection-setup"
# The vault HQ takes every key from, and where HQ's own documentation is.
KEPT = frozenset({"Opens github.com", "Secrets in 1Password"})

# The choices a project and a document store, and the pages whose forms offer them.
STORED = frozenset({"Cloudflare", "Tailscale", "GitHub path"})
STORED_ON = ("/commands/documentation.", "/commands/project.", "/docs/", "/projects/")

_INLINE = frozenset({"a", "abbr", "b", "bdi", "code", "em", "i", "kbd", "mark", "small", "strong", "time"})
_SAID = ("aria-label", "data-tip", "placeholder", "title")


class _Sentences(_Page):
    """A page's words, parted wherever its layout parts them, with what a control or a tip says."""

    def __init__(self):
        super().__init__()
        # How deep in the page the catalog opened, while the reader is in it.
        self._catalog = 0

    def handle_starttag(self, tag, attrs):
        self._part(tag)
        super().handle_starttag(tag, attrs)
        if ("id", CATALOG) in attrs:
            self._catalog = len(self._open)
        for name, said in attrs:
            if name in _SAID and said and not self._hidden:
                self.handle_data(f" | {said} | ")

    def handle_endtag(self, tag):
        super().handle_endtag(tag)
        if len(self._open) < self._catalog:
            self._catalog = 0
        self._part(tag)

    def handle_data(self, data):
        if not self._catalog:
            super().handle_data(data)

    def _part(self, tag):
        if tag not in _INLINE:
            self.text.append(" | ")

    @property
    def sentences(self):
        said = " ".join("".join(self.text).split())
        return {part.strip() for part in re.split(r"\s*\|\s*|(?<=[.!?])\s", said)}


@tag("walk")
class AbsentToolTests(Crawl, TestCase):
    maxDiff = None
    page_type = _Sentences
    secure = True

    def test_no_page_names_a_tool_the_install_lacks(self):
        refused: list[str] = []
        named: dict[str, str] = {}
        with as_production(), seeds.built("small") as owner:
            self.client = Client(**seeds.get("small").request())
            sign_in(self.client, owner)
            for path, page in self.crawl(refused):
                # An absent tool's own page is listed nowhere and still opens by its address.
                if not page_here(resolve(path).view_name):
                    continue
                kept = KEPT | STORED if path.startswith(STORED_ON) else KEPT
                named |= dict.fromkeys(set(filter(ABSENT.search, page.sentences)) - kept, path)

            # The menu, on every page, and the page behind it say one tone of the network.
            shown = self.client.get("/connection/", secure=True)
            # A proxy HQ only reads does the job of one HQ declares, for the names it forwards.
            declare("plain-dns", "adguard.rewrite", {"domain": "plain.example.com", "answer": "10.100.200.214"})
            missing = {
                name: [facet.id for facet in find_service(name).facets if facet.missing and facet.id == "proxy"]
                for name in ("hq.example.com", "photos.example.com", "plain.example.com")
            }

        self.assertEqual((refused, named), ([], {}))
        self.assertEqual(Variable("CONNECTION_CHANNEL.tone").resolve(shown.context), shown.context["connection"].tone)
        self.assertNotContains(shown, "Only your sign-in identifies you.")
        self.assertEqual(missing, {"hq.example.com": [], "photos.example.com": [], "plain.example.com": ["proxy"]})


KINDS = OBSERVATIONS.keys() | PROVIDERS.keys()


class ListedPageTests(TestCase):
    """The menu leaves out a page only where the install lacks its tool, over
    every page that says what it reads."""

    def setUp(self):
        self.pages = {route.name: reads for route in routed() if (reads := getattr(route.view, "page_reads", ()))}

    def listed(self):
        return set(filter(page_here, self.pages))

    def test_no_reading_takes_a_connected_tools_page_away(self):
        for provider in connection_kinds():
            connection(provider)
        for said in (None, {}, {"connected": False}, {"reachable": False, "error": "It did not answer."}):
            with self.subTest(said=said):
                for kind in KINDS if said is not None else ():
                    store(kind, **said)
                self.assertEqual(self.pages.keys() - self.listed(), set())

    def test_a_page_is_left_out_where_the_install_has_none_of_its_tools(self):
        for unread in (True, False):
            with self.subTest(unread=unread):
                for kind in () if unread else KINDS:
                    store(kind, connected=False)
                self.assertEqual(self.listed(), {name for name, reads in self.pages.items() if "machine" in reads})


LOCK = "host.tailnet_lock"
CONNECTED = {"connection_ref": "example-tailnet", "provider": "tailscale"}
OTHER = {"connection_ref": "example-dns", "provider": "adguard"}


class ToolHereTests(TestCase):
    """A check of a tool counts from the first evidence of the tool until a
    person removes it, and what went wrong with a reading never drops it."""

    def lock(self):
        inputs = Inputs(edge=Reading.unavailable(), firewall=Reading.unavailable(), groups=())
        found = security_checks(inputs)
        return found, next((result for result in found.results if result.check.id == "tailnet-lock"), None)

    def test_a_tool_the_install_never_had_is_no_check_of_it(self):
        report_connections([OTHER])
        for kind in (LOCK, "tailscale.device"):
            store(kind, connected=False, reachable=False)

        found, lock = self.lock()

        self.assertIsNone(lock)
        self.assertEqual({result.check.id for result in found.results}, {"sign-in", "scope"})

    def test_a_tool_that_stopped_answering_is_not_confirmed(self):
        def connected():
            report_connections([CONNECTED, OTHER])

        def dropped():
            connected()
            report_connections([OTHER])

        def failed():
            report_connections([{**CONNECTED, "ok": False}, OTHER])
            store(LOCK, connected=True, reachable=False, error="The read timed out.")

        def stopped():
            # The daemon alone reads the tailnet, and the host's reading says it
            # is enabled and does not answer.
            report_connections([OTHER])
            for kind in (LOCK, "tailscale.device"):
                store(kind, connected=True, reachable=False, error="dial unix: connection refused")

        for left in (connected, dropped, failed, stopped):
            for setting in ("", "advanced"):
                with self.subTest(left=left.__name__, setting=setting), override_settings(SEVERINO_POSTURE=setting):
                    left()
                    _found, lock = self.lock()
                    self.assertEqual(lock.state, Standing.UNAVAILABLE)

    def test_advanced_security_checks_ask_the_whole_standard_of_any_install_and_counts_an_unmet_check_a_fault(self):
        with override_settings(SEVERINO_POSTURE="advanced"):
            found, lock = self.lock()
        self.assertEqual((len(found.results), lock.state), (7, Standing.UNAVAILABLE))

        report_connections([CONNECTED])
        store(LOCK, {"record": "lock", "enabled": False})
        for setting, tone in (("", Tone.NEUTRAL), ("advanced", Tone.ATTENTION)):
            with self.subTest(setting=setting), override_settings(SEVERINO_POSTURE=setting):
                _found, lock = self.lock()
                self.assertEqual((lock.state, lock.enforced, lock.tone), (Standing.UNMET, advanced(), tone))

    @override_settings(SEVERINO_TAILSCALED_SOCKET="/nonexistent/tailscaled.sock")
    def test_what_is_here_never_decides_who_is_let_in(self):
        """HQ holds nothing of a tailnet, and the host named its daemon: a call it cannot place is still refused."""

        from ..agent_devices import place

        self.assertFalse(here(("tailscale",)))
        self.assertEqual(place("100.64.0.7").refused, "tailnet_unavailable")
