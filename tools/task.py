"""What HQ's dev tools read the same way: a task's parsed flags, the pages a
tool is asked for, and a throwaway checkout of a ref.

mise parses a task's arguments by its usage and hands the script each one as
``usage_<name>`` (lower case, ``-`` as ``_``): an unset flag as nothing, a
switch as ``true`` (``false`` when negated), and a repeated flag or a variadic
argument shell-quoted and joined. :class:`Usage` is the one reader of them, so
no tool declares or parses a flag of its own.

A page is named as dev:look and perf both take it: ``estate/<path>``, a
plain path (``/infrastructure/containers/``), a route name
(``control_plane:containers``), ``estate/all`` or ``all``. Where the tool
can draw its estate (:class:`Records`), a record's page is named too: by a
route that takes a record (``control_plane:detail``), its first record the
estate's pages link to, or by a template (``template:<name>``), the first
page that draws it: one the estate links to, a component catalog entry, one
``all`` or a bare route name reaches, or a record's page those lead to. Django's ``resolve`` and ``reverse`` say whether a
name is a page; ``difflib`` names the nearest to one that is not, each as the
name to type.

The worktree is ``git worktree add --detach`` in a ``tempfile`` folder, removed
however the block ends; the overlay of this tree's test files is the one piece
of our own, so a ref's code runs under the tests and lenses this tree has.
"""

from __future__ import annotations

import difflib
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

lazy from django.urls import NoReverseMatch, Resolver404, resolve

lazy from hq.platform.application.routes import reverse, routed
lazy from hq.platform.core.tests.browser.estate_pages import each_route

ROOT = Path(__file__).resolve().parents[1]
# How mise names a task's argument in the script's environment.
PREFIX = "usage_"
# The ref fast reads its change from, which it hands the gates and tests it runs (tools/gate/fast.py).
FAST_BASE = "HQ_FAST_BASE"
ESTATE = "estate"
# A page named by a template it draws.
TEMPLATE = "template:"
# How many names a refused page is offered.
_NEAREST = 5
_RECORDS_OFFERED = 5


# ------------------------------------------------------------------- flags


@dataclass(frozen=True, slots=True)
class Usage:
    """A task's arguments as mise parsed them, by name without the prefix."""

    values: Mapping[str, str]

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> Usage:
        environ = os.environ if environ is None else environ
        return cls({key.removeprefix(PREFIX): value for key, value in environ.items() if key.startswith(PREFIX)})

    def given(self, name: str) -> bool:
        """Whether mise set it at all: an unset flag is absent, unlike one given empty."""

        return name in self.values

    def text(self, name: str, default: str = "") -> str:
        return self.values.get(name, default)

    def switch(self, name: str) -> bool:
        return self.values.get(name) == "true"

    def repeated(self, name: str) -> tuple[str, ...]:
        """A flag given more than once, or a variadic argument: mise joins its values shell-quoted."""

        return tuple(shlex.split(self.values.get(name, "")))


def usage() -> Usage:
    """This process's task arguments, read now, so a test's patched environment is the one read."""

    return Usage.from_environment()


# ------------------------------------------------------------------- pages


class PageRefused(Exception):
    """A page asked for that is none, with the names it would take instead:
    ``instead`` holds each refused name's nearest, as it is typed, or "" for
    one with none, so a tool can say the command that reruns with them."""

    def __init__(self, said: str, instead: Mapping[str, str]):
        super().__init__(said)
        self.instead = dict(instead)


def _refused(name: str, said: str, offers: Sequence[str]) -> PageRefused:
    """``name`` refused with ``said`` and the names it would take, the nearest first."""

    head = said + ("; type one of these instead:" if offers else "")
    return PageRefused(head + _offered(offers), {name: offers[0].split(" (", 1)[0] if offers else ""})


@dataclass(frozen=True, slots=True)
class Drawn:
    """A page of the estate as its server drew it: every template it drew."""

    templates: frozenset[str] = frozenset()

    def draws(self, template: str) -> bool:
        """Whether it drew ``template``, named whole or by its last parts (``_whatif_form.html``)."""

        return any(name == template or name.endswith(f"/{template}") for name in self.templates)


