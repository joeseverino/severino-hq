"""What a look was asked, read from its task's ``usage_*``: the pages it names,
each checked before the heavy turn, the rule, probe or script it runs, and the
flags it was started with."""

import functools
import importlib
import inspect
import json
import os
import re
import shlex
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from django.conf import settings
from django.template.autoreload import get_template_directories
from django.urls import get_resolver

from hq.platform.core import seeds
from hq.platform.core.tests.browser.estate_pages import estate_pages
from hq.platform.core.tests.test_browser_derived_fixtures import derived_pages
from hq.platform.core.tests.test_browser_fixtures import PAGES
from tools import task
from tools.browser import probes
from tools.browser.layout import LayoutBrowserTests
from tools.browser.survey import (
    palette_probes,
    survey_checks,
)
from tools.browser.widths import (
    PHONE_SCREEN,
)
from tools.look import runs, shares
from tools.look.demo import demo_pages, is_demo
from tools.look.posts import is_post, post_names
from tools.look.reference import (
    REFERENCE,
    REFERENCE_DARK,
)
from tools.task import PREFIX, TEMPLATE, Usage, estate_name, is_estate, usage

# The catalog builds its entries from the shared parts' constructors as it is
# imported, so a base whose constructors this tree's catalog does not fit still
# looks at every other page: it is read only for a name nothing else is.
lazy from hq.platform.core.tests.browser import catalog

# A composed look's base composes the set its commit can load, picked there.
# A run the gate sent to its second machine is told so.
lazy from tools.look import reach
lazy from tools.look.look import Look

# dev:look runs perf in its share, and perf declares what it draws.
lazy from tools.perf.report import tokens as perf_tokens

# Each run's shots go to a folder of their own under here (`runs`).
OUT = Path(settings.BASE_DIR) / "var" / "look"


REFERENCE_PAGES = (REFERENCE, REFERENCE_DARK)


# A probe's source, as a module of probes/ holds it: a function, its one
# argument a selector or a list of them.
_A_PROBE = re.compile(r"\s*(?:async\s*)?\(")


# The task's one required argument: mise exports it on every run of the task,
# so a process without it was not started by the task.
_ASKED = "pages"


# Where a look at the base writes what it found, for the run that asked for it:
# a usage variable of the task's no person sets, given only by that run.
_FINDINGS = "found_into"


# The instant the run that asked began, in seconds, handed to its base the
# same way: both draw with the clock frozen there.
_CLOCK = "clock_at"


# The folder a look at the base shoots into, handed to it the same way.
_SHOTS = "shots_into"


def _asked() -> Usage:
    """What the task was given. Without the task's environment every flag would read as unset."""

    given = usage()
    if not given.given(_ASKED):
        raise RuntimeError(
            f"dev:look reads what it was asked from its task's environment, and {PREFIX}{_ASKED} is not set:"
            " run it as `mise run dev:look <pages>...`, never as a test label through manage"
        )
    return given


def _listed(name: str) -> list[str]:
    """A flag that takes a comma-separated list."""

    return [part.strip() for part in _asked().text(name).split(",") if part.strip()]


def _css(given: str) -> str:
    """``--css`` as CSS text: the text itself, or the file it names, a
    relative path read from the checkout. Text holds a rule's braces; a path
    never does."""

    if not given or "{" in given:
        return given
    path = Path(settings.BASE_DIR, given)
    if not path.is_file():
        raise AssertionError(f"--css {given!r} is no CSS (no rule in it) and no file ({path})")
    return path.read_text(encoding="utf-8")


def _script(given: str) -> str:
    """``--eval`` as script text: the file it names, a relative path read
    from the checkout."""

    if not given:
        return ""
    path = Path(settings.BASE_DIR, given)
    if not path.is_file():
        raise AssertionError(f"--eval {given!r} names no file ({path})")
    return path.read_text(encoding="utf-8")


