"""The releases production has run, as GitHub's deployments record them.

``running`` prints the commit production runs now, and fails while none is
live or what runs is unknown: the one the Deploy Worker workflow deploys the
Worker from. With ``--if-live`` it prints nothing while none is live, as in a
deployment of HQ that never deployed: the one the upgrade drills upgrade from
(tools/lib/production-images.sh). ``changes COMMIT`` and ``rehearsed`` print
what the Deploy run's page says before its approval is asked for, as Markdown:
what the release changes, then what its rehearsal found and what approving it
does. Stdlib only: the jobs that run it set up no toolchain.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from functools import cache
from pathlib import Path
from typing import Any

from hq.platform.application import rehearsal_words, release_timeline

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
# As many commits as a summary lists before it leaves the rest to the comparison.
LISTED = 20
# What a squash merge ends its subject with: its pull request.
_PULL = re.compile(r" \(#(\d+)\)$")
# What Markdown may read as its own, each of which a backslash makes plain.
_PUNCTUATION = re.compile(r"([!-/:-@\[-`{-~])")


@cache
def declared() -> dict[tuple[str, str], str]:
    """What production runs after each outcome, by its status's state, as GraphQL spells one, and description."""

    outcomes = json.loads(OUTCOMES.read_text(encoding="utf-8"))["outcomes"].values()
    return {(each["state"].upper(), each["description"]): each["production"] for each in outcomes}


def deployments() -> list[dict[str, Any]]:
    """Production's deployments of the repository gh works in: GH_REPO's, else the checkout's."""

    fields = ("-F", "owner={owner}", "-F", "name={repo}", "-f", f"query={DEPLOYMENTS}")
    return _gh("graphql", *fields)["data"]["repository"]["deployments"]["nodes"]


def _gh(*asked: str) -> Any:
    done = subprocess.run(["gh", "api", *asked], capture_output=True, text=True, timeout=60, check=False)
    if done.returncode:
        raise OSError(f"gh api {asked[0]} exited {done.returncode}: {done.stderr.strip()}")
    return json.loads(done.stdout)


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


def plain(text: str) -> str:
    """Text HQ did not write, as Markdown that shows it and does nothing else."""

    return _PUNCTUATION.sub(r"\\\1", " ".join(text.split()))


def titled(commit: dict[str, Any], repository: str) -> str:
    """A commit by its subject, linked to the pull request that merged it, else to itself."""

    subject = commit["commit"]["message"].partition("\n")[0]
    pull = _PULL.search(subject)
    where = f"pull/{pull[1]}" if pull else f"commit/{commit['sha']}"
    return f"[{plain(subject)}]({repository}/{where})"


def changes(line: Sequence[release_timeline.Deployed], commit: str, repository: str) -> list[str]:
    """What deploying ``commit`` changes in what production runs, as Markdown."""

    live, previous = release_timeline.running(line), release_timeline.before(line, commit)
    again = live is not None and live.sha == commit
    base = commit if again or previous is None else previous.sha
    # Each way GitHub compares the two: what production gains, then what it loses.
    brings, removes = (_gh(f"repos/{{owner}}/{{repo}}/compare/{way}") for way in _ways(base, commit))
    does = "Puts back" if removes["total_commits"] else "Deploys"
    said = [f"### {does} {titled(removes['base_commit'], repository)}{' again' if again else ''}", ""]
    for heading, found in (("It also brings:", brings), ("It takes out of production:", removes)):
        others = [each for each in reversed(found["commits"]) if each["sha"] != removes["base_commit"]["sha"]]
        if others:
            said += [heading, "", *(f"- {titled(each, repository)}" for each in others[:LISTED]), ""]
        if len(others) > LISTED:
            said += ["The comparison lists the rest.", ""]
    if base == commit:
        return [*said, "Production already runs this commit." if again else "No release was live before it."]
    replaced = "the release it replaces" if live else "the last release known to be live"
    return [*said, f"[Compare with {replaced}]({repository}/compare/{_ways(base, commit)[0]})"]


