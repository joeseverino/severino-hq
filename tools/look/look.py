"""A page as the browser gates draw it, for a person or an agent to look at.

It runs only as `mise run dev:look`, whose flags say what each does
(`mise run dev:look --help`), and reads what it was asked from that task's
`usage_*` environment, so a run through `manage` without it is refused. How
to use it is in docs/Development.md, under "Browser layout".
"""

import io
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from contextlib import ExitStack, redirect_stdout
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, NoReturn, override
from unittest import mock
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management import call_command
from django.test import Client
from django.urls import Resolver404, resolve
lazy from playwright.sync_api import Error as BrowserError

from demo.serve import serving
from hq.platform.application import fragments
from hq.platform.application.ui import counted
from hq.platform.core import append_only, seeds
from hq.platform.core.isolation_testing import clock_from
from hq.platform.core.outside_requests import connections_of_its_own
from hq.platform.core.speculation import NOT_A_NAVIGATION
from hq.platform.core.stalls import stall_watch
from hq.platform.core.tests.browser.estate_pages import navigation
from hq.platform.core.tests.browser.selectors import SELECTORS
from hq.platform.core.tests.test_browser_derived_fixtures import derived_pages
from tools.browser.gate import ACTION_WITHIN, MACHINE, BrowserGate, add_css, findings_in
from tools.browser.layout import LayoutBrowserTests
from tools.browser.policy import LIFTED
from tools.browser.stress import stress_pages
from tools.browser.survey import (
    survey_checks,
)
from tools.browser.widths import (
    WIDTHS,
)
from tools.look import changed, shares

# dev:look runs perf in its share, and perf declares what it draws.
from tools.look.asked import (
    _ASKED,
    _CLOCK,
    _FINDINGS,
    REFERENCE_PAGES,
    _asked,
    _checked,
    _css,
    _listed,
    _processes,
    _script,
    _shooting,
    _shown,
    catalog_pages,
    declared_flags,
    refuse,
    this_run,
)
from tools.look.base import (
    BASE_OUT,
    BASE_UNFIT,
    DRAWN_ONLY_HERE,
    BaseUnfit,
    _commit,
    _its_own,
    _why_it_ended,
    changed_since,
    drawn_at_base,
    look_at,
    tree_changed,
    tree_of,
)
from tools.look.demo import LANDED, demo_address, is_demo, site
from tools.look.posts import Posted, is_post, posted
from tools.look.records import EstatePages
from tools.look.reference import draw_whole_reference, render_reference
from tools.look.report import (
    Found,
    closing,
    defects,
    drawn_only_here,
    failed_pages,
    failing,
    found_lines,
    looked,
    reported,
)
from tools.look.states import VIEWER, States, _address, _shot
from tools.look.tables import TABLES
from tools.task import PREFIX, estate_name, estate_path, is_estate
lazy from hq.platform.core.example_estate import REQUEST
lazy from hq.platform.core.example_estate.agents import example_viewer
lazy from hq.platform.core.example_estate.testing import as_production, sign_in

# The catalog builds its entries from the shared parts' constructors as it is
# imported, so a base whose constructors this tree's catalog does not fit still
# looks at every other page: it is read only for a name nothing else is.
lazy from hq.platform.core.tests.browser import catalog

# A composed look's base composes the set its commit can load, picked there.
# A run the gate sent to its second machine is told so.
lazy from tools.gate.chain import SENT

# A run with a rule writes its whole report here, in its own folder, and prints
# only its verdict and, against a base, its new findings, so a long report is
# never cut short where it is read.
REPORT = "report.txt"


# The files a gate running the look hands it (tools/gate/verdict.py names
# them too), where a run says what it judged and what reruns what it failed:
# mise-tasks/dev/look runs a survey so, kept as `look-survey-<engine>`.
GATE_DETAIL = "HQ_GATE_DETAIL"


GATE_RERUN = "HQ_GATE_RERUN"


# A rule's verdict when it judged no page at any width: none matched, or none drew.
JUDGED_NOTHING = "{} judged no page: none matched, or none drew"


# How many processes looked, each with a browser of its own (`shares`).
LOOKED_IN = "Looked in {} {}"


# The flags that change what a run draws or reads, named in what it says it judged.
DRAWN_WITH = (
    "base",
    "seed",
    "as",
    "widths",
    "dialog",
    "dark",
    "device",
    "fallback_face",
    "open",
    "open_folds",
    "expand",
    "no_script",
    "deep",
    "composed",
    "css",
)


# What a look of one page at one width, the one a finding names, is drawn
# without: no base to compare with, no other width, no page followed from it.
_ONE_PAGE = frozenset({"base", "widths", "deep"})


