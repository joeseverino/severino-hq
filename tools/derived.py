"""The check-or-write a derived file's writer runs as its lint:drift-* gate
(docs/Development.md, Derived files)."""

import os
import subprocess
import sys
from pathlib import Path

from tests.mise_tasks import ROOT, mise_tasks, task_vars


def hold(path: Path, built: bytes, gate: str, *, fix: bool, wrote: str = "") -> int:
    """Check ``path`` holds ``built``, or write it when ``fix``, the gate's ``--fix``.

    ``wrote`` adds to the line a write prints."""

    name = path.relative_to(ROOT)
    if path.exists() and path.read_bytes() == built:
        print(f"{name} is current.")
        return 0
    if not fix:
        print(f"{name} is behind its source; run `mise run {gate} --fix` and commit the result.", file=sys.stderr)
        return 1
    path.write_bytes(built)
    print(f"Wrote {name}{wrote}.")
    return 0


def rewrite() -> None:
    """Run the declared writers in order, sharing one Django startup across management commands."""

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "hq.config.settings")
    import django
    from django.core.management import call_command

    django.setup()
    checked = False
    for name, task in mise_tasks().items():
        if "derived" not in task["tags"]:
            continue
        if command := task_vars(task).get("command"):
            print(f"[{name}] {command}", flush=True)
            call_command(command, skip_checks=checked)
            # The next writer may be a task of its own, whose lines go straight to the terminal.
            sys.stdout.flush()
            checked = True
        else:
            subprocess.run(["mise", "run", name, "--fix"], check=True)


if __name__ == "__main__":
    rewrite()
