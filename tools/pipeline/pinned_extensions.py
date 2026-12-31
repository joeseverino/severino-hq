"""The extensions this tree pins, fetched for a job of the pipeline.

``composition/extensions.json`` pins them all by one commit of the repository
that holds them: its full hash, which names every byte of what is built.
``fetch`` puts that commit at ``extensions/`` with its history, from the
repository and by the read-only deploy key its environment names, and masks in
this public log every name an extension goes by. ``list`` prints each
package's id and directory. A tree that pins no commit has no extensions, nor
has a repository that names none, whatever its tree pins: a copy of this one
carries the pin and composes the host alone.
``newer`` tells the Renovate run the commit the pin may move to.

Stdlib only: the job that runs it sets up no toolchain.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import IO

from tools.pipeline.plugin_identity import identity

PINNED = Path("composition/extensions.json")
CHECKOUT = Path("extensions")
# Extensions taken out on purpose, a JSON list of ids in their repository. A
# deploy refuses an image that drops one it runs unless it is named here
# (controller/host/extensions.go).
RETIRED = "retired.json"
# Says to seal-failure-logs.sh that this job read no extension.
HOST_ALONE = "COMPOSES_HOST_ALONE=true"
NONE = "This tree pins no extensions, or this repository names none."
# GitHub's host keys, which its API publishes over HTTPS (GET /meta).
GITHUB = ("gh", "api", "meta", "--jq", '.ssh_keys[] | "github.com " + .')


def pinned(document: Path = PINNED) -> str:
    """The commit this tree pins, "" for none."""
    commit = json.loads(document.read_text())["commit"]
    if commit and not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise SystemExit(f"{document} pins {commit!r}: a full 40-character commit, or an empty one for no extensions")
    return commit


def packages(checkout: Path = CHECKOUT) -> list[Path]:
    """Each package the checkout holds: itself or a packages/<name>/, where a pyproject.toml is."""
    return sorted(found.parent for at in ("", "packages/*/") for found in checkout.glob(f"{at}pyproject.toml"))


def retired(checkout: Path = CHECKOUT) -> list[str]:
    declared = checkout / RETIRED
    return json.loads(declared.read_text()) if declared.exists() else []


def names(checkout: Path, repository: str) -> Iterator[str]:
    """Every name an extension goes by."""
    for package in packages(checkout):
        declared = identity(package, repository)
        yield from (package.name, declared["distribution"], declared["plugin-id"], declared["plugin-id"].split(".")[-1])
    for name in retired(checkout):
        yield from (name, name.split(".")[-1])


def masked(*found: str) -> None:
    """Mask each name with - or _, in lower, Title and UPPER case, as a title or constant spells it.

    Later steps run uv and Django, which echo wheel filenames, app labels and
    (when a test fails) table and column names into the log.
    """
    spelled = {name.replace(old, new) for name in found for old, new in (("-", "_"), ("_", "-"))}
    for spelling in sorted({case for name in spelled for case in (name, name[:1].upper() + name[1:], name.upper())}):
        print(f"::add-mask::{spelling}")


def git(at: Path, *command: str, said: IO[str], **environment: str) -> str:
    """What git prints in ``at``. What it complains of goes to ``said``, since it can name the repository."""
    run = ["git", "-c", "transfer.fsckObjects=true", "-C", str(at), *command]
    return subprocess.run(
        run, check=True, stdout=subprocess.PIPE, stderr=said, env=os.environ | environment, text=True
    ).stdout


def read(at: Path, ref: str, repository: str, key: str, said: IO[str]) -> None:
    """``ref`` of ``repository`` with its history, into a new repository at ``at``."""
    with tempfile.TemporaryDirectory() as held:
        private, known = Path(held, "key"), Path(held, "known_hosts")
        private.touch(0o600)
        private.write_text(key.strip() + "\n")
        known.write_text(subprocess.run(GITHUB, check=True, stdout=subprocess.PIPE, stderr=said, text=True).stdout)
        ssh = f"ssh -i {private} -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile={known}"
        git(at, "init", "--quiet", said=said)
        address = f"git@github.com:{repository}.git"
        git(at, "fetch", "--quiet", "--no-tags", address, ref, said=said, GIT_SSH_COMMAND=ssh)


def fetch(commit: str, repository: str, key: str, log: Path) -> None:
    """``commit`` of ``repository`` at CHECKOUT. What git says goes to ``log``."""
    with log.open("w") as said:
        read(CHECKOUT, commit, repository, key, said)
        git(CHECKOUT, "checkout", "--quiet", "--detach", commit, said=said)


def newer(commit: str, repository: str, key: str) -> str:
    """The head of ``repository``'s main where the pin may move to it, "" where it may not.

    A release carries what its pin holds and nothing else, so main must hold
    the commit pinned now: one pinned from a branch not merged yet stays. So
    does one whose tree is main's, as the merge that brings it leaves it, since
    moving would build the same files. Nothing read is left behind for the
    steps after this one.
    """
    with tempfile.TemporaryDirectory() as at, tempfile.TemporaryFile("w") as said:
        read(Path(at), "refs/heads/main", repository, key, said)
        held = git(Path(at), "rev-list", "--no-commit-header", "--format=%H %T", "FETCH_HEAD", said=said)
    trees = dict(line.split() for line in held.splitlines())
    head = next(iter(trees))
    if commit not in trees:
        print("::notice title=Extensions pin kept::The extensions' main does not hold the pinned commit."
              " Merge the pinned branch there with a merge commit.")  # fmt: skip
        return ""
    return head if trees[head] != trees[commit] else ""


def tell_newer(commit: str) -> int:
    """Give the job's later steps the pinned commit and the one it may move to, or neither."""
    if not commit or not (repository := os.environ.get("EXTENSIONS_REPOSITORY", "")):
        print(NONE)
        return 0
    try:
        head = newer(commit, repository, os.environ["EXTENSIONS_DEPLOY_KEY"])
    except subprocess.CalledProcessError:
        # git's reason names the repository, and Check extensions seals the same one.
        print("::error title=Extensions not read::The extensions' main was not fetched. CI's Check extensions job"
              " reads them by the same key and seals the reason.")  # fmt: skip
        return 1
    if head:
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            output.write(f"pinned={commit}\nnewer={head}\n")
    print(f"The pin may move to {head}." if head else "The pin stays.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("command", choices=("fetch", "list", "newer"))
    command = parser.parse_args(argv).command
    if command == "list":
        for package in packages():
            print(identity(package)["plugin-id"], package.relative_to(CHECKOUT), sep="\t")
        return 0
    commit = pinned()
    if command == "newer":
        return tell_newer(commit)
    CHECKOUT.mkdir()
    repository, withheld = os.environ.get("EXTENSIONS_REPOSITORY", ""), Path(os.environ["WITHHELD_DIR"])
    if not repository:
        with Path(os.environ["GITHUB_ENV"]).open("a") as job:
            job.write(f"{HOST_ALONE}\n")
    if not commit or not repository:
        print(NONE)
        return 0
    masked(repository, repository.split("/")[-1])
    withheld.mkdir(parents=True, exist_ok=True)
    try:
        fetch(commit, repository, os.environ["EXTENSIONS_DEPLOY_KEY"], withheld / "extensions-fetch.log")
        masked(*names(CHECKOUT, repository))
    except (subprocess.CalledProcessError, SystemExit) as refused:
        # What a package says of itself names it, so neither reason is printed here.
        (withheld / "extensions-refused.log").write_text(f"{refused}\n")
        print("::error title=Extensions not read::The pinned commit was not fetched, or a package of it does not read."
              " The reason is in this run's sealed failure logs.")  # fmt: skip
        return 1
    print(f"{len(packages())} extensions at {commit}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