# What the console errors, uncaught errors and policy refusals a page had are
# reported as: judged as a rule's findings are, so only a new one fails against a base.
_ERRORS = "the error check"


# Request headers the browser sends that are not the view's to read. The
# answer goes back with its type alone, so it is never asked to be compressed.
_TRANSPORT = frozenset({"host", "cookie", "content-length", "connection", "accept-encoding"})


# The header a region asks for its page's part by, as a browser route names it.
_REGION = fragments.HEADER.lower()


# The links a page offers a reader to go to: same origin, a page rather than a
# file, a dialog or a region answered in place, as speculation judges them.
_LINKS = """(notANavigation) => [...document.querySelectorAll('main a[href]')]
  .filter((a) => a.origin === location.origin && !a.matches(notANavigation))
  .map((a) => a.pathname + a.search)"""


def _flush() -> None:
    with append_only.lifted():
        call_command("flush", interactive=False, verbosity=0)


def _stopped(broke: Exception) -> str:
    """Where the look stopped on a page, by its own steps from ``look`` down
    to the browser's call, and what the browser said."""

    tools = str(Path(settings.BASE_DIR) / "tools")
    steps = [frame.name for frame in traceback.extract_tb(broke.__traceback__)[1:] if frame.filename.startswith(tools)]
    steps = [step for at, step in enumerate(steps) if not at or steps[at - 1] != step]
    return f"stopped in {' > '.join(steps)} ({str(broke).splitlines()[0]})"


def _marked_a_guess(request: Any) -> bool:
    """Whether the look sends a request of the browser's marked as a guess, so
    a part a page fetches that would act or reach out is refused
    (`speculation.answer`). A document the look opens is a person's, so a page
    that reads outside HQ (a DNS lookup) draws its answer; so is a route that
    answers without a session (the reference's document), which the rules
    never prefetch and where a guess is refused whole. A guess the browser
    makes itself carries its own Sec-Purpose, forwarded as it came."""

    if request.is_navigation_request():
        return False
    try:
        view = resolve(urlsplit(request.url).path).func
    except Resolver404:
        return True
    return getattr(view, "login_required", True)


