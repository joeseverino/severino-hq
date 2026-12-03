"""The branch a host tree lands on, the one answer fast's base and the
composed extension set both read. Stdlib only: a pick of the extension set,
which every composing step asks first, loads none of HQ."""

from __future__ import annotations

import subprocess
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path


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
    itself, as CI reads it (tools/pipeline/coordinated-branches.sh). One with none lands as itself
    where ``among`` holds its name (an integration branch not yet pushed). Else it is a worktree's own
    work, landed on the tracking branch it was made from, the one it is nearest (fewest commits of its
    own off it, then fewest of the branch's it lacks), and named as that branch is pushed, since its
    pull request names its upstream; a tie is no landing. A branch with no upstream is another
    worktree's own work, which no tree is made from, however near. A detached tree lands nowhere: it
    is a gate's copy of one commit (test --at, the second machine's)."""

    if not (own := git(root, "symbolic-ref", "-q", "--short", "HEAD")):
        return None
    if upstream := git(root, "for-each-ref", "--format=%(upstream)", f"refs/heads/{own}"):
        return Landing(_pushed_as(upstream), upstream)
    if own in among:
        return Landing(own, f"refs/heads/{own}")
    listed = git(root, "for-each-ref", "--format=%(refname:lstrip=2) %(upstream)", "refs/heads") or ""
    apart: dict[tuple[str, str], tuple[int, ...]] = {}
    for name, _, upstream in sorted(line.partition(" ") for line in listed.splitlines()):
        counts = (git(root, "rev-list", "--left-right", "--count", f"HEAD...refs/heads/{name}") or "").split()
        if upstream and len(counts) == 2:
            apart[name, upstream] = tuple(map(int, counts))
    nearest = [made for made, distance in apart.items() if distance == min(apart.values())]
    if len(nearest) != 1:
        return None
    ((name, upstream),) = nearest
    return Landing(_pushed_as(upstream), f"refs/heads/{name}")