class Records(Protocol):
    """The estate a tool draws, asked only when a name needs a record of it."""

    def linked(self) -> Iterable[str]:
        """Every page the navigation reaches and every record's page those link to, by address, in order,
        read as it is asked for, so a name found early waits on no more of the estate."""

    def at(self, address: str) -> Drawn | None:
        """The page ``address`` lands on, or None where the estate answers it with anything but a page."""

    def entries(self) -> Iterable[tuple[str, Drawn]]:
        """Each page the tool draws from a part alone, by the name it is asked by, with what it drew,
        read as it is asked for: the component catalog's entries, which draw what no seeded page does."""

    def links(self, address: str) -> Iterable[str]:
        """Every link the page ``address`` lands on and the parts it fetches hold, by address, none where
        the estate answers it with anything but a page: what the estate's walk (``each_route``) follows
        on to the pages a record's page alone leads to, such as its delete form."""


def is_estate(name: str, prefix: str = ESTATE) -> bool:
    return name == prefix or name.startswith(f"{prefix}/")


def estate_name(address: str, prefix: str = ESTATE) -> str:
    """An estate page's name, as a shot and a report call it: the page at
    ``address`` under ``prefix``, a set of pages served whole (the estate, the
    saved demo)."""

    return "/".join(filter(None, (prefix, address.strip("/"))))


def estate_path(name: str, prefix: str = ESTATE) -> str:
    """The address an estate page is asked by: its path ends in a slash, and its query, if any, follows untouched."""

    path, _, query = name.removeprefix(prefix).partition("?")
    rest = path.strip("/")
    return (f"/{rest}/" if rest else "/") + (f"?{query}" if query else "")


def _routes() -> dict[str, str]:
    """Every route that takes no argument, by name, at its path."""

    found: dict[str, str] = {}
    for route in routed():
        if route.name:
            with suppress(NoReverseMatch):
                found[route.name] = reverse(route.name)
    return found


def _record_routes() -> set[str]:
    """Every named route that takes a record: those ``_routes`` cannot reverse bare."""

    return {route.name for route in routed() if route.name} - set(_routes())


def _last(name: str) -> str:
    """The last word of a route's name or path: where a page is told from its neighbors."""

    return re.split(r"[/:]", name.strip("/"))[-1]


def _words(name: str) -> str:
    """A name or path as its words alone, so a path and a route name compare by what they say."""

    return re.sub(r"[-_:/]+", " ", name).strip()


def _offered(offers: Sequence[str]) -> str:
    """The names a refused page would take, one a line, each as it is typed and then what it is."""

    return "".join(f"\n  {offer}" for offer in offers)


def nearest(asked: str, named: Sequence[str] = ()) -> list[str]:
    """The pages closest to ``asked``, each as the name that reaches it, then what it is: first
    those whose last word is closest to its last word, those sharing one last word in the order
    their whole name or path is close to it, then those whose whole name or path is. A route is
    offered as its estate page, which no page known by name can shadow."""

    by_key: dict[str, list[str]] = {}
    for name in named:
        by_key.setdefault(name, []).append(f"{name} (a page by name)")
    for name, path in _routes().items():
        for key in (name, path):
            by_key.setdefault(key, []).append(f"{estate_name(path)} (the estate's {name})")
    by_last: dict[str, list[tuple[str, str]]] = {}
    for key, offers in by_key.items():
        by_last.setdefault(_last(key), []).extend((key, offer) for offer in offers)
    words = _words(asked)
    matched = [
        *(
            offer
            for match in difflib.get_close_matches(_last(asked), by_last, cutoff=0.6)
            for _, offer in sorted(
                by_last[match], key=lambda entry: -difflib.SequenceMatcher(None, words, _words(entry[0])).ratio()
            )
        ),
        *(offer for match in difflib.get_close_matches(asked, by_key, cutoff=0.5) for offer in by_key[match]),
    ]
    return list(dict.fromkeys(matched))[:_NEAREST]


def _route(address: str) -> str:
    return resolve(urlsplit(address).path).view_name


