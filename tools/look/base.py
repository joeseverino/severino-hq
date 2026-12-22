"""A look against a base: the same run in a worktree of the ref with this
checkout's lens laid over it, what it found read back, and what a page can
read named as one tree, so a change made while a look draws is said."""

import functools
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from contextlib import ExitStack
from importlib.metadata import version
from pathlib import Path

from django.conf import settings

from hq.platform.core.stalls import stall_watch
from tools import task
from tools.browser import probes
from tools.browser.probes.audit import AUDIT
from tools.look.asked import _ASKED, _CLOCK, _FINDINGS, _SHOTS, NOT_AT_BASE, _asked, this_run
from tools.look.report import (
    Found,
    Measured,
)
from tools.look.shares import Looked
from tools.task import PREFIX

# The catalog builds its entries from the shared parts' constructors as it is
# imported, so a base whose constructors this tree's catalog does not fit still
# looks at every other page: it is read only for a name nothing else is.
# A composed look's base composes the set its commit can load, picked there.
lazy from tools.dev import extension_set

# A run the gate sent to its second machine is told so.

# dev:look runs perf in its share, and perf declares what it draws.

# The base's shots, written by the run at the base into this run's folder, so
# the two sides of a change are read together and outlive the base's worktree.
BASE_OUT = "base"


# What a look against a base lays over it from this checkout, so a finding is
# new for what the change drew rather than for how it was judged: the probes
# the survey runs. Every other file the base runs is its own (the look, the
# catalog, the fixtures and the seeds they read), so a page, an entry or a
# field only this tree has never reaches the base's code.
LENS = (AUDIT.resolve(), Path(probes.__file__).resolve().parent)


# What a page or this look can read, as git pathspecs, so a run names a change
# to one while it draws (`changed_since`): the whole tree less what neither
# reads, with the look's own Python and shell added back (`look_reads`). It
# excludes rather than lists, since pages read files all over the tree (the
# controller's JSON contracts, a systemd timer): a path an
# exclusion misses costs a needless line, while one a list misses hides a
# change to what was drawn. Out are the tests and the tools, lint and type
# config (pyproject.toml, since uv.lock holds what a request imports), the
# committed OpenAPI document, which only its drift gate reads (the served one
# is built from the routes and registries), and the Go controller,
# a separate program.
SURVEY_INPUTS = (
    ".",
    ":(exclude)docs",
    ":(exclude,glob)**/tests/**",
    ":(exclude)tools",
    ":(exclude)mise-tasks",
    ":(exclude)mise.fast.toml",
    ":(exclude)pyproject.toml",
    ":(exclude)hq/platform/api/hq-api.openapi.json",
    ":(exclude).github",
    ":(exclude,glob)controller/**/*.go",
    ":(exclude,glob)**/*.md",
    ":(exclude)LICENSE",
)


# The task a look runs in, whose sourced shell files it reads too.
LOOK_TASK = "mise-tasks/dev/look"


# The look itself, which imports every other module of the package.
LOOK = "tools.look.look"
_LOOK = LOOK.replace(".", "/") + ".py"


_SOURCED = re.compile(r"^\s*\.\s+\./(\S+)", re.MULTILINE)


# What a run says last when a file a page reads changed while it ran. Its
# findings still stand as found, and the gate keeps a verdict whose tree
# changed under it as no tree's (tools/gate/verdict.py), so it is said rather
# than failed, and the reader decides from the files named whether to look again.
TREE_CHANGED = (
    "the tree changed while dev:look ran ({}): its shots and findings read the tree it began on, {},"
    " up to each change, so they hold for neither tree, and no survey of either is kept as a pass"
)


# How many of the files that changed it names.
_CHANGED_NAMED = 5


def _commit(ref: str) -> str:
    """The commit ``ref`` names in this checkout, and for HEAD whether the
    checkout holds changes past it: what a report was looked at."""

    git = ["git", "-C", str(settings.BASE_DIR)]
    sha = subprocess.run([*git, "rev-parse", "--short", ref], capture_output=True, text=True, check=False).stdout
    said = sha.strip() or f"{ref} (unknown)"
    if ref == "HEAD":
        changed = subprocess.run([*git, "status", "--porcelain"], capture_output=True, text=True, check=False).stdout
        said += " with uncommitted changes" if changed.strip() else ""
    return said


