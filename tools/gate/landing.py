"""The branch a host tree lands on, the one answer fast's base and the
composed extension set both read, and where HEAD left it and the one a release
is cut from: the commits a gate reads a change against. Stdlib only: a pick of
the extension set, which every composing step asks first, loads none of HQ."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# The branches a release is cut from, the first that exists read.
RELEASED = ("origin/main", "main")


@dataclass(frozen=True)
class Landing:
    """A branch a tree lands on: its name, as a pull request names it, and the ref it is read at."""

    branch: str
    ref: str


def git(root: Path, *args: str) -> str | None:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)
    return done.stdout.strip() if done.returncode == 0 else None


def _pushed_as(upstream: str) -> str:
    """The branch an upstream ref names, as a pull request names it: refs/remotes/<remote>/<branch>, or
    refs/heads/<branch> for a branch made to track a local one."""

    return upstream.split("/", 3 if upstream.startswith("refs/remotes/") else 2)[-1]


def landing(root: Path, among: Collection[str] = ()) -> Landing | None:
    """The branch the tree at ``root`` lands on, or None.

    A branch with an upstream lands on it: a pushed one is a pull request's head, so it lands as
    itself. One with none lands as itself
    where ``among`` holds its name (an integration branch not yet pushed). Else it is a worktree's own
    work, landed on the tracking branch it was made from, the one it is nearest (fewest commits of its
    own off it, then fewest of the branch's it lacks), and named as that branch is pushed, since its
    pull request names its upstream; a tie is no landing. A branch with no upstream is another
    worktree's own work, which no tree is made from, however near. A detached tree lands nowhere: it
    is a gate's copy of one commit (test --at)."""

    if not (own := git(root, "symbolic-ref", "-q", "--short", "HEAD")):
        return None
    if upstream := git(root, "for-each-ref", "--format=%(upstream)", f"refs/heads/{own}"):
        return Landing(_pushed_as(upstream), upstream)
    if own in among:
        return Landing(own, f"refs/heads/{own}")
    # Every branch in one walk: a checkout can hold hundreds, and a rev-list for each is a process for each.
    listed = git(root, "for-each-ref", "--format=%(refname:lstrip=2) %(upstream) %(ahead-behind:HEAD)", "refs/heads")
    apart: dict[tuple[str, str], tuple[int, int]] = {}
    for name, upstream, ahead, behind in (line.split(" ") for line in (listed or "").splitlines()):
        if upstream:
            apart[name, upstream] = (int(behind), int(ahead))
    nearest = [made for made, distance in apart.items() if distance == min(apart.values())]
    if len(nearest) != 1:
        return None
    ((name, upstream),) = nearest
    return Landing(_pushed_as(upstream), f"refs/heads/{name}")


def merge_base(base: str | None) -> str:
    """The merge base with the named base, or else with the branch HEAD lands
    on, or else with the first default that exists.

    A base that was asked for and does not resolve fails: falling back would
    quietly test a different change.
    """

    lands = landing(ROOT)
    for candidate in (base,) if base else (*([lands.ref] if lands else []), *RELEASED):
        if found := git(ROOT, "merge-base", "HEAD", candidate):
            return found
    sys.exit(f"{base} has no merge base with HEAD; pass a ref that exists" if base else "no base found; pass one")


def answered(*args: str, root: Path = ROOT) -> list[str]:
    """What a git command prints, or nothing where git refuses (no upstream, no history in common)."""

    return (git(root, *args) or "").splitlines()


def released_fork(root: Path = ROOT) -> tuple[str, str] | None:
    """The default branch and the commit of it HEAD left, or None where no default branch exists.
    A pull request squashes to one commit there, so what a release adds is read against this one."""

    for ref in RELEASED:
        if fork := git(root, "merge-base", "HEAD", ref):
            return ref, fork
    return None


if __name__ == "__main__":
    # Where HEAD left the released branch, for a task's own default base.
    print((released_fork() or sys.exit(f"no {' or '.join(RELEASED)} here"))[1])
