"""The shell scripts lint:shell:scripts checks: those among the files handed, or every one, new files Git would
track included."""

import re
import sys
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path

from tools.task import ROOT, names

SHELL = re.compile(rb"^(?:\#!.*(?:/|env )(?:sh|bash|dash|ksh)(?:\s|$)|# shellcheck shell=)")
# BSD mktemp fills only trailing Xs. A suffix leaves concurrent runs sharing one fixed path.
SUFFIX = re.compile(rb"""mktemp[^|;]*XXX+[^X"' )]""")


def is_script(path: Path) -> bool:
    """Only the first line declares the shell, including in a sourced library."""

    with path.open("rb") as source:
        return bool(SHELL.match(source.readline()))


def violations(path: Path, lines: Iterable[bytes], *, script: bool) -> Iterator[tuple[int, str]]:
    """ShellCheck cannot tell that a jobs listing needs every page or a template must work on BSD."""

    check_jobs = not path.match("test-*.sh")
    for number, line in enumerate(lines, 1):
        if check_jobs and b"gh api" in line and b"/jobs" in line and b"--paginate" not in line:
            yield number, "a run's jobs listed without --paginate"
        if script and SUFFIX.search(line.removesuffix(b"\n")):
            yield number, "a mktemp template with a suffix after its X's"


def main(files: Sequence[str] = (), root: Path = ROOT) -> int:
    failed = False
    sources = files or names("ls-files", "--cached", "--others", "--exclude-standard", root=root)
    scripts = {root / name: True for name in sources if (root / name).is_file() and is_script(root / name)}
    workflows = {*root.glob(".github/workflows/*.yml"), *root.glob(".github/actions/*/action.yml")}
    for path in sorted(workflows & {root / name for name in sources}):
        scripts.setdefault(path, False)
    for path, script in scripts.items():
        name = str(path.relative_to(root))
        if script and ("\n" in name or "\r" in name):
            print(f"ShellCheck needs one path per line. Rename {name!r}.", file=sys.stderr)
            failed = True
        elif script:
            print(name)
        with path.open("rb") as source:
            for line, why in violations(path, source, script=script):
                print(f"FAIL {name}:{line}: {why}", file=sys.stderr)
                failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
