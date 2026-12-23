"""Where HEAD left the branch it lands on, and the one a release is cut from:
the commits a gate reads a change against."""

from __future__ import annotations

import sys
from pathlib import Path

from tools.gate.landing import landing
from tools.task import RefError, git

ROOT = Path(__file__).resolve().parents[2]

# The branches a release is cut from, the first that exists read.
RELEASED = ("origin/main", "main")


def merge_base(base: str | None) -> str:
    """The merge base with the named base, or else with the branch HEAD lands
    on, or else with the first default that exists.

    A base that was asked for and does not resolve fails: falling back would
    quietly test a different change.
    """

    lands = landing(ROOT)
    for candidate in (base,) if base else (*([lands.ref] if lands else []), *RELEASED):
        try:
            return git("merge-base", "HEAD", candidate, root=ROOT)[0]
        except RefError, IndexError:
            if base:
                sys.exit(f"fast: {base} has no merge base with HEAD; pass a ref that exists")
    sys.exit("fast: no base found; pass one (mise run fast <ref>)")


def answered(*args: str, root: Path = ROOT) -> list[str]:
    """What a git command prints, or nothing where git refuses (no upstream, no history in common)."""

    try:
        return git(*args, root=root)
    except RefError:
        return []


def released_fork(root: Path = ROOT) -> tuple[str, str] | None:
    """The default branch and the commit of it HEAD left, or None where no default branch exists.
    A pull request squashes to one commit there, so what a release adds is read against this one."""

    for ref in RELEASED:
        if fork := answered("merge-base", "HEAD", ref, root=root):
            return ref, fork[0]
    return None


if __name__ == "__main__":
    # Where HEAD left the released branch, for a task's own default base.
    print((released_fork() or sys.exit(f"no {' or '.join(RELEASED)} here"))[1])
