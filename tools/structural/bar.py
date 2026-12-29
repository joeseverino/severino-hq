"""The structural bar as a gate: fail on a near-duplicate function pair outside
tests that the baseline does not list (Structural Gate, in docs).

``--record`` rewrites the baseline. The pairs are kept under var/structural by
a digest of their inputs, so a run on inputs already read answers without the
graph.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from hq.platform.application.ui import counted
from tools.gate.tree import working_tree
from tools.structural.pairs import COLUMNS, similar_pairs
from tools.task import Usage, usage

ROOT = Path(__file__).resolve().parents[2]
BASELINE = Path(__file__).with_name("baseline.txt")
TOOL = "codebase-memory-mcp"
# Each function's MinHash fingerprint, compared here at the bar's
# threshold: the graph's own SIMILAR_TO edges stop at a fixed, higher one.
QUERY = f"MATCH (f) WHERE f:Function OR f:Method RETURN {', '.join(COLUMNS)}"
# The answer for each set of inputs the bar has read, by its key: an
# unchanged tree answers without indexing it again. The newest KEPT stay.
CACHE = ROOT / "var" / "structural"
KEPT = 16
# The checkout the graph indexes: the tree the key digests, which git writes
# into a repository of the bar's own. The graph aborts a run whose inputs move
# under it, and nothing but the bar writes here.
COPY = CACHE / "tree"
HEADER = (
    "# The near-duplicate pairs outside tests that a review found to be two\n"
    "# functions; `mise run lint:structural` fails on any other. The list only\n"
    "# shrinks. Rewrite with --record.\n"
)


def cli(store: Path, tool: str, arguments: dict) -> dict:
    # The graph's store and daemon directory are the gate's own, so it meets no
    # daemon an editor started from another build and no index of another tree.
    env = os.environ | {"CBM_CACHE_DIR": str(CACHE / "graph"), "CBM_RUNTIME_DIR": str(store / "run")}
    # The tool says why it could not answer: with --json, a tool's error is its
    # answer on stdout, and anything before the call on stderr.
    answer = subprocess.run(
        [TOOL, "cli", "--json", tool],
        input=json.dumps(arguments),
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if answer.returncode != 0:
        # A tool killed by a signal (the memory limit's, say) writes no stderr.
        ended = f"signal {-answer.returncode}" if answer.returncode < 0 else f"status {answer.returncode}"
        print(
            f"structural bar: the graph's {tool} ended on {ended}",
            answer.stdout,
            answer.stderr,
            sep="\n",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return json.loads(answer.stdout)


def graph_pages(store: Path, project: str) -> list[dict]:
    """Every page of the answer: the graph pages a large result, and the
    bar refuses one that does not add up to its total."""

    pages, cursor = [], None
    while True:
        page = cli(
            store,
            "query_graph",
            # The whole answer in one page where it fits: each page re-runs the query.
            {"project": project, "query": QUERY, "format": "json", "max_rows": 99998, "max_output_tokens": 1000000}
            | ({"cursor": cursor} if cursor else {}),
        )
        pages.append(page)
        answer = json.loads(page["content"][0]["text"])
        cursor = answer.get("next_cursor") if answer.get("has_more") else None
        if not cursor:
            return pages


def main(asked: Usage) -> int:
    # Only the repository's ignore rules apply, so every machine reads the same files.
    tree = working_tree(ROOT, user_ignores=False, leaving=[str(BASELINE.relative_to(ROOT))])
    key = inputs_key(tree)
    current = cached(key)
    if current is None:
        current = measure(tree)
        if current is None:
            return 1
        keep(key, current)
    else:
        print(f"structural bar: answered from {CACHE.relative_to(ROOT)}, which read these same inputs", file=sys.stderr)

    if asked.switch("record"):
        BASELINE.write_text(HEADER + "".join(f"{line}\n" for line in current))
        print("structural baseline recorded")
        return 0
    return compare(current)


def measure(tree: str) -> list[str] | None:
    """Every pair outside tests, from a graph of ``tree``; None when the
    graph's answer is refused."""

    project = "structural-bar"
    # The graph's indexes outlive the run, so the graph's own incremental
    # route reindexes only the files whose size, mtime or content moved, and
    # rebuilds whole on a store it cannot trust or a new index format. A lock
    # keeps a second run in this checkout from writing the store or COPY at once.
    indexes = CACHE / "graph"
    indexes.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Under /tmp: the daemon's socket lives in its run directory, and a socket's
    # path must fit 104 bytes, which macOS's per-user temporary directory overruns.
    with (
        (indexes / ".lock").open("w") as held,
        tempfile.TemporaryDirectory(prefix="cbm-", dir="/tmp") as scratch,
    ):
        fcntl.flock(held, fcntl.LOCK_EX)
        store = Path(scratch)
        (store / "run").mkdir(mode=0o700)
        check_out(tree)
        cli(store, "index_repository", {"repo_path": str(COPY), "mode": "full", "name": project})
        try:
            return similar_pairs(COPY, graph_pages(store, project))
        except ValueError as refused:
            print(f"the structural bar cannot trust the graph: {refused}", file=sys.stderr)
            return None


