"""lint:edge-version: a change to the receiver's code fails until its version moves past main's.

A push to main releases the receiver under the version it prints, once
(``.github/workflows/hq-edge.yml``), so code that changed under a released
version would reach no server. Its code is the packages of this module its
binary is built from and the files released beside it. ``controller/api`` is
left out: it embeds HQ's whole contract, which changes for every provider."""

import re
import subprocess
import sys
from pathlib import Path

from tools.gate.forks import ROOT, answered, merge_base, released_fork

EDGE = "controller/edge/edge.go"
_CONTRACT = "controller/api"
_VERSION = re.compile(r'^const Version = "(\d+)"$', re.MULTILINE)


def sources() -> list[str]:
    """Where the receiver's code is, as git reads paths."""

    built = subprocess.run(
        ["go", "list", "-deps", "-f", "{{with .Module}}{{if .Main}}{{$.Dir}}{{end}}{{end}}", "./controller/cmd/hq-edge"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )  # fmt: skip
    folders = {Path(each).relative_to(ROOT.resolve()).as_posix() for each in built.stdout.split()} - {_CONTRACT}
    return [f":(glob){folder}/*.go" for folder in sorted(folders)] + ["deploy/targets/severino-hq-edge-*"]


def version(source: str) -> int:
    found = _VERSION.search(source)
    if found is None:
        raise SystemExit(f"lint:edge-version: no version is declared in {EDGE}")
    return int(found[1])


def main(argv: list[str]) -> int:
    # A pull request is checked out as its merge commit alone, whose first parent is main's tip.
    tip, fork = released_fork() or (base := merge_base(argv[0] if argv else None), base)
    changed = answered("diff", "--name-only", fork, "--", *sources(), ":(exclude)*_test.go")
    released, current = version("\n".join(answered("show", f"{tip}:{EDGE}"))), version((ROOT / EDGE).read_text())
    if not changed or current > released:
        return 0
    print("\n".join(changed), flush=True)
    print(
        f"lint:edge-version: the receiver's code changed in the files above and main has version {released}. Set"
        f' Version to "{released + 1}" in {EDGE}, and Needed beside it where HQ now needs what changed.',
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main([each for each in sys.argv[1:] if each]))