def _drawn(records: Records, every: Sequence[str]) -> Iterator[tuple[str, Drawn]]:
    """Each page the tool draws, with the name it is asked by, cheapest first, so a
    template on a page linked early waits on no more: the pages the estate links,
    then the catalog's entries, then the rest of ``every`` (the pages ``all``
    stands for) and of the routes a bare route name reaches, which no link leads
    to, then the records' pages those pages lead to (``each_route``)."""

    for address in records.linked():
        if page := records.at(address):
            yield address, page
    yield from records.entries()
    linked = set(records.linked())
    for address in dict.fromkeys([*every, *_routes().values()]):
        if address not in linked and (page := records.at(address)):
            yield address, page
    for address in each_route(list(records.linked()), records.links):
        if page := records.at(address):
            yield address, page


def _of_route(route: str, records: Records) -> Iterator[str]:
    """The estate's records of ``route`` it answers, each drawn only once its address is reached."""

    return (address for address in records.linked() if _route(address) == route and records.at(address))


def _takes_a_record(address: str) -> bool:
    match = resolve(urlsplit(address).path)
    return bool(match.args or match.kwargs)


def _names_a_record(name: str, record_routes: set[str]) -> bool:
    """Whether ``name`` is found only in the estate drawn: a route that takes a record, or ``template:<name>``."""

    return name.startswith(TEMPLATE) or name in record_routes


def naming_records(asked: Sequence[str]) -> list[str]:
    """The names of ``asked`` that only the estate drawn can resolve, so a tool
    checking names before it draws one leaves these to the run that does."""

    record_routes = _record_routes()
    return [name for name in asked if _names_a_record(name, record_routes)]


def _record(name: str, records: Records | None, every: Sequence[str]) -> str:
    """The page a record's name reaches: a route that takes a record, the
    address of its first one the estate links to, or ``template:<name>``, the
    first page ``_drawn`` finds that draws it, an address or a catalog entry's name."""

    if records is None:
        raise _refused(name, f"No page {name}: here a record's page is named by its path, estate/<path>", [])
    if name.startswith(TEMPLATE):
        template = name.removeprefix(TEMPLATE)
        if found := next((found for found, page in _drawn(records, every) if page.draws(template)), None):
            return found
        by_last: dict[str, list[str]] = {}
        for known in sorted({known for _, page in _drawn(records, every) for known in page.templates}):
            by_last.setdefault(known.rsplit("/", 1)[-1], []).append(known)
        close = difflib.get_close_matches(template.rsplit("/", 1)[-1], by_last, n=_NEAREST, cutoff=0.6)
        offers = [f"{TEMPLATE}{known}" for match in close for known in by_last[match]]
        raise _refused(name, f"No page or catalog entry draws {template}", offers[:_NEAREST])
    if address := next(_of_route(name, records), None):
        return address
    linked = sorted({_route(address) for address in records.linked()} & _record_routes())
    offers = difflib.get_close_matches(name, linked, n=_NEAREST, cutoff=0.5)
    said = f"No record of {name} is linked from the estate's pages"
    raise _refused(name, said, [f"{offer} (its first record)" for offer in offers])


def _no_record(name: str, address: str, records: Records) -> PageRefused:
    """A record's address the estate does not answer, refused with that route's records it does."""

    route = _route(address)
    theirs = [estate_name(known) for known in islice(_of_route(route, records), _RECORDS_OFFERED)]
    offers = [f"{route} (its first record)", *theirs] if theirs else []
    return _refused(name, f"No record at {estate_name(address)} in the estate", offers)


def _address(name: str, every: Sequence[str]) -> str | None:
    """The estate address ``name`` names, its query kept as an address keeps
    it, or None for a name that is no route: a route name (``search?q=hq``),
    a path, its leading slash optional once it holds one (``search/?q=hq``),
    the last word of exactly one path of ``every``, the estate's pages
    (``contacts``), or ``estate/<path>``. A word that ends no such path or
    several is None, so its refusal offers the nearest."""

    if not (is_estate(name) or name.startswith("/")):
        route, mark, query = name.partition("?")
        with suppress(NoReverseMatch):
            return reverse(route) + mark + query
        if "/" not in route:
            paths = {urlsplit(page).path for page in every}
            ending = {path for path in paths if _last(path) == route}
            return f"{ending.pop()}{mark}{query}" if len(ending) == 1 else None
        name = f"/{name}"
    address = estate_path(name if is_estate(name) else f"{ESTATE}{name}")
    try:
        resolve(urlsplit(address).path)
    except Resolver404:
        return None
    return address