def _probe(given: str) -> tuple[str, str]:
    """``--probe`` as its name and the source it names, ``<module>:<NAME>`` of
    a probe module (``boxes:OVERLAPS``); a name that is none
    is refused with those its module offers."""

    if not given:
        return "", ""
    module, _, name = given.partition(":")
    folder = Path(probes.__file__).parent
    modules = sorted(path.stem for path in folder.glob("*.py") if not path.stem.startswith("_"))
    if module not in modules or not name:
        raise AssertionError(f"--probe takes <module>:<NAME>, a module of {_shown(folder)}/: {', '.join(modules)}")
    held = vars(importlib.import_module(f"{probes.__name__}.{module}"))
    offered = sorted(
        key for key, value in held.items() if key.isupper() and isinstance(value, str) and _A_PROBE.match(value)
    )
    if name not in offered:
        raise AssertionError(f"--probe {given!r} is no probe of {module}; it offers {', '.join(offered)}")
    return name, held[name]


def _argument(given: str):
    """``--arg`` as the value it writes in JSON; none is null."""

    if not given:
        return None
    try:
        return json.loads(given)
    except json.JSONDecodeError as broken:
        raise AssertionError(f"--arg {given!r} is no JSON ({broken}); a selector is a quoted string") from None


@functools.cache
def this_run() -> Path:
    """The folder this run shoots into: the one the run that started it handed
    a share or a look at a base, or else a new one under ``OUT``, by the name
    the checkout that sent it here reserved, if one did."""

    if shared := shares.folder():
        return shared
    if given := _asked().text(_SHOTS):
        folder = Path(given)
        folder.mkdir(parents=True, exist_ok=True)
        return folder
    return runs.new_run(OUT, name=os.environ.get(runs.RUN, ""))


def _shown(path: Path) -> str:
    """A shot's path as a reader in the checkout names it."""

    return str(path.relative_to(settings.BASE_DIR)) if path.is_relative_to(settings.BASE_DIR) else str(path)


def _rules() -> list[str]:
    """What ``--rule`` may name: each check that takes a page's name alone."""

    return sorted(
        name
        for owner in (Look, LayoutBrowserTests)
        for name, member in vars(owner).items()
        if inspect.isfunction(member) and list(inspect.signature(member).parameters)[1:] in (["name"], ["_name"])
    )


def no_rule(rule: str) -> str:
    """Why ``--rule`` refuses ``rule``: a check of the survey is no rule of its
    own, so the refusal names the gate test that holds it."""

    said = f"No rule named {rule!r}."
    if rule in survey_checks("/", PHONE_SCREEN[0]):
        held = "every_palette_check_holds" if rule in palette_probes() else "every_layout_check_holds"
        said += f" {rule!r} is a check of the survey, held by {held}: --rule {held}, or --rule survey for every check."
    return f"{said} Rules: {', '.join(_rules())}"


def _families(asked: tuple[str, ...]) -> list[str]:
    """``asked`` with each name that begins catalog entries rather than naming
    one (``part/notice``, ``table``) spelled out as those entries, in the
    catalog's order."""

    spelled = []
    for name in asked:
        family = [entry for entry in catalog.CATALOG if entry.startswith((f"{name}/", f"{name}-"))]
        spelled += family if family and name not in catalog.CATALOG else [name]
    return spelled


def _named() -> list[str]:
    """Every page dev:look knows by name but a catalog entry."""

    return [*PAGES, *derived_pages(), *REFERENCE_PAGES]


def catalog_pages(asked) -> dict[str, str]:
    """The catalog entries ``asked`` names, each drawn as the catalog's own
    gate draws it, so a look and that gate never draw an entry apart. An
    entry is the one name ``_pages`` hands on that is no other kind."""

    known = {*_named(), *post_names()}
    entries = {name for name in asked if not is_estate(name) and not is_demo(name) and name not in known}
    if not entries:
        return {}
    return {name: catalog.page(name) for name in catalog.PAGES if name in entries}