class Look(States):
    """The layout gate's rules and pages, with the example estate's way of
    loading a page whose parts arrive after it."""

    # Whether the page open is the API reference with its viewer drawn, as
    # ``open`` finds it.
    on_reference = False
    # The pages whose tables were read at every width (``at_every_width``).
    tables_swept: frozenset[str] = frozenset()
    # A look's record is its findings and shots; a trace would snapshot the
    # page at every step of every page the look reads.
    traced = False
    # A rule's findings are what the look is read for, so each is written whole.
    maxDiff = None

    # What the run was asked and the base it is held to, set once by `setUpClass`.
    tree: str
    clock_at: float
    asked: list[str]
    undrawn: tuple[str, ...] = ()
    base_errors: Found
    # The test files the base drew with its own copy of (`kept_own`).
    base_kept: list[str]
    # Why a base asked for was not looked at (`BASE_UNFIT`), or "".
    base_unfit = ""
    # The pages the shares and a base are asked, shell-quoted, and how many
    # catalog entries both trees draw alike and neither shoots (`unchanged_left_out`).
    pages_asked: str
    left_alike: int
    tree_store: Path
    # Each estate page asked for by its address, the pages followed added.
    addresses: dict[str, str]
    # Where the saved demo is served, when a demo page is asked.
    demo_origin: str
    estate_client: Client | None
    # Every page asked, this process's share of them as (i, n), and the
    # processes of the other shares it started (`shares`).
    dealt: list[str]
    share_at: tuple[int, int] = (1, 1)
    shares: list[shares.Started]
    # Why a page went unlooked when split (a share that ended early, a page
    # no share or two looked at), and the pages it names.
    unlooked: tuple[str, ...] = ()
    unlooked_pages: tuple[str, ...] = ()

    @classmethod
    @override
    def setUpClass(cls):
        # The tree the run draws from, held to the end (`changed_since`) in a store of its own.
        store = tempfile.TemporaryDirectory()
        cls.addClassCleanup(store.cleanup)
        cls.tree_store = Path(store.name)
        cls.tree = tree_of(Path(settings.BASE_DIR), cls.tree_store)
        cls.clock_at = float(_asked().text(_CLOCK) or round(time.time()))
        # Django's clock starts where the browser's is held, so a base, its
        # shares and this run draw the same moments.
        clock_from(datetime.fromtimestamp(cls.clock_at, UTC))
        # Every wait on a page is bounded by the action timeout, so a look idle
        # for twice that is stuck in a call that ignores it (a shot WebKit
        # never finishes): the stall watch fails it there, naming the page and
        # its step, as a wait that times out fails first as itself.
        if stall_watch.enabled:
            stall_watch.seconds = min(stall_watch.seconds or 0, 2 * ACTION_WITHIN / 1000)
        # What was asked is checked before the base is looked at, which takes a
        # while, and a name refused ends the run as `refuse_early` does.
        try:
            with EstatePages(_asked().text("seed")) as records:
                asked = _checked(records)
        except AssertionError as refused:
            cls.refuse(str(refused))
        cls.asked, cls.undrawn, cls.probe, cls.probe_source, cls.probe_arg = (
            asked.pages,
            asked.undrawn,
            asked.probe,
            asked.probe_source,
            asked.probe_arg,
        )
        # Every page asked, and this process's share of them (`shares`).
        cls.dealt = asked.pages
        # What the shares are asked, which a base's narrowing replaces (`unchanged_left_out`).
        cls.pages_asked, cls.left_alike = _asked().text(_ASKED), 0
        cls.share_at = shares.this_share() or (1, _processes(len(asked.pages), shares.granted()))
        cls.asked = shares.mine(asked.pages, cls.share_at)
        # The base next, while nothing of this run's holds memory but Django.
        cls.base, cls.base_measured, cls.base_errors, cls.base_kept, cls.base_unfit = None, {}, {}, [], ""
        if ref := _asked().text("base"):
            try:
                narrow = cls.unchanged_left_out if _asked().switch("only_shots") else None
                cls.base, cls.base_measured, cls.base_errors, cls.base_kept = look_at(
                    ref, cls.rule_asked(), cls.clock_at, narrow
                )
            except AssertionError as refused:
                cls.refuse(str(refused))
            except BaseUnfit as unfit:
                cls.base_unfit = BASE_UNFIT.format(ref, unfit)
                print(cls.base_unfit, flush=True)
        # The other shares start on the database as it stands, before any
        # estate is committed to it, and look while this one does.
        cls.shares = []
        if not shares.this_share() and (total := cls.share_at[1]) > 1:
            cls.shares = cls.enterClassContext(
                shares.started(total, this_run(), shares.command(sys.argv), cls.share_env(), sys.stdout)
            )
        super().setUpClass()

    @classmethod
    def share_env(cls) -> dict[str, str]:
        """The environment a share runs in: this run's, judged by the same rule
        on the same clock and shooting as this run does, with no base, which
        this run already looked at."""

        env = {name: value for name, value in os.environ.items() if name != f"{PREFIX}base"}
        return env | {
            f"{PREFIX}{_ASKED}": cls.pages_asked,
            f"{PREFIX}rule": cls.rule_asked(),
            PREFIX + _CLOCK: str(cls.clock_at),
            f"{PREFIX}shots": "true" if _shooting(cls.rule_asked()) else "false",
        }

    @classmethod
    def unchanged_left_out(cls, tree, python, env, commit) -> str:
        """The pages both sides draw: those asked, less each catalog entry the
        two trees draw alike (`changed.unchanged`), which neither shoots."""

        entries = [name for name in cls.dealt if name in catalog.CATALOG]
        here_env = env | {"SEVERINO_DATABASE_PATH": str(tree.parent / "here.sqlite3")}
        # This checkout's catalog failing is this run's to fail, never the base's to be judged without.
        try:
            here = changed.markup(entries, python, Path(settings.BASE_DIR), here_env, cls.clock_at)
        except subprocess.CalledProcessError as broke:
            said = (broke.stderr.strip().splitlines() or ["it said nothing"])[-1]
            raise AssertionError(f"this checkout's catalog could not be drawn: {said}") from None
        there = changed.markup(entries, python, tree, env, cls.clock_at)
        alike = changed.unchanged(entries, here, there, tree, commit)
        cls.left_alike = len(alike)
        cls.dealt = [name for name in cls.dealt if name not in alike]
        cls.asked = shares.mine(cls.dealt, cls.share_at)
        # Beside the entries kept, each word asked that names none (estate/all), as asked.
        named = [
            word
            for word in _asked().repeated(_ASKED)
            if not any(entry == word or entry.startswith((f"{word}/", f"{word}-")) for entry in catalog.CATALOG)
        ]
        cls.pages_asked = shlex.join([*(name for name in cls.dealt if name in catalog.CATALOG), *named])
        return cls.pages_asked

    @classmethod
    def refuse(cls, said: str) -> NoReturn:
        """`refuse`, once what the class holds is let go: an exit runs no class cleanup."""

        cls.doClassCleanups()
        refuse(said)

    @override
    def start(self, **options):
        super().start(**options)
        # Date reads the same instant all run, timers still run.
        self.page.clock.set_fixed_time(self.clock_at)

    @classmethod
    def rule_asked(cls):
        asked = _asked()
        return asked.text("rule") or ("survey" if asked.text("base") and not asked.switch("only_shots") else "")

    @classmethod
    @override
    def render(cls):
        pages = cls.asked
        estate = [estate_name(path) for path in navigation()]
        cls.addresses = {name: estate_path(name) for name in {*estate, *filter(is_estate, pages)}}
        cls.addresses |= {name: posted(name).address() for name in filter(is_post, pages)}
        cls.addresses |= {name: demo_address(name) for name in filter(is_demo, pages)}
        # The saved demo, served as a static host serves it, while the class looks.
        cls.demo_origin = (
            cls.enterClassContext(serving(site(_asked().text("seed")))) if any(map(is_demo, pages)) else ""
        )
        entries = catalog_pages(pages)
        cls.entries = frozenset(entries)
        cls.lists = tuple(name for name in derived_pages() if name in pages)
        rendered = stress_pages(pages) | entries
        if set(pages) & set(REFERENCE_PAGES):
            rendered |= render_reference()
        # Last: the stress estates are rolled back, the example estate is
        # committed, and both sign in as the same owner. A dialog fills itself
        # from its region's own request, which only a server answers, so a
        # dialog asked for on a page answered from memory is served too.
        served = any(is_estate(name) or is_post(name) for name in pages) or bool(_listed("dialog"))
        # What the estate or the demo answered each address the browser asked.
        cls.answered = {}
        cls.estate_client = cls.serve_estate() if served else None
        return rendered

    @classmethod
    def serve_estate(cls):
        """A client signed in as the example estate's owner, or its viewer
        with ``--as viewer``, answering as production does, until the class
        is done.

        The estate is committed to the run's own test database, which the
        runner destroys after it: `respond` runs in Playwright's event loop,
        where Django opens a connection of its own, and that one sees only
        what is committed.
        """

        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        # Last out, once the browser is gone: the committed estate, as Django
        # empties the database after a test that commits, so a class run after
        # this one builds its estates into the database the runner made. The
        # audit log's guard refuses that flush, so it is lifted for it.
        stack.callback(_flush)
        # Django takes Playwright's event loop for async code sharing a
        # connection. It is this one thread, and nothing else runs while a
        # request is answered.
        stack.enter_context(mock.patch.dict(os.environ, {"DJANGO_ALLOW_ASYNC_UNSAFE": "1"}))
        stack.enter_context(as_production())
        client = Client()
        seed = _asked().text("seed")
        owner = stack.enter_context(seeds.built(seed))
        try:
            person = example_viewer() if _asked().text("as") == VIEWER else owner
        except LookupError:
            cls.refuse(f"--as viewer: the {seed} set holds no viewer; --seed showcase does")
        sign_in(client, person)
        return client

    # Whether the page in the browser is the saved demo's (``demo``).
    on_demo = False
    # Whether the page in the browser is the example estate's. A stress page
    # and an estate page can share an address (`projects`), so the address
    # alone cannot say whose it is.
    on_estate = False
    # The named POST the next load of its address sends, set by ``open``.
    sending: Posted | None = None

    @override
    def answer(self, route):
        """A stress page or a static file, as the layout gate answers it:
        `respond` answers the estate's pages itself."""

        BrowserGate.answer(self, route)

    @override
    def respond(self, route):
        request = route.request
        parts = urlsplit(request.url)
        # A region of another page asks the server for that page's region,
        # where a page in memory would answer it whole.
        another_region = _REGION in request.headers and parts.path != urlsplit(self.page.url).path
        if self.on_demo and not parts.path.startswith(LIFTED):
            # Every file a demo page asks for is the static host's, its own
            # copies of HQ's assets included.
            response = route.fetch(url=f"{self.demo_origin}{parts.path}{f'?{parts.query}' if parts.query else ''}")
            self.answered[_address(request.url)] = (response.status, "")
            route.fulfill(response=response)
            return
        if (
            self.estate_client is None
            or parts.path.startswith((settings.STATIC_URL, LIFTED))
            or (not self.on_estate and parts.path.strip("/") in self.pages and not another_region)
        ):
            LayoutBrowserTests.respond(self, route)
            return
        if request.method != "GET":
            route.fulfill(status=405, body="dev:look only reads")
            return
        address = _address(request.url)
        headers = {
            f"HTTP_{name.upper().replace('-', '_')}": value
            for name, value in request.headers.items()
            if name not in _TRANSPORT
        }
        # Asked on the event loop's thread, whose connection is closed after.
        with connections_of_its_own():
            # A browser route cannot answer with a redirect, so it is followed here.
            sending = self.sending
            if sending is not None and request.is_navigation_request() and address == sending.address():
                # The page a named POST lands on: the form sent once, as its page sends it.
                self.sending = None
                response = sending.send(self.estate_client, **headers)
            else:
                if _marked_a_guess(request):
                    headers["HTTP_SEC_PURPOSE"] = "prefetch"
                response = self.estate_client.get(address, secure=True, follow=True, **{**headers, **REQUEST})
            self.answered[address] = (response.status_code, response.get("X-Speculation-Refused", ""))
            body = response.getvalue()
        route.fulfill(
            status=response.status_code,
            headers={"content-type": response.get("Content-Type", "text/html")},
            body=body,
        )

    @override
    def visit(self, path, width):
        self.on_estate = True
        super().visit(path, width)

    @override
    def landed(self, path):
        if self.on_demo:
            self.page.wait_for_function(LANDED)

    @override
    def open(self, name, width):
        self.on_demo = is_demo(name)
        if is_estate(name) or self.on_demo:
            self.visit(self.addresses[name], width)
        elif is_post(name):
            self.sending = posted(name)
            self.visit(self.addresses[name], width)
        else:
            self.on_estate = False
            super().open(name, width)
        # The viewer mounts on its root wherever a page carries one: the
        # reference HQ serves and the gate's copy in the operator's dark theme.
        reference = self.page.locator(self.css(SELECTORS["reference"])).count() > 0
        self.on_reference = reference and self.runs_script
        if self.on_reference:
            draw_whole_reference(self.page)
        # On every load, so each state shot again from a fresh page (a tag of
        # the reference opened) draws under it too.
        if self.sheet:
            add_css(self.page, self.sheet)
            self.settle()

    @override
    def left_out_on(self, path):
        return catalog.left_out_on(path) if path in self.entries else super().left_out_on(path)

    @override
    def premise_on(self, path):
        return catalog.premise_of(path) if path in self.entries else None

    def draw_with_script(self, scripted):
        self.start(
            java_script_enabled=scripted, color_scheme="dark" if _asked().switch("dark") else "light", **self.device()
        )

    def device(self):
        """``--device``'s descriptor, as Playwright declares it, but for the
        viewport each width sets and the engine ``--engine`` names."""

        if not (name := _asked().text("device")):
            return {}
        if name not in (devices := self.playwright.devices):
            self.refuse(f"No device {name!r} in playwright.devices; one of: {', '.join(sorted(devices))}")
        return {key: value for key, value in devices[name].items() if key not in ("viewport", "default_browser_type")}

    def test_look(self):
        rule = self.asked_for()
        self.draw_with_script(not _asked().switch("no_script"))
        self.errors: Found = {}
        self.unanswered_pages = {}
        # Each page and width the rule ran to its end on, whatever it found.
        self.judged_at = {}
        if _asked().switch("deep"):
            self.follow((self.widths_asked or WIDTHS)[0])
        self.measured = {}
        found = self.look_at_every_page(rule)
        looked = shares.Looked(
            found, self.measured, self.errors, list(self.judged_at), self.printed, self.unanswered_pages
        )
        if (at := shares.this_share()) and (shared := shares.folder()):
            looked.write(shares.record(shared, at[0]))
            return
        found = self.merge(looked)
        if into := _asked().text(_FINDINGS):
            shares.Looked(drawn_at_base(found, self.unanswered_pages), self.measured, self.errors).write(Path(into))
        if failed := self.close(rule, found):
            self.fail("\n".join(failed))

    def merge(self, looked) -> Found:
        """What every share found, this one's included, as one look in the
        order the pages were asked, each page's lines said in that order; each
        share that ended without its findings, and each page no share or more
        than one looked at, kept for the close to fail on."""

        if not self.shares:
            return looked.found
        with stall_watch.paused():
            theirs, failed = shares.collected(self.shares, this_run(), self.dealt, _why_it_ended)
        whole, wrong = shares.merged(self.dealt, [looked, *theirs])
        self.unlooked = (*failed, *wrong)
        looked_at = {name for name, _width in whole.found}
        self.unlooked_pages = tuple(name for name in self.dealt if name not in looked_at)
        self.measured, self.errors, self.unanswered_pages = whole.measured, whole.errors, whole.unanswered
        self.judged_at = dict.fromkeys(whole.judged)
        shares.say(whole.printed)
        return whole.found

    def close(self, rule, found) -> list[str]:
        """What the run found and heard said, each new one against a base on
        a line and each verdict last, the rule's report kept in the run's
        ``REPORT``; the verdicts that failed. A rule that judged no page fails,
        so a run of it over nothing never passes."""

        ref = _asked().text("base")
        base_errors = self.base_errors if self.base is not None else None
        report, printed, errors_failed = closing(_ERRORS, self.errors, base_errors, ref)
        # Each page's first error inline, or each new one against a base, then the verdict.
        failed = [*(printed[:-1] or found_lines(self.errors)), printed[-1]] if errors_failed else []
        if rule:
            judged, said, rule_failed = closing(rule, found, self.base, ref)
            head = _commit("HEAD") + (f" against {ref} at {_commit(ref)}" if self.base is not None else "")
            head += f"\n{self.base_unfit}" if self.base_unfit else ""
            kept = this_run() / REPORT
            kept.write_text(f"{head}\n{judged}\n{report}\n", encoding="utf-8")
            printed = [f"Page by page: {_shown(kept)}", *self.reports(rule, found), *said, *printed]
            if self.base is not None and (alone := drawn_only_here(self.base, found)):
                printed.append(f"{', '.join(alone)}: {DRAWN_ONLY_HERE.format(ref)}")
            # A line for each new finding, or each defect with every page and
            # width it was found at, then the verdict: what the look's failure
            # says, which a gate shows.
            pages = said[:-1] or defects(found, rule, partial(self.looked, rule))
            failed = [*pages, said[-1]] * rule_failed + failed
            if not self.judged_at and not self.undrawn:
                failed.append(nothing := JUDGED_NOTHING.format(rule))
                printed.append(nothing)
        if self.base is not None and self.shooting:
            printed += self.drew_differently(found, ref)
        # A page that did not answer was not looked at, here or at a base, so it fails either way.
        unanswered = [
            f"{name} answered {status}, not {posted(name).status if is_post(name) else 200}"
            for name, status in self.unanswered_pages.items()
        ]
        base = f", the base's in {_shown(this_run() / BASE_OUT)}/" if self.base is not None else ""
        if self.base is not None and self.base_kept:
            base += f", {_its_own(self.base_kept)}"
        # A run sent to the second machine draws its system faces (the monospace one above all), not this one's.
        drawn = f", drawn on {socket.gethostname()} in its own system fonts" if os.environ.get(SENT) else ""
        shots = f"Screenshots in {_shown(this_run())}/{base}{drawn}"
        if not self.shooting:
            shots = f"Findings in {_shown(this_run())}/, no screenshots: --shots takes them"
        unfit = [self.base_unfit] if self.base_unfit else []
        total = self.share_at[1]
        processes = LOOKED_IN.format(total, "process" if total == 1 else "processes")
        # Last, as it says which tree every line before it read.
        moved = changed_since(self.tree, Path(settings.BASE_DIR), self.tree_store)
        changed = [tree_changed(self.tree, moved)] if moved else []
        print(*printed, *unanswered, *self.unlooked, *unfit, processes, shots, *changed, sep="\n", flush=True)
        if rule:
            again = [*failed_pages(failing(rule, found)), *(name for (name, _), heard in self.errors.items() if heard)]
            self.tell_the_gate(rule, said[-1], [*again, *self.unanswered_pages, *self.unlooked_pages])
        return [*failed, *unanswered, *self.unlooked]

    def drew_differently(self, found, ref) -> list[str]:
        """A line for each shot drawn differently at ``ref``, then where the
        pairs are kept side by side (`changed.write`); a report, failing nothing."""

        looked = [(name, width, _shot(name, width)) for name, width in found]
        moved = changed.changed(looked, this_run() / BASE_OUT)
        said = f"{_commit('HEAD')} against {ref} at {_commit(ref)}"
        alike = f"{counted(self.left_alike, 'catalog entry', 'catalog entries')} left unshot: markup, policy and sheets alike"
        folder = changed.write(moved, len(looked), this_run(), f"{said}; {alike}")
        drew = f"{len(moved)} of {len(looked)} shots drew differently ({alike}): {_shown(folder)}/"
        return [*map(changed.line, moved), drew]

    def reports(self, rule, found) -> list[str]:
        """Each report the look found, which fails nothing (`Check.role`),
        with the shot of the page it was found on."""

        lines = []
        for name, width, line in reported(rule, found):
            lines.append(f"report: {name} at {width}: {line}")
            if self.shooting:
                lines.append(f"  shot {_shown(_shot(name, width))}")
        return lines

    def tell_the_gate(self, rule, verdict, blamed):
        """What the rule judged, under its verdict, and the look that runs it
        again on the pages that failed (or on all it was asked, when none is
        to blame), to the gate running the look, when one does: the reader of
        a survey's record tells a survey of one page from one of all. A base's
        run is this run's to judge, so it says nothing."""

        asked = _asked()
        if not (into := os.environ.get(GATE_DETAIL)) or asked.text(_FINDINGS):
            return
        # A base it could not look at drew nothing it judged.
        drawn = self.drawn_with({"base"} if self.base_unfit else set())
        lines = [
            verdict,
            f"asked: {' '.join(asked.repeated(_ASKED))}",
            *([f"undrawn: {' '.join(self.undrawn)}"] if self.undrawn else []),
            f"judged: {', '.join(dict.fromkeys(name for name, _ in self.judged_at)) or 'none'}",
            f"at: {', '.join(dict.fromkeys(str(width) for _, width in self.judged_at)) or 'none'}",
            f"with: {' '.join(drawn) or 'the defaults'}",
        ]
        Path(into).write_text("\n".join(lines) + "\n", encoding="utf-8")
        pages = list(dict.fromkeys(blamed)) or list(asked.repeated(_ASKED))
        again = ["mise run dev:look", f"--rule {rule}", f"--engine {self.engine()}", *drawn, shlex.join(pages)]
        if rerun := os.environ.get(GATE_RERUN):
            Path(rerun).write_text(" ".join(again) + "\n", encoding="utf-8")

    def engine(self) -> str:
        return _asked().text("engine") or "webkit"

    def drawn_with(self, dropped) -> list[str]:
        """The flags the run was given off their defaults that change what it
        draws or reads, but those ``dropped``."""

        asked, declared = _asked(), declared_flags()
        given = {flag: asked.text(flag) for flag in DRAWN_WITH if flag not in dropped}
        return [
            f"--{flag.replace('_', '-')}" + ("" if value == "true" else f" {shlex.quote(value)}")
            for flag, value in given.items()
            if value not in ("", "false") and [value] != declared.get(flag, {}).get("default")
        ]

    def looked(self, rule, name, width) -> tuple[str, str]:
        """Where a finding of ``rule`` on ``name`` at ``width`` was found, and
        the look that draws only that page at that width, as this run drew
        it, and judges it by the same rule."""

        engine, flags = self.engine(), self.drawn_with(_ONE_PAGE)
        again = ["mise run dev:look", f"--rule {rule}", f"--engine {engine}", *flags, f"--widths {width}"]
        return f"{engine} on {MACHINE}: {name} at {width}px", " ".join([*again, shlex.quote(name)])

    def look_at_every_page(self, rule) -> Found:
        """Each page at each width, said as it starts, so a look that hangs
        names where, and once it has been looked at: its shots, its findings
        (kept beside its screenshot) and every error and refusal it had. Split
        among processes, each says only where it is as it starts, after its
        share, and keeps the rest in ``printed``, said page by page once every
        share is done."""

        found: Found = {}
        self.printed: dict[tuple[str, int], list[str]] = {}
        index, total = self.share_at
        # A share's own lines are said after its share by the run that started it.
        progress = shares.said_by(index, total) if total > 1 and not shares.this_share() else ""
        for name in self.asked:
            for width in self.widths_of(name):
                stall_watch.mark(f"dev:look {name} at {width}")
                began = f"Looking at {name} at {width}"
                if total == 1:
                    print(began, flush=True)
                    found[name, width], lines = self.look_once(name, width, rule)
                    print(*lines, sep="\n", flush=True)
                    continue
                print(f"{progress}{name} at {width}", flush=True)
                with redirect_stdout(heard := io.StringIO()):
                    found[name, width], lines = self.look_once(name, width, rule)
                self.printed[name, width] = [began, *heard.getvalue().splitlines(), *lines]
        return found

    def look_once(self, name, width, rule) -> tuple[list[str], list[str]]:
        """What ``rule`` found on ``name`` at ``width``, and the lines that say
        how its look went."""

        self.shots = []
        stopped: list[str] = []
        try:
            said = self.look(name, width, rule)
        except BrowserError as broke:
            # Each wait on the page is bounded by the context's default
            # timeout, so a page that never gets there fails here, under a
            # rule as its finding and without one as its error.
            said = self.shoot_failure(name, width, _stopped(broke))
            if not rule:
                stopped, said = said, []
        errors = self.errors[name, width] = [*stopped, *self.refusals_so_far()]
        report = _shot(name, width).with_suffix(".txt")
        if said:
            report.write_text("\n".join([f"{name} at {width}", *said]) + "\n", encoding="utf-8")
        else:
            report.unlink(missing_ok=True)
        return said, looked(self.shots, said, rule, _shown(report), errors)

    def follow(self, width):
        """Every page the estate pages asked for link to, one per address."""

        seen = {urlsplit(self.addresses[name]).path for name in self.asked if is_estate(name)}
        for name in [name for name in self.asked if is_estate(name)]:
            stall_watch.mark(f"dev:look following the links of {name}")
            self.visit(self.addresses[name], width)
            for address in self.page.evaluate(_LINKS, NOT_A_NAVIGATION):
                path = urlsplit(address).path
                if path in seen or path.startswith(settings.STATIC_URL):
                    continue
                seen.add(path)
                followed = estate_name(address)
                self.addresses[followed] = address
                self.asked.append(followed)
        # Each page followed from is looked at again at this width, and says them then.
        self.refusals_so_far()

    def asked_for(self):
        """The rule the task was given, with the widths, the CSS it adds and
        what else it reads as it looks."""

        self.widths_asked = [int(width) for width in _listed("widths")]
        rule = self.rule_asked()
        self.sheet = _css(_asked().text("css"))
        self.script = _script(_asked().text("eval"))
        self.shooting = _shooting(rule)
        self.dialogs = _listed("dialog")
        unnamed = [dialog for dialog in self.dialogs if not re.fullmatch(r"[\w-]+", dialog)]
        self.assertFalse(unnamed, f"--dialog takes dialog ids (connection) or all, not {unnamed}")
        return rule

    def widths_of(self, name):
        """The widths ``--widths`` names, or else each its gate judges
        ``name`` at, a wide table's asked of the page once it has loaded."""

        return iter(self.widths_asked) if self.widths_asked else self.judged_as(name).at(self.draws_a_table)

    def look(self, name, width, rule) -> list[str]:
        """Screenshot ``name`` at ``width``, and what ``rule`` finds there."""

        if refused := self.refused(name, width):
            return self.shoot_failure(name, width, refused)
        self.draw_as_asked(name, width)
        opened = self.open_operation(name, width) if self.on_reference and _asked().text("operation") else None
        shows = f"with {opened.label} opened" if opened else ""
        # After --open, --expand and --operation, so it reads the page the shot shows.
        bands = self.take_shot(name, width, lambda: self.screenshot(name, width, shows=shows), shows=shows)
        if opened:
            self.say_where(opened, bands)
        if _asked().switch("columns"):
            self.measure_columns(name, width)
        self.width = width
        said = self.judged(name, width, rule) if rule else []
        if rule and _asked().switch("open"):
            said += self.with_each_popover(name, width, rule)
        said += self.with_every_fold_open(name, width, rule, said)
        said += self.with_each_dialog(name, width, rule, said)
        if self.on_reference and _asked().switch("open"):
            said += self.with_each_tag_opened(name, width, rule, said)
        # Last, since the sweep leaves every fold open: the next width loads afresh.
        said += self.at_every_width(name, width, rule)
        return said

    def at_every_width(self, name, width, rule) -> list[str]:
        """What the survey finds in the page's tables at every window width,
        from the first width it is looked at, where its gate reads them so
        (``Judged.every_width``)."""

        if rule != "survey" or not self.judged_as(name).every_width or name in self.tables_swept:
            return []
        self.tables_swept = self.tables_swept | {name}
        stall_watch.mark(f"dev:look {name} at every width from {width}")
        rule = "a_table_fits_its_box_at_every_width"
        said = self.judged(name, width, rule)
        # Said under each finding's check, as the survey says its own.
        found = findings_in("\n".join(said), rule)
        lines = [f"{check}: {line}" for check, lines in found.items() for line in lines] if found else said
        return [f"at every width: {line}" for line in lines]

    def tables(self, name):
        """What each table shows here, printed and kept beside the screenshot
        (``.tables.txt``), so two runs can be compared line by line. Not a
        check: it fails nothing."""

        said = f"{name} at {self.width}{' expanded' if _asked().switch('expand') else ''}\n"
        said += self.page.evaluate(TABLES) or "(no tables)"
        suffix = "-expanded.tables.txt" if _asked().switch("expand") else ".tables.txt"
        shot = _shot(name, self.width)
        shot.with_name(shot.stem + suffix).write_text(said + "\n", encoding="utf-8")
        print(said, flush=True)

    def survey(self, name):
        """Every check the layout gates hold, on any page at any width."""

        path = self.addresses.get(name, name)
        if not getattr(self, "said_checks", False):
            self.said_checks = True
            print(f"survey checks: {', '.join(survey_checks(path, self.width, self.runs_script))}", flush=True)
        failed = self.findings(path, self.width)
        if failed:
            raise AssertionError("\n".join(f"{check}: {line}" for check, said in failed.items() for line in said))