def _one_page(
    name: str,
    every: Sequence[str],
    named: Sequence[str],
    records: Records | None,
    record_routes: set[str],
    *,
    by_word: bool,
) -> str:
    """The address of the one page ``name`` asks for, a record's or the
    estate's, or a catalog entry's name for a template only the catalog draws,
    or PageRefused saying why it is none, with the names it would take."""

    if _names_a_record(name, record_routes):
        return _record(name, records, every)
    if (address := _address(name, every if by_word else ())) is None:
        offers = nearest(urlsplit(estate_path(name)).path if is_estate(name) else name, named)
        raise _refused(name, f"No page {name}", offers)
    if records is not None and _takes_a_record(address) and records.at(address) is None:
        raise _no_record(name, address, records)
    return address


def _kinds(*, by_word: bool, named: bool, records: bool) -> str:
    """The kinds of name a page is, as the caller of ``pages`` takes them."""

    kinds = "estate/<path>, a path" + (", the last word of one estate page's path" if by_word else "")
    kinds += ", a route name" + (", a page by name" if named else "")
    kinds += ", a route that takes a record, template:<name>" if records else ""
    return f"A page is {kinds}, {'catalog/all, ' if named else ''}estate/all or all."


def pages(
    asked: Sequence[str],
    every: Sequence[str],
    named: Sequence[str] = (),
    records: Records | None = None,
    *,
    by_word: bool = True,
) -> list[str]:
    """The pages ``asked`` names, in order and once each: an estate page as its
    address, a page known by name (``named``, dev:look's gate pages) as its
    name. ``every`` is the estate's pages the browser gate walks from, which
    ``estate/all`` and nothing asked stand for, with the pages that walk adds
    (``each_route``) once ``records`` is given; ``all`` is those and ``named``.
    ``records`` is the estate drawn, which a record's page is found in and
    checked against, and a record's page of ``every`` it does not hold is left
    out of both. A bare word is the page of ``every`` whose path it ends unless
    ``by_word`` is false, for a caller that cannot tell it from a page another
    tool knows by name. Every name that is no page is refused together, each
    with the names it would take."""

    found, refused = [], []
    instead: dict[str, Any] = {}
    record_routes = _record_routes()

    def estate() -> list[str]:
        if records is None:
            return list(every)
        held = [address for address in every if not _takes_a_record(address) or records.at(address) is not None]
        # The walk follows every link, a download's among them, and only a page is drawn.
        return [*held, *(address for address in each_route(held, records.links) if records.at(address))]

    for name in asked or ["all"]:
        if name == "all":
            found += [*named, *estate()]
        elif name == f"{ESTATE}/all":
            found += estate()
        elif name in named:
            found.append(name)
        else:
            try:
                found.append(_one_page(name, every, named, records, record_routes, by_word=by_word))
            except PageRefused as said:
                refused.append(str(said))
                instead |= said.instead
    if refused:
        raise PageRefused(
            "\n".join([*refused, _kinds(by_word=by_word, named=bool(named), records=records is not None)]), instead
        )
    return list(dict.fromkeys(found))


# ------------------------------------------------------------------- a ref's worktree


class RefError(Exception):
    """The ref names no commit, or its worktree cannot be made."""


def _output(args: Sequence[str], root: Path) -> str:
    done = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    if done.returncode:
        raise RefError(done.stderr.strip() or f"git {args[0]} exited {done.returncode}")
    return done.stdout


def git(*args: str, root: Path = ROOT) -> list[str]:
    """The lines a git command prints. A list of file names is ``names``'."""

    return [line for line in _output(args, root).splitlines() if line]


def names(*args: str, root: Path = ROOT) -> list[str]:
    """The file names a git command lists, asked for NUL-separated (``-z`` after the
    subcommand), since in a list of lines git quotes a name holding a backslash, a
    double quote or a newline."""

    command = next(i for i, arg in enumerate(args) if not arg.startswith("-")) + 1
    listed = _output([*args[:command], "-z", *args[command:]], root)
    return [name for name in listed.split("\0") if name]


def commit_of(ref: str, root: Path = ROOT) -> str:
    """The full commit ``ref`` names."""

    try:
        return git("rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}", root=root)[0]
    except RefError:
        raise RefError(f"{ref!r} names no commit") from None