# A template no page or entry draws, with why: once one is drawn, the test
# says so, and its line goes. A look asked for one is not refused: its record
# says it was undrawn, since the change owes no survey of a page that is not.
DRAWN_BY_NOTHING = {
    "403.html": "Django draws it for a refused request, which the look asks only with --as viewer",
    "500.html": "Django draws it for a request that raised, which no page of the estate does",
    "auth/login.html": "drawn for a reader signed out, and the look signs in as the estate's owner",
    "control_plane/zone_index.html": "drawn only where no zone is managed, and the estate manages one",
    "control_plane/certificate_upload.html": "the estate holds no certificate to upload one for",
    "calendars/entry_confirm_delete.html": "an entry's page is linked only from a day opened beside the month",
}


def _pages(asked: tuple[str, ...], records: task.Records | None) -> list[str]:
    """The pages ``asked`` names, ``all`` and ``estate/all`` spelled out, an
    estate page by its name; one dev:look cannot draw is refused. The catalog
    is read only for ``all`` or a name no other page is, so its refusal
    offers its entries too. Without ``records``, a name only the estate drawn
    resolves is left out, and a record's address is taken unchecked."""

    saved = demo_pages(tuple(filter(is_demo, asked)), _asked().text("seed")) if any(map(is_demo, asked)) else []
    asked = tuple(name for name in asked if not is_demo(name))
    if not asked:
        return saved
    named, posts = _named(), post_names()
    if records is None:
        asked = tuple(name for name in asked if name not in task.naming_records(asked))
        if not asked:
            return []
    try:
        found = None
        if asked and "all" not in asked:
            with suppress(task.PageRefused):
                found = task.pages(asked, estate_pages(), [*named, *posts], records)
        if found is None:
            named += catalog.PAGES
            found = task.pages(_families(asked), estate_pages(), [*named, *posts], records)
    except task.PageRefused as refused:
        raise AssertionError(f"{refused}\n{_rerun(refused.instead)}") from None
    # An estate page is found as its address, which no page known by name begins as.
    return [*saved, *(estate_name(page) if page.startswith("/") else page for page in found)]


