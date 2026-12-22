"""fast's chain of passed trees: the base a run reads its change from, and
the record a pass leaves for the next run (docs/Development.md, What `fast`
runs)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tools.gate.landing import landing
from tools.gate.verdict import TREE_LINE
from tools.task import RefError, git

ROOT = Path(__file__).resolve().parents[2]
# The tree a run on the second machine was sent, which tools/gate/remote-host.sh names to it.
SENT = "HQ_GATE_SENT"
# The commit of the released branch the sent HEAD left, which tools/gate/remote.py hands every run there: nothing
# updates the branches of the checkout there.
SENT_RELEASED = "HQ_GATE_RELEASED"


# How far back first-parent history is read for a commit whose tree passed.
PASSED_REACH = 300


def fast_base(asked: str | None) -> tuple[str, str]:
    """(the commit the change is read from, why it is the one).

    With none asked for, the nearest commit whose tree passed: what the change
    from it leaves unselected had passed, which is what lets ``record_pass``
    record this tree. Without one in reach, the merge base with the branch
    HEAD lands on."""

    if asked:
        return merge_base(asked), f"the merge base with {asked}"
    if found := passed_ancestor(ROOT):
        commit, back = found
        return commit, f"the nearest commit whose tree passed, {back} back on first-parent history"
    reason = f"no commit within {PASSED_REACH} back has a passed tree, so the merge base with the branch HEAD lands on"
    return merge_base(None), reason


def passed_ancestor(root: Path) -> tuple[str, int] | None:
    """(the nearest commit on HEAD's first-parent history whose tree passed,
    how many commits back), or None within PASSED_REACH."""

    folder = passes(root)
    if not folder.is_dir():
        return None
    history = answered("log", "--first-parent", f"--max-count={PASSED_REACH}", "--format=%H %T", "HEAD", root=root)
    for back, line in enumerate(history):
        commit, _, tree = line.partition(" ")
        if (folder / tree).is_file():
            return commit, back
    return None


# The branches a release is cut from, the first that exists read.
RELEASED = ("origin/main", "main")


def released(root: Path = ROOT) -> tuple[str, ...]:
    """The refs the released branch is read at: RELEASED, or in the checkout a run was sent, the commit handed over."""

    if root != ROOT or not os.environ.get(SENT):
        return RELEASED
    if not (commit := os.environ.get(SENT_RELEASED)):
        sys.exit(f"{SENT_RELEASED} is empty: the sender has no {' or '.join(RELEASED)}, and the ones here are old")
    return (commit,)


def merge_base(base: str | None) -> str:
    """The merge base with the named base, or else with the branch HEAD lands
    on, or else with the first default that exists.

    A base that was asked for and does not resolve fails: falling back would
    quietly test a different change.
    """

    lands = landing(ROOT)
    for candidate in (base,) if base else (*([lands.ref] if lands else []), *released(ROOT)):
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

    for ref in released(root):
        if fork := answered("merge-base", "HEAD", ref, root=root):
            return ref, fork[0]
    return None


# Where a passed tree is recorded, under the repository's common git directory
# so every worktree shares it: a file named by the tree's hash, which a commit
# keeps when it is re-signed, empty or naming the machine the run was on. The agent hooks read it to hold a brief's
# base to a pass.
PASSES = ("severino", "fast-passes")
# What a pass CI proved names as where it ran.
ON_GITHUB = "CI on GitHub"


def passes(root: Path = ROOT) -> Path:
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir", root=root)[0]
    return Path(common).joinpath(*PASSES)


def tree_of(commit: str, root: Path = ROOT) -> str:
    return git("rev-parse", f"{commit}^{{tree}}", root=root)[0]


def record_pass(tree: str | None, base: str, *, whole: bool) -> None:
    """Record ``tree``, the one a passing run judged (None when the checkout
    changed in the run), and say so, when the run proves it: it selected the
    whole suite or the base's tree passed too, here or in CI on GitHub
    (``passed_in_ci``), so what the change left unselected is what had
    passed. A run that selected only what changed from an unpassed base
    proves nothing about the rest."""

    if not tree:
        return
    folder = passes()
    base_tree = tree_of(base)
    unproven = None if whole or (folder / base_tree).is_file() else passed_in_ci(base)
    if unproven:
        said = f"not recorded as passed: its base's tree has no pass here, and {unproven}"
    else:
        if not whole and not (folder / base_tree).is_file():
            # Recorded first, so the next run reads its base's pass from here.
            record(base_tree, ON_GITHUB)
            print(f"[fast] base {base[:9]} passed CI on GitHub, so its tree {base_tree[:9]} is recorded as passed")
        record(tree)
        said = "recorded as passed"
    print(f"[fast] tree {tree[:9]} {said}", flush=True)


def record_elsewhere(tree: str, verdict: str, where: str) -> bool:
    """Record ``tree`` as passed by a fast run on the machine ``where``, whose
    record of it there is ``verdict`` (its var/gate/fast.txt), when that names
    ``tree``: a verdict on any other tree records nothing. The file holds where
    the run was, beside the empty file a run here leaves."""

    if verdict.splitlines()[:1] != [TREE_LINE.format(tree)]:
        return False
    record(tree, where)
    return True


def record(tree: str, where: str = "") -> None:
    """Record ``tree`` as passed: the one write to the chain, empty for a run
    here, else naming where the run that proved it was."""

    folder = passes()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / tree).write_text(f"{where}\n" if where else "")


# The workflow whose run on a push to main runs each gate or finds them proven
# on the pull request that merged the same tree. Only a push's run counts: it
# built the commit it names, where a pull request's built the merge with its
# base and ran only the gates its change reached.
WORKFLOW = "ci.yml"
# How long GitHub has to answer before the run goes on unrecorded.
GITHUB_WAIT = 30


def passed_in_ci(commit: str) -> str | None:
    """None when CI's last completed run of a push of ``commit`` passed;
    otherwise what kept it from counting, in words. It asks GitHub once, through gh, and an
    error, no network or a commit GitHub lacks is an answer, never a failure."""

    # GitHub finds a run by the whole hash alone.
    commit = next(iter(answered("rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}")), commit)
    endpoint = f"repos/{{owner}}/{{repo}}/actions/workflows/{WORKFLOW}/runs"
    fields = (f"head_sha={commit}", "status=completed", "event=push")
    ask = ["gh", "api", "--method", "GET", endpoint, *(word for field in fields for word in ("-f", field))]
    try:
        done = subprocess.run(ask, cwd=ROOT, capture_output=True, text=True, timeout=GITHUB_WAIT, check=False)
    except OSError, subprocess.TimeoutExpired:
        return f"GitHub did not answer whether CI passed {commit[:9]}"
    if done.returncode:
        reason = (done.stderr.strip().splitlines() or ["gh failed"])[-1]
        return f"GitHub did not say whether CI passed {commit[:9]} ({reason})"
    # Newest first, as GitHub lists them.
    runs = json.loads(done.stdout).get("workflow_runs", [])
    if not runs:
        return f"CI has no completed run of a push of {commit[:9]}"
    if runs[0].get("conclusion") != "success":
        return f"CI's last run on {commit[:9]} ended {runs[0].get('conclusion')}"
    return None


if __name__ == "__main__":
    # Where HEAD left the released branch, for a task's own default base.
    print((released_fork() or sys.exit(f"no {' or '.join(RELEASED)} here"))[1])