def check_out(tree: str) -> None:
    """Make COPY hold ``tree`` as git checks it out: a file whose content and
    stat the last checkout recorded is left alone, so the graph's incremental
    route sees only what moved; one changed, missing or gone is rewritten or
    removed."""

    meta = COPY / ".git"
    if not meta.is_dir():
        subprocess.run(["git", "init", "--quiet", "--template=", str(COPY)], check=True)
    # The tree's objects are the checkout's, which working_tree wrote.
    common = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (meta / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (meta / "objects" / "info" / "alternates").write_text(f"{common}/objects\n")
    env = os.environ | {"GIT_DIR": str(meta), "GIT_WORK_TREE": str(COPY)}
    subprocess.run(["git", "read-tree", "--reset", "-u", tree], cwd=COPY, env=env, check=True, capture_output=True)


def inputs_key(tree: str) -> str:
    """Everything the pairs depend on, as one digest: the graph's
    release, and the tree of every file git sees, the bar's own among them,
    which it indexes. The baseline is left out: it is compared after."""

    digest = hashlib.sha256(subprocess.run([TOOL, "--version"], check=True, capture_output=True).stdout)
    digest.update(tree.encode())
    return digest.hexdigest()


def cached(key: str) -> list[str] | None:
    """The pairs a run with these inputs found, or None when none is kept."""

    entry = CACHE / f"{key}.json"
    try:
        pairs = json.loads(entry.read_text())
    except OSError, ValueError:
        return None
    # The newest use keeps an entry, so the KEPT most recently used stay.
    entry.touch()
    return pairs


def keep(key: str, pairs: list[str]) -> None:
    """Keep these pairs as the answer for these inputs, and drop all but the KEPT newest entries."""

    CACHE.mkdir(parents=True, exist_ok=True)
    written = CACHE / f".{key}.{os.getpid()}"
    written.write_text(json.dumps(pairs))
    # A rename, so a run beside this one reads a whole entry or none.
    written.replace(CACHE / f"{key}.json")
    for stale in sorted(CACHE.glob("*.json"), key=last_used, reverse=True)[KEPT:]:
        stale.unlink(missing_ok=True)


def last_used(entry: Path) -> float:
    """When an entry was last written or read; a run beside this one may have just dropped it."""

    try:
        return entry.stat().st_mtime
    except OSError:
        return 0.0


def compare(current: list[str]) -> int:
    """Fail on each pair the baseline does not list; a listed pair that left passes."""

    known = set(BASELINE.read_text().splitlines())
    new = [line for line in current if line not in known]
    for line in new:
        print(f"new near-duplicate outside tests: {line}", file=sys.stderr)
    if new:
        print(
            f"{counted(len(new), 'new near-duplicate pair', 'new near-duplicate pairs')} outside tests. The baseline only"
            " shrinks, so the cure is to merge each pair into one function.",
            file=sys.stderr,
        )
        return 1
    print("structural bar holds")
    return 0


if __name__ == "__main__":
    sys.exit(main(usage()))