@functools.cache
def declared_flags() -> dict[str, dict]:
    """dev:look's flags as mise parses its usage, by the name its variable has,
    or none where mise cannot say: what a rerun leaves at its default."""

    try:
        done = subprocess.run(
            ["mise", "-C", str(settings.BASE_DIR), "tasks", "info", "dev:look", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        flags = json.loads(done.stdout)["usage_spec"]["cmd"]["flags"]
    except OSError, ValueError, KeyError, TypeError:
        return {}
    return {flag["name"].replace("-", "_"): flag for flag in flags}


def _rerun(instead: dict[str, str]) -> str:
    """The command that runs this look again with each refused name of
    ``instead`` swapped for its nearest, or left out where it has none, its
    flags as given; a look left with no page is pointed at what a page is."""

    asked, declared = _asked(), declared_flags()
    pages = [instead.get(name, name) for name in asked.repeated(_ASKED)]
    if not (pages := [page for page in pages if page]):
        return "No name asked is near a page; what a page is:\nmise run dev:look --help"
    words = ["mise", "run", "dev:look"]
    for name in declared or sorted(asked.values):
        flag, value = declared.get(name, {}), asked.text(name)
        if name in (_ASKED, _FINDINGS, _CLOCK, _SHOTS) or not value or [value] == flag.get("default"):
            continue
        dashed = f"--{name.replace('_', '-')}"
        if "arg" in flag or (not flag and value not in ("true", "false")):
            words += [dashed, value]
        elif value == "true":
            words.append(dashed)
        else:
            words.append(flag.get("negate") or f"--no-{name.replace('_', '-')}")
    return f"To look at the nearest instead:\n{shlex.join([*words, *pages])}"


# What a look at a base says of a page it does not have.
NOT_AT_BASE = "not at this ref, so looked at only in the tree that asked"


def _served(asked: tuple[str, ...], records: task.Records | None) -> list[str]:
    """``_pages``'s pages; at a base, whose asker already took every name, a
    name the base cannot draw (a record its estate lacks, a page it predates)
    is said and left out, so the base draws the rest."""

    try:
        return _pages(asked, records)
    except AssertionError:
        if not _asked().text(_FINDINGS):
            raise
    pages = []
    for name in asked:
        try:
            pages += _pages((name,), records)
        except AssertionError:
            print(f"{name}: {NOT_AT_BASE}", flush=True)
    return pages


@dataclass(frozen=True, slots=True)
class Asked:
    """What the run was asked, each name in it checked: the pages, and the probe with its argument."""

    pages: list[str]
    probe: str
    probe_source: str
    probe_arg: object
    # The asked templates on ``DRAWN_BY_NOTHING``, which no page shows.
    undrawn: tuple[str, ...] = ()


def _reached(names: tuple[str, ...]) -> tuple[list[str], tuple[str, ...]]:
    """(the catalog entries the ``catalog:`` names of ``names`` reach, each once, those names that reach
    none), each said with why: a name that reaches nothing is undrawn, never left out unsaid."""

    entries: list[str] = []
    unreached: list[str] = []
    for name in names:
        if name.startswith(task.CATALOG):
            reached = reach.reach(name.removeprefix(task.CATALOG))
            print(f"{task.CATALOG}{reached.said}", flush=True)
            entries += reached.entries
            if not reached.entries:
                unreached.append(name)
    return list(dict.fromkeys(entries)), tuple(unreached)


def _checked(records: task.Records | None) -> Asked:
    """What the run was asked, or AssertionError naming what it refuses and
    what to type instead: the seed first, as a record's page is found in its
    estate, then the pages, the rule, the probe and its argument, and the
    operation. ``records`` is ``_pages``'."""

    given = _asked()
    try:
        seeds.get(given.text("seed"))
    except LookupError as unknown:
        raise AssertionError(f"--seed: {unknown}") from None
    names = given.repeated("pages")
    undrawn = tuple(
        name
        for name in names
        if name.removeprefix(task.TEMPLATE) in DRAWN_BY_NOTHING and name.startswith(task.TEMPLATE)
    )
    rest = tuple(name for name in names if name not in undrawn)
    if records is not None:
        # Without records ``_pages`` leaves a catalog: name to the run, which draws the entries it reaches.
        entries, unreached = _reached(rest)
        undrawn += unreached
        rest = tuple(dict.fromkeys([*(name for name in rest if not name.startswith(task.CATALOG)), *entries]))
    pages = _served(rest, records) if rest or not undrawn else []
    pages = _on_the_estate(rest, pages)
    if (rule := Look.rule_asked()) and rule not in _rules():
        raise AssertionError(no_rule(rule))
    probe, probe_source = _probe(given.text("probe"))
    if given.text("arg") and not probe:
        raise AssertionError("--arg is what --probe's function takes: name the probe")
    if given.text("operation") and not set(pages) & set(REFERENCE_PAGES):
        raise AssertionError(
            f"--operation opens an operation of the API reference: name {' or '.join(REFERENCE_PAGES)}"
        )
    return Asked(pages, probe, probe_source, _argument(given.text("arg")), undrawn)


# The flags only the estate's pages read: a gate page and a catalog entry draw
# their own data, as their own reader.
_ESTATE_ONLY = ("seed", "as")


def _on_the_estate(asked: tuple[str, ...], pages: list[str]) -> list[str]:
    """``pages``, each named outright that draws its own data swapped for the
    estate page of its name (``findings`` for estate/infrastructure/findings)
    when a flag of ``_ESTATE_ONLY`` is set off its default, so the flag reaches
    it; AssertionError for one with no estate page of its name. ``all`` names
    the estate's pages too, so it stays."""

    given, flags = _asked(), declared_flags()
    set_off = [
        f"--{name} {given.text(name)}"
        for name in _ESTATE_ONLY
        if name in flags and given.given(name) and [given.text(name)] != flags[name].get("default")
    ]
    if not set_off or "all" in asked:
        return pages
    instead = {}
    for page in pages:
        if page in asked and not any(drawn(page) for drawn in (is_estate, is_demo, is_post)):
            with suppress(task.PageRefused):
                instead[page] = estate_name(task.pages((page,), estate_pages())[0])
            if page not in instead:
                raise AssertionError(
                    f"{' and '.join(set_off)} draws the estate's pages, and {page} draws its own data"
                    f"\n{_rerun({page: ''})}"
                )
    return [instead.get(page, page) for page in pages]


def _not_the_hosts(asked: tuple[str, ...]) -> list[str]:
    """The names of ``asked`` no page of the host alone can be, so an
    extension's, which a look draws only composed: ``template:<name>`` that no
    host template directory holds, and a route under a namespace the host has
    none of. A named POST is the host's, though it reads like a route."""

    held = {
        path.relative_to(folder).as_posix() for folder in get_template_directories() for path in folder.rglob("*.html")
    }
    namespaces = set(get_resolver().namespace_dict)
    return [
        name
        for name in asked
        if (
            name.removeprefix(TEMPLATE) not in held
            and not any(known.endswith(f"/{name.removeprefix(TEMPLATE)}") for known in held)
            if name.startswith(TEMPLATE)
            else not is_post(name)
            and ":" in name.partition("?")[0]
            and "/" not in name
            and name.split(":", 1)[0] not in namespaces
        )
    ]


def _shooting(rule: str) -> bool:
    """Whether a run of ``rule`` takes its screenshots. A run that judges is
    read by its findings, and a shot and its bands cost more than the rule
    that reads the page, so it shoots only when asked or when what it was
    asked reads the shots: a base's are kept beside this run's, and --eval and
    --operation name the band that shows what they point at."""

    asked = _asked()
    return not rule or asked.switch("shots") or any(map(asked.text, ("base", "eval", "operation", _SHOTS)))


def refuse_early() -> None:
    """Check what the task was asked before it waits for the heavy turn and
    draws the estate, exiting 64 with the refusal: every name but those only
    the estate drawn resolves, which the run checks (``_pages``). Not
    composed, a name only an extension's page can be is refused too, with
    the flag that loads them. What it prints last is the share of the heavy
    turn the look takes (``shares``), 0 for one beside it."""

    said, pages = [], []
    try:
        pages = _checked(None).pages
        _css(_asked().text("css"))
        _script(_asked().text("eval"))
    except AssertionError as refused:
        said.append(str(refused))
    if not _asked().switch("composed") and (theirs := _not_the_hosts(_asked().repeated("pages"))):
        said.append(
            f"No page of the host alone is {', '.join(theirs)}: an extension's page is drawn with --composed,"
            " which loads the extension set mise.local.toml names"
        )
    if said:
        refuse("\n".join(said))
    # The share of the heavy turn the task takes, on the last line: the look's, or perf's when perf
    # follows in the same share and draws more; none for a look one process draws whatever it holds and
    # nothing follows, which runs beside the turn. A record's page is one page, and a catalog: name or
    # --deep finds a count of pages only as it runs, so it takes its share.
    names = _asked().repeated("pages")
    measured = _measured_after()
    sweeps = _asked().switch("deep") or any(name.startswith(task.CATALOG) for name in names)
    if not measured and not sweeps and shares.alone(len(pages) + len(task.naming_records(names))):
        print(0, flush=True)
        return
    look = shares.tokens(_processes(len(pages), shares.capacity()))
    print(max(look, measured), flush=True)


def _measured_after() -> int:
    """The tokens of the perf run that follows the look (dev:look's --perf, on by default with --base), or 0."""

    asked = _asked()
    if asked.switch("only_shots"):
        return 0
    if {"true": True, "false": False}.get(asked.text("perf"), bool(asked.text("base"))):
        return perf_tokens(base=bool(asked.text("base")), image=False)
    return 0


def _processes(pages: int, tokens: int) -> int:
    """How many processes look at ``pages`` pages in a share of ``tokens``:
    one when following links, which finds its pages as it goes."""

    return 1 if _asked().switch("deep") else shares.processes(pages, tokens)


def refuse(said: str) -> NoReturn:
    """End the run on what it was asked, as a usage error: exit 64 with
    ``said``, which a page's verdict never is."""

    print(f"mise run dev:look: {said}", file=sys.stderr, flush=True)
    sys.exit(64)
