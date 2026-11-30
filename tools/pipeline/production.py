"""The releases production has run, as GitHub's deployments record them.

``previous COMMIT`` prints the commit production ran before COMMIT, or nothing
when no other release was live: the Deploy workflow's compare link.
``running`` prints the commit production runs now, and fails while none is
live or what runs is unknown: the one the Deploy Worker workflow deploys the
Worker from. With ``--if-live`` it prints nothing while none is live, as in a
deployment of HQ that never deployed: the one the upgrade drill upgrades from
(mise-tasks/image/verify/upgrade). Stdlib only: the jobs that run it set up no
toolchain.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from hq.platform.application import release_timeline

# The record the Deploy workflow writes of each release (.github/workflows/deploy.yml).
DEPLOYMENTS = "repos/{owner}/{repo}/deployments?environment=production&per_page=100"
# What each status the workflow writes means, as it writes them.
OUTCOMES = Path(__file__).resolve().parents[2] / "deploy" / "outcomes.json"

Statuses = Callable[[int], list[dict[str, Any]]]


@cache
def declared() -> tuple[dict[str, Any], ...]:
    return tuple(json.loads(OUTCOMES.read_text(encoding="utf-8"))["outcomes"].values())


def outcome(status: dict[str, Any]) -> dict[str, Any] | None:
    """The declared outcome a deployment status reports, by its state and description
    together: None for a status the workflow did not write from the declaration."""

    return next(
        (
            each
            for each in declared()
            if each["state"] == status.get("state") and each["description"] == status.get("description")
        ),
        None,
    )


def gh(path: str) -> Any:
    done = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=60, check=False)
    if done.returncode:
        raise OSError(f"gh api {path.partition('?')[0]} exited {done.returncode}: {done.stderr.strip()}")
    return json.loads(done.stdout)


def statuses(ident: int) -> list[dict[str, Any]]:
    return gh(f"repos/{{owner}}/{{repo}}/deployments/{ident}/statuses")


@dataclass(frozen=True)
class Releases:
    previous: str | None
    # Whether the release itself was ever marked live, and the commit production runs now.
    deployed: bool
    running: str | None
    # Whether the release went live with a check after its deploy failed.
    check_failed: bool = False
    # The deploy whose rollback failed since production last went live, which
    # leaves what it runs unknown: running is None then.
    unknown_since: str | None = None


def releases(release: str, deployments: list[dict[str, Any]], statuses: Statuses) -> Releases:
    """The release production ran before ``release``, and what it runs now, through HQ's
    one reading of which release was live when (``release_timeline``). A deployment's
    statuses keep its "success" after a newer release marks it inactive."""

    newest = sorted(deployments, key=lambda each: each["created_at"], reverse=True)
    kept = {deployment["id"]: statuses(deployment["id"]) for deployment in newest}
    line = [release_timeline.Deployed(deployment["sha"], _production(kept[deployment["id"]])) for deployment in newest]
    # Its newest run to go live says how it stands.
    live = next(
        (
            status
            for deployment in newest
            if deployment["sha"] == release
            for status in kept[deployment["id"]]
            if status["state"] == "success"
        ),
        None,
    )
    previous, running, unknown = (
        release_timeline.before(line, release),
        release_timeline.running(line),
        release_timeline.unknown_since(line),
    )
    return Releases(
        previous.sha if previous else None,
        live is not None,
        running.sha if running else None,
        bool((outcome(live) or {}).get("check_failed")) if live is not None else False,
        unknown.sha if unknown else None,
    )


def _production(kept: list[dict[str, Any]]) -> str:
    """What production ran after a deployment, by its statuses: its release once one said
    success, else what its newest status's declared outcome says."""

    if any(status["state"] == "success" for status in kept):
        return release_timeline.RELEASE
    ended = outcome(kept[0]) if kept else None
    return ended["production"] if ended else ""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m tools.pipeline.production")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("previous", help="the commit production ran before COMMIT").add_argument("commit")
    running = commands.add_parser("running", help="the commit production runs now")
    running.add_argument("--if-live", action="store_true", help="print nothing while no release is live")
    args = parser.parse_args(argv)
    try:
        found = releases(getattr(args, "commit", ""), gh(DEPLOYMENTS), statuses)
    except (OSError, ValueError, subprocess.TimeoutExpired) as failed:
        print(f"GitHub's deployments were not read: {failed}", file=sys.stderr)
        return 1
    if args.command == "previous":
        if found.previous:
            print(found.previous)
        return 0
    if found.unknown_since:
        print(f"What production runs is unknown since the deploy of {found.unknown_since}.", file=sys.stderr)
        return 1
    if found.running is None:
        if args.if_live:
            return 0
        print("No release of HQ is live.", file=sys.stderr)
        return 1
    print(found.running)
    return 0


if __name__ == "__main__":
    sys.exit(main())