def commit_named(ref: str = "HEAD", root: Path = ROOT) -> str:
    """The commit ``ref`` names, short, and for a checkout holding changes past its HEAD, marked so."""

    changed = ref == "HEAD" and git("status", "--porcelain", root=root)
    return f"{commit_of(ref, root)[:12]}{'-changed' if changed else ''}"


# The browser suite lives outside any tests/ folder, since no image ships it; its modules and probes are cases.
BROWSER_SUITE = Path("tools", "browser")


def is_test_file(path: str) -> bool:
    """A file the suite runs or builds its cases from, rather than the code under test."""

    return "tests" in Path(path).parts[:-1] or Path(path).is_relative_to(BROWSER_SUITE)


def changed_paths(commit: str, root: Path = ROOT) -> tuple[list[str], list[str]]:
    """(present, deleted) paths where this tree, uncommitted work included, differs from the commit.
    A rename is its two halves, so the old path is among the deleted."""

    present = set(names("diff", "--name-only", "--no-renames", "--diff-filter=ACMT", commit, root=root))
    present |= set(names("ls-files", "--others", "--exclude-standard", root=root))
    deleted = names("diff", "--name-only", "--no-renames", "--diff-filter=D", commit, root=root)
    return sorted(present), sorted(deleted)


def changed_tests(
    commit: str, root: Path = ROOT, is_test: Callable[[str], bool] = is_test_file
) -> tuple[list[str], list[str]]:
    """(present, deleted) test files, as ``is_test`` tells them, of ``changed_paths``."""

    present, deleted = changed_paths(commit, root)
    return list(filter(is_test, present)), list(filter(is_test, deleted))


def overlay(tree: Path, present: Sequence[str], deleted: Sequence[str], root: Path = ROOT) -> None:
    """This tree's copy of each path in ``present`` laid over ``tree``, and each in ``deleted`` taken out."""

    for path in present:
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / path, tree / path)
    for path in deleted:
        (tree / path).unlink(missing_ok=True)


def _stop(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def trusted_mise(config: Path | str, state: Path | str) -> dict[str, str]:
    """The environment that has mise trust ``config`` and keep its records of that run in ``state``.

    mise records each config it trusts or loads in its state directory, and its reshim walks every
    record there, so a throwaway project's records go with it rather than into the Mac's. The
    caller's own checkout is trusted only in the real state, so no command run on that checkout gets it."""

    return {"MISE_TRUSTED_CONFIG_PATHS": str(config), "MISE_STATE_DIR": str(state)}


# The lockfile of the lint tools a tree pins, axe-core among them, which the survey reads.
LINT_TOOLS_LOCK = Path("tools", "lint", "package-lock.json")


def set_up_lint_tools(tree: Path) -> None:
    """Install the lint tools ``tree``'s own lockfile pins, by its own setup task, so a run
    there reads the axe-core release that ref pins; a ref older than the lockfile has none."""

    if not (tree / LINT_TOOLS_LOCK).is_file():
        return
    env = {**os.environ, **trusted_mise(tree, tree.parent / "mise-state")}
    done = subprocess.run(
        ["mise", "-C", str(tree), "run", "setup:lint-tools"], env=env, capture_output=True, text=True, check=False
    )
    if done.returncode:
        raise RuntimeError(f"setup:lint-tools failed in {tree}:\n{done.stdout}{done.stderr}")


@contextmanager
def worktree(commit: str, root: Path = ROOT, *, lint_tools: bool = False) -> Iterator[Path]:
    """A detached worktree of ``commit``, outside this checkout so mise reads only its config,
    beside a folder of its own for what a run there leaves; both gone however the block ends,
    a termination raised as an exit so it unwinds through here too. With ``lint_tools``,
    for a run that may survey a page, the tree has the lint tools it pins installed."""

    previous = signal.signal(signal.SIGTERM, _stop)
    try:
        with tempfile.TemporaryDirectory(prefix="hq-worktree-") as folder:
            tree = Path(folder) / "checkout"
            try:
                git("worktree", "add", "--detach", "--quiet", str(tree), commit, root=root)
                if lint_tools:
                    set_up_lint_tools(tree)
                yield tree
            finally:
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(tree)], cwd=root, capture_output=True, check=False
                )
                subprocess.run(["git", "worktree", "prune"], cwd=root, capture_output=True, check=False)
    finally:
        signal.signal(signal.SIGTERM, previous)