def _snapshot_env(root: Path, store: Path) -> dict[str, str]:
    """The environment git writes a snapshot of ``root`` in: an index and an
    object store in ``store``, the checkout's objects read beside them, so the
    checkout's index and objects are left as they were."""

    objects = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-path", "objects"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    Path(store, "objects").mkdir(parents=True, exist_ok=True)
    return os.environ | {
        "GIT_INDEX_FILE": str(Path(store, "index")),
        "GIT_OBJECT_DIRECTORY": str(Path(store, "objects")),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects,
    }


def look_reads(root: Path) -> list[str]:
    """The files `SURVEY_INPUTS` leaves out that a page or this look still
    runs: the Python this look and every kept module import, with each
    package's ``__init__.py`` above them, as Ruff's import graph reads them,
    and the shell files the look's task sources."""

    listed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *SURVEY_INPUTS],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    graph = json.loads(
        subprocess.run(
            [sys.executable, "-m", "ruff", "analyze", "graph", "--quiet", "."],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    reached: set[str] = set()
    todo = [_LOOK, *(p for p in listed if p.endswith(".py"))]
    while todo:
        if (path := todo.pop()) in reached:
            continue
        reached.add(path)
        packages = [f"{parent.as_posix()}/__init__.py" for parent in Path(path).parents if parent != Path()]
        todo += [p for p in (*graph.get(path, ()), *packages) if (root / p).is_file()]
    shell, task = set(), [LOOK_TASK]
    while task:
        if (path := task.pop()) not in shell and (root / path).is_file():
            shell.add(path)
            task += _SOURCED.findall((root / path).read_text(encoding="utf-8"))
    return sorted((reached | shell) - set(listed))


def tree_of(root: Path, store: Path | None = None) -> str:
    """The files a look can read in the checkout at ``root`` (`SURVEY_INPUTS`
    and `look_reads`) as one git tree id, untracked ones too and none git
    ignores, so two checkouts that differ in any of them name different trees.
    It is written into ``store``, kept for `changed_since` to read, or a
    folder of its own."""

    with ExitStack() as stack:
        folder = store or Path(stack.enter_context(tempfile.TemporaryDirectory()))
        env = _snapshot_env(root, folder)
        git = ["git", "-C", str(root)]
        subprocess.run([*git, "add", "--all", "--", *SURVEY_INPUTS], env=env, capture_output=True, check=True)
        own = Path(folder, "look-reads")
        own.write_text("".join(f":(literal){path}\0" for path in look_reads(root)), encoding="utf-8")
        subprocess.run(
            [*git, "add", "--all", f"--pathspec-from-file={own}", "--pathspec-file-nul"],
            env=env,
            capture_output=True,
            check=True,
        )
        return subprocess.run([*git, "write-tree"], env=env, capture_output=True, text=True, check=True).stdout.strip()


def changed_since(tree: str, root: Path, store: Path) -> list[str]:
    """The files that differ between ``tree``, the one the run began on, kept in
    ``store``, and the checkout at ``root`` now: none when it holds still."""

    now = tree_of(root, store)
    if now == tree:
        return []
    listed = subprocess.run(
        ["git", "-C", str(root), "diff-tree", "-r", "-z", "--name-only", "--no-renames", tree, now],
        env=_snapshot_env(root, store),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [path for path in listed.split("\0") if path]


def tree_changed(tree: str, changed: list[str]) -> str:
    """What a run whose files ``changed`` under it says last, naming the tree it began on."""

    named = ", ".join(changed[:_CHANGED_NAMED]) + (
        f" and {len(changed) - _CHANGED_NAMED} more" if len(changed) > _CHANGED_NAMED else ""
    )
    return TREE_CHANGED.format(named, tree[:12])


def _relay(command: list[str], sink, ref: str, **options) -> None:
    """Run ``command``, each line it writes kept in ``sink`` and said here as
    it arrives, after ``ref``, so the base's pass reads apart from this one's
    and a hang there names its page. The command is killed if this run ends
    first."""

    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, **options
    ) as run:
        try:
            for line in run.stdout or ():
                sink.write(line)
                print(f"{ref}: {line}", end="", flush=True)
        except BaseException:
            run.kill()
            raise


# Run at a base, each module named on its stdin imported and every name it
# imports read, so a lazy import of a name the base lacks, or a key its tables
# lack (a selector a probe reads as it loads), fails here rather than mid-look;
# each that fails is printed after `_UNIMPORTABLE`, then the first line of why.
_UNIMPORTABLE = "unimportable: "


_IMPORTS = f"""
import importlib, sys
for name in sys.stdin.read().split():
    try:
        module = importlib.import_module(name)
        for each in list(vars(module)):
            getattr(module, each)
    except Exception as error:
        why = (str(error).splitlines() or [""])[0]
        print({_UNIMPORTABLE!r} + name + " " + type(error).__name__ + ": " + why, flush=True)
"""


class BaseUnfit(Exception):
    """Why the base cannot be looked at with this tree's lens, so the look goes on without it."""


def _module(path: str) -> str:
    return ".".join(Path(path).with_suffix("").parts).removesuffix(".__init__")


def _unimportable(tree: Path, modules: list[str], python: list[str], env: dict[str, str]) -> dict[str, str]:
    """Each of ``modules`` that does not import at ``tree``, with why."""

    done = subprocess.run(
        [*python, "-c", _IMPORTS],
        input="\n".join(modules),
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    said = (
        line.removeprefix(_UNIMPORTABLE).partition(" ")
        for line in done.stdout.splitlines()
        if line.startswith(_UNIMPORTABLE)
    )
    failed = {name: why for name, _, why in said}
    # Python that ends before it says (a module exits as it loads, the settings fail) fails them all.
    if done.returncode and not failed:
        failed = {name: (done.stderr.strip().splitlines() or ["Python ended early"])[-1] for name in modules}
    return failed


def _put_back(tree: Path, commit: str, paths: list[str]) -> None:
    """Each of ``paths`` at ``tree`` as ``commit`` has it, or gone where it has none."""

    held = [path for path in paths if task.git("ls-tree", commit, "--", path, root=tree)]
    if held:
        task.git("checkout", commit, "--", *held, root=tree)
    for path in set(paths) - set(held):
        (tree / path).unlink(missing_ok=True)


def kept_own(
    tree: Path,
    commit: str,
    laid: list[str],
    python: list[str],
    env: dict[str, str],
    *,
    taken: tuple[str, ...] = (),
    loads: tuple[str, ...] = (LOOK,),
) -> list[str]:
    """The files of this tree's lens laid over the worktree ``tree`` of
    ``commit`` (``laid``, with ``taken`` those this tree took out) that the
    base cannot run, each put back as the base has it, or taken out where the
    base has none: the files put back. A Python file that does not import there
    goes first, until every one left does; then, should the base's own modules
    ``loads`` (its look, its survey and catalog with it) still not import, the
    whole lens is the base's own. A base that cannot import those even so is
    `BaseUnfit`. ``python`` is the command that runs Python there with its settings."""

    checked = [path for path in laid if path.endswith(".py")]
    kept: list[str] = []
    while checked and (failed := _unimportable(tree, list(map(_module, checked)), python, env)):
        back = [path for path in checked if _module(path) in failed]
        _put_back(tree, commit, back)
        kept += back
        checked = [path for path in checked if path not in back]
    # Only Python laid or taken out changes what imports there.
    rest = [path for path in [*laid, *taken] if path not in kept]
    if any(path.endswith(".py") for path in rest) and _unimportable(tree, list(loads), python, env):
        _put_back(tree, commit, rest)
        kept += rest
        if failed := _unimportable(tree, list(loads), python, env):
            name, why = next(iter(failed.items()))
            raise BaseUnfit(f"its own {name} does not import there ({why})")
    return sorted(kept)


def look_at(
    ref: str, rule: str, clock_at: float, narrow: Callable[[Path, list[str], dict[str, str], str], str] | None = None
) -> tuple[Found, Measured, Found, list[str]]:
    """What this run finds, measures and hears go wrong, looked for at ``ref``: the same
    task's run, in a worktree of it with only this checkout's lens (`LENS`) laid
    over it and this checkout's Playwright, so both are judged alike in one engine and the base
    draws with its own code. Its environment is this run's, but for a
    database of its own, this run's clock, and the CSS already read and the
    script's absolute path, since a relative path names this checkout, and
    without ``--css``'s sheet. ``narrow``, given the worktree, the Python that
    runs there, its environment and the commit, names the pages it draws instead
    of those asked. A ref that names no commit is refused; a base
    whose look cannot run or does not finish is `BaseUnfit`, with why."""

    checkout = Path(settings.BASE_DIR).resolve()
    try:
        commit = task.commit_of(ref, checkout)
    except task.RefError as error:
        raise AssertionError(f"--base {ref}: {error}") from None
    lens = [path.relative_to(checkout).as_posix() for path in LENS]
    present, deleted = task.changed_tests(commit, checkout, functools.partial(_in_lens, lens))
    # Making the worktree, its lint tools and its run are the base's to fail.
    try:
        with task.worktree(commit, checkout, lint_tools=True) as tree:
            task.overlay(tree, present, deleted, checkout)
            found, log = tree.parent / "found.json", tree.parent / "look.log"
            # The kept test database is migrated for this checkout's code, so the base makes its own in its worktree.
            left = {f"{PREFIX}base", "VIRTUAL_ENV", "SEVERINO_TEST_DATABASE_PATH"}
            env = {name: value for name, value in os.environ.items() if name not in left}
            env |= {
                PREFIX + _FINDINGS: str(found),
                PREFIX + _CLOCK: str(clock_at),
                "SEVERINO_DATABASE_PATH": str(tree.parent / "look.sqlite3"),
                f"{PREFIX}rule": rule,
                # Drawn as its tree draws, so a sheet laid over this side reads as what it fixes and breaks.
                f"{PREFIX}css": "",
                PREFIX + _SHOTS: str(this_run() / BASE_OUT),
                # This run installed the engine both sides draw in.
                "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "1",
            }
            if script := _asked().text("eval"):
                env[f"{PREFIX}eval"] = str(Path(settings.BASE_DIR, script).resolve())
            if _asked().switch("composed"):
                picked = extension_set.at_commit(commit)
                print(f"{ref}: {picked.said}", flush=True)
                env |= picked.composed
            python = ["uv", "run", "--group", "browser", "--with", f"playwright=={version('playwright')}", "python"]
            shell = [*python, "manage.py", "shell", "--no-imports", "-v", "0"]
            if kept := kept_own(tree, commit, present, shell, env, taken=tuple(deleted)):
                print(f"{ref}: {_its_own(kept)}", flush=True)
            if narrow:
                env[f"{PREFIX}{_ASKED}"] = narrow(tree, shell, env, commit)
            print(f"Looking at {ref} first, in {tree}", flush=True)
            # The run there is watched by its own stall watch.
            with log.open("w", encoding="utf-8") as sink, stall_watch.paused():
                # The command this run was started with, run there by its own environment.
                _relay([*python, *sys.argv], sink, ref, cwd=tree, env=env)
            if not found.is_file():
                raise BaseUnfit(f"its look did not finish ({_why_it_ended(log.read_text(encoding='utf-8'))})")
            looked = Looked.read(found)
            return looked.found, looked.measured, looked.errors, kept
    except (task.RefError, RuntimeError, subprocess.CalledProcessError) as broke:
        raise BaseUnfit(f"its worktree could not be set up ({(str(broke).splitlines() or [''])[0]})") from None


# A line a Python traceback ends on, or a refusal a look prints: what ended a run.
_ENDED = re.compile(r"^(?:[\w.]+(?:Error|Exception|Exit|Interrupt)\b.*|mise run dev:look: .*)$")


def _why_it_ended(log: str) -> str:
    """The last line in a look's ``log`` that says what ended it, or its last line."""

    lines = [line.strip() for line in log.splitlines() if line.strip()]
    return next((line for line in reversed(lines) if _ENDED.match(line)), lines[-1] if lines else "it said nothing")


# What a look says of a base it could not look at, which it judges without:
# every finding counts, as with no base asked.
BASE_UNFIT = "--base {}: not looked at, as {}; judged without a base, so every finding counts"


def _in_lens(lens: list[str], path: str) -> bool:
    return any(path == part or path.startswith(f"{part}/") for part in lens)


def _its_own(kept: list[str]) -> str:
    return f"drawn with its own {', '.join(kept)}, or none where it has none, as this tree's do not run there"


# What the look that asked says of those pages as it closes.
DRAWN_ONLY_HERE = "not drawn at {}, so judged here alone"


def drawn_at_base(found: Found, unanswered: dict[str, int | None]) -> Found:
    """What a look at a base hands the run that asked: ``found`` less each page
    that did not answer there (a record only that run's tree holds), said, so
    that run judges it alone as it does a page the base predates."""

    for name in unanswered:
        print(f"{name}: {NOT_AT_BASE}", flush=True)
    return {key: said for key, said in found.items() if key[0] not in unanswered}