def _ways(base: str, commit: str) -> tuple[str, str]:
    return f"{base}...{commit}", f"{commit}...{base}"


def rehearsed(verdict: str, failed: str, guide: str) -> list[str]:
    """What the rehearsal found and what approving the release does, as
    Markdown, from what hq-host printed: its ``Rehearsal:`` line, and its
    ``Failed:`` line where it printed one. ``guide`` is docs/Deployment.md."""

    again = "The deploy rehearses it again before it touches the live HQ, and refuses it if a check fails."
    outcomes = dict(each.partition("=")[::2] for each in verdict.split()[1:])
    if not outcomes:
        return ["**Not rehearsed.** The Rehearse job's log says why.", "", again]
    passed = outcomes.pop("result", "") == "pass"
    broken, rows = [], []
    for name, outcome in outcomes.items():
        # The host runs the release before, which may name a check this one does not.
        title, meaning = rehearsal_words.CHECKS.get(name, (plain(name), ""))
        found = plain(rehearsal_words.found(outcome))
        if f" {name}=" in failed:
            broken.append(f"- **{title}: {found}.** {rehearsal_words.APART.get((name, outcome), meaning)}")
        else:
            rows.append(f"| {title} | {found} |")
    where = "its rehearsal** on a copy of production's data"
    if passed:
        said = [f"**Passed {where}: all {len(rows)} checks.", "", _serving(outcomes.get("migrate", ""))]
    else:
        log = "Each step's output is in `/var/log/severino-hq/rehearsal.log` on the deploy host."
        said = [f"**Failed {where}.", "", *broken, "", rehearsal_words.REFUSAL, "", log]
    # Open where a failure names no check, so the one that failed is never folded away.
    fold = "<details>" if passed or broken else "<details open>"
    said += ["", f"{fold}<summary>What it checked</summary>", "", "| Check | Found |", "| --- | --- |", *rows, ""]
    said += [f"{again if passed else ''} [About the rehearsal]({guide}#a-rehearsal-before-approval).".strip()]
    return [*said, "", "</details>"]


def _serving(migrated: str) -> str:
    """Whether HQ serves through the deploy, by what its migration said on the copy."""

    serves = rehearsal_words.overlap(migrated).partition(":")[0]
    if serves == "yes":
        return "**HQ keeps serving while it switches.**"
    if serves == "no":
        took = plain(rehearsal_words.lasted(migrated))
        return f"**HQ pauses while it moves its data** ({took} in the rehearsal) and starts again. Requests wait."
    return "**HQ may pause while it switches**: the rehearsal did not say."


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m tools.pipeline.production")
    commands = parser.add_subparsers(dest="command", required=True)
    running = commands.add_parser("running", help="the commit production runs now")
    running.add_argument("--if-live", action="store_true", help="print nothing while no release is live")
    commands.add_parser("changes", help="what deploying COMMIT changes, as Markdown").add_argument("commit")
    commands.add_parser("rehearsed", help="what the rehearsal's lines, $VERDICT and $FAILED, say, as Markdown")
    args = parser.parse_args(argv)
    repository = f"{os.environ.get('GITHUB_SERVER_URL')}/{os.environ.get('GITHUB_REPOSITORY')}"
    if args.command == "rehearsed":
        guide = f"{repository}/blob/main/docs/Deployment.md"
        print("\n".join(rehearsed(os.environ["VERDICT"], os.environ["FAILED"], guide)))
        return 0
    try:
        line = timeline(deployments())
        if args.command == "changes":
            print("\n".join(changes(line, args.commit, repository)))
            return 0
    except (OSError, ValueError, subprocess.TimeoutExpired) as failed:
        print(f"GitHub's deployments were not read: {failed}", file=sys.stderr)
        return 1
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
