"""A look against a base: the same run in a worktree of the ref with this
checkout's lens laid over it, and what it found read back."""

import functools
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path

from django.conf import settings

from tools import task
from tools.browser import probes
from tools.look import kept as kept_bases
from tools.look.asked import _CLOCK, _FINDINGS, _SHOTS, KEEP_BASE, NOT_AT_BASE, _asked, this_run
from tools.look.report import Found, Measured, read_looked
from tools.task import PREFIX

# A composed look's base composes the set its commit can load, picked there.
lazy from tools.dev import extension_set

# The base's shots, written by the run at the base into this run's folder, so
# the two sides of a change are read together and outlive the base's worktree.
BASE_OUT = "base"


# What a look against a base lays over it from this checkout, so a finding is
# new for what the change drew rather than for how it was judged: the probes
# the survey runs. Every other file the base runs is its own (the look, the
# catalog, the fixtures and the seeds they read), so a page, an entry or a
# field only this tree has never reaches the base's code.
LENS = (Path(probes.__file__).resolve().parent,)


# The look itself, which imports every other module of the package.
LOOK = "tools.look.look"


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


def commit_asked(ref: str) -> str:
    """The commit ``--base`` names, refused when it names none."""

    try:
        return task.commit_of(ref, Path(settings.BASE_DIR).resolve())
    except task.RefError as error:
        raise AssertionError(f"--base {ref}: {error}") from None


def committed_at(commit: str) -> float:
    """When ``commit`` was made: where both sides of a look against it start
    their clock, so it draws the same moments in every look."""

    return float(task.git("show", "-s", "--format=%ct", commit, root=Path(settings.BASE_DIR))[0])


@contextmanager
def look_at(ref: str, rule: str, clock_at: float) -> Iterator[Future[tuple[Found, Measured, Found, list[str]]]]:
    """What this run finds, measures and hears go wrong, looked for at ``ref`` while
    the block runs, whose end stops it: the same task's run, in a worktree of it with only this checkout's lens (`LENS`) laid
    over it and this checkout's Playwright, so both are judged alike in one engine and the base
    draws with its own code. Its environment is this run's, but for a
    database of its own, this run's clock, and the CSS already read and the
    script's absolute path, since a relative path names this checkout, and
    without ``--css``'s sheet. With ``--keep-base`` a base kept there is read
    instead, and one that is not is drawn into it. A base whose look cannot
    run or does not finish is `BaseUnfit`, with why."""

    checkout = Path(settings.BASE_DIR).resolve()
    commit = commit_asked(ref)
    lens = [path.relative_to(checkout).as_posix() for path in LENS]
    present, deleted = task.changed_tests(commit, checkout, functools.partial(_in_lens, lens))
    shots = this_run() / BASE_OUT
    found = shots / kept_bases.FOUND
    if keep := _asked().text(KEEP_BASE):
        laid_over = {path: (checkout / path).read_bytes() for path in present} | dict.fromkeys(deleted)
        shots.symlink_to(kept_bases.folder(checkout / keep, kept_bases.drawn_from(commit, laid_over, _asked())))
    if found.is_file():
        print(f"{ref}: read from the shots kept of it in {keep}", flush=True)
        already: Future[tuple[Found, Measured, Found, list[str]]] = Future()
        already.set_result((*read_looked(found), []))
        yield already
        return
    # Making the worktree, its lint tools and its run are the base's to fail.
    try:
        with task.worktree(commit, checkout, lint_tools=True) as tree:
            task.overlay(tree, present, deleted, checkout)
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
                PREFIX + _SHOTS: str(shots),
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
            print(f"Looking at {ref} beside this checkout, in {tree}", flush=True)
            with (
                # The command this run was started with, run there by its own environment.
                subprocess.Popen(
                    [*python, *sys.argv],
                    cwd=tree,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                ) as run,
                ThreadPoolExecutor(1) as beside,
            ):

                def read() -> tuple[Found, Measured, Found, list[str]]:
                    """Each line it writes said here as it arrives, after ``ref``, then what it found."""

                    said = []
                    for line in run.stdout or ():
                        said.append(line)
                        print(f"{ref}: {line}", end="", flush=True)
                    if not found.is_file():
                        raise BaseUnfit(f"its look did not finish ({_why_it_ended(said)})")
                    looked = read_looked(found)
                    # A page that stopped or threw may draw next time, so a base with one is drawn again.
                    if keep and any(looked[-1].values()):
                        print(f"{ref}: not kept in {keep}, as a page of it had an error", flush=True)
                        found.unlink()
                    return *looked, kept

                try:
                    yield beside.submit(read)
                finally:
                    # uv hands this on to the run it started, which a kill would leave going.
                    run.terminate()
    except (task.RefError, RuntimeError, subprocess.CalledProcessError) as broke:
        raise BaseUnfit(f"its worktree could not be set up ({(str(broke).splitlines() or [''])[0]})") from None


# A line a Python traceback ends on, or a refusal a look prints: what ended a run.
_ENDED = re.compile(r"^(?:[\w.]+(?:Error|Exception|Exit|Interrupt)\b.*|mise run dev:look: .*)$")


def _why_it_ended(said: list[str]) -> str:
    """The last line a look ``said`` of what ended it, or its last line."""

    lines = [line.strip() for line in said if line.strip()]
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
