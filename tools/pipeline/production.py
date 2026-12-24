"""The releases production has run, as GitHub's deployments record them.

``previous COMMIT`` prints the commit production ran before COMMIT, or nothing
when no other release was live: the Deploy workflow's compare link.
``running`` prints the commit production runs now, and fails while none is
live or what runs is unknown: the one the Deploy Worker workflow deploys the
Worker from. With ``--if-live`` it prints nothing while none is live, as in a
deployment of HQ that never deployed: the one the upgrade drills upgrade from
(tools/lib/production-images.sh). Stdlib only: the jobs that run it set up no
toolchain.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from functools import cache
from pathlib import Path
from typing import Any

from hq.platform.application import release_timeline

# The record the Deploy workflow writes of each release (.github/workflows/deploy.yml),
# newest first, each with its statuses newest first, in one request.
DEPLOYMENTS = """query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    deployments(environments: ["production"], first: 100, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { commitOid statuses(first: 20) { nodes { state description } } }
    }
  }
}"""
# What each status the workflow writes means, as it writes them.
OUTCOMES = Path(__file__).resolve().parents[2] / "deploy" / "outcomes.json"


@cache
def declared() -> dict[tuple[str, str], str]:
    """What production runs after each outcome, by its status's state, as GraphQL spells one, and description."""

    outcomes = json.loads(OUTCOMES.read_text(encoding="utf-8"))["outcomes"].values()
    return {(each["state"].upper(), each["description"]): each["production"] for each in outcomes}


def deployments() -> list[dict[str, Any]]:
    """Production's deployments of the repository gh works in: GH_REPO's, else the checkout's."""

    fields = ("-F", "owner={owner}", "-F", "name={repo}", "-f", f"query={DEPLOYMENTS}")
    done = subprocess.run(["gh", "api", "graphql", *fields], capture_output=True, text=True, timeout=60, check=False)
    if done.returncode:
        raise OSError(f"gh api graphql exited {done.returncode}: {done.stderr.strip()}")
    return json.loads(done.stdout)["data"]["repository"]["deployments"]["nodes"]


def timeline(deployments: Sequence[dict[str, Any]]) -> list[release_timeline.Deployed]:
    """GitHub's deployments as HQ's one reading of which release was live when takes them."""

    return [
        release_timeline.Deployed(each["commitOid"], _production(each["statuses"]["nodes"])) for each in deployments
    ]


def _production(statuses: Sequence[dict[str, Any]]) -> str:
    """What production ran after a deployment, by its statuses: its release once one said
    success, which it keeps after a newer release marks it inactive, else what its newest
    status's declared outcome says."""

    if any(status["state"] == "SUCCESS" for status in statuses):
        return release_timeline.RELEASE
    return declared().get((statuses[0]["state"], statuses[0]["description"]), "") if statuses else ""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m tools.pipeline.production")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("previous", help="the commit production ran before COMMIT").add_argument("commit")
    running = commands.add_parser("running", help="the commit production runs now")
    running.add_argument("--if-live", action="store_true", help="print nothing while no release is live")
    args = parser.parse_args(argv)
    try:
        line = timeline(deployments())
    except (OSError, ValueError, subprocess.TimeoutExpired) as failed:
        print(f"GitHub's deployments were not read: {failed}", file=sys.stderr)
        return 1
    if args.command == "previous":
        if previous := release_timeline.before(line, args.commit):
            print(previous.sha)
        return 0
    if unknown := release_timeline.unknown_since(line):
        print(f"What production runs is unknown since the deploy of {unknown.sha}.", file=sys.stderr)
        return 1
    live = release_timeline.running(line)
    if live is None:
        if args.if_live:
            return 0
        print("No release of HQ is live.", file=sys.stderr)
        return 1
    print(live.sha)
    return 0


if __name__ == "__main__":
    sys.exit(main())
