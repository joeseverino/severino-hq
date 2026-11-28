"""Every task of this checkout as mise reads it, one list: mise.toml's and those under mise-tasks/, and the files each runs."""

import functools
import json
import re
import subprocess
import tomllib
from collections.abc import Sequence
from pathlib import Path, PurePath
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


@functools.cache
def mise_tasks() -> dict[str, dict[str, Any]]:
    """Each task by name, templates applied. A file task's ``file`` names its source, which holds its usage."""

    listed = subprocess.run(
        ["mise", "tasks", "ls", "--json", "--hidden", "--no-global"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    tasks = {task["name"]: task for task in json.loads(listed.stdout)}
    # lint:drift-gitattributes declares the file it writes, so a listing with
    # no such task is a read that failed (an empty answer, a task file mise left
    # out), which a writer fed by it would write as the truth.
    if not any(writes(task) for task in tasks.values()):
        raise RuntimeError(
            f"mise listed no task that declares a file it writes, so the listing failed. {listed.stderr}"
        )
    return tasks


# A task's own var in a script, as a template's run names it: mise's listing
# leaves it unrendered, and renders it from the extending task's vars.
_VAR = re.compile(r"\{\{\s*vars\.(\w+)\s*\}\}")


def body(task: dict[str, Any]) -> str:
    """What the task runs: a file task's whole source, a TOML task's run scripts
    with each ``{{ vars.NAME }}`` its own vars give rendered.

    A step that runs another task is listed as a table, {"task": name, ...}, and is not a script."""

    if task["file"]:
        return Path(task["file"]).read_text()
    scripts = "\n".join(each for each in task["run"] if isinstance(each, str))
    if not _VAR.search(scripts):
        return scripts
    declared = task_vars(task)
    return _VAR.sub(lambda var: declared[var[1]], scripts)


@functools.cache
def _config(source: str) -> dict[str, Any]:
    return tomllib.loads(Path(source).read_text())


def task_vars(task: dict[str, Any]) -> dict[str, str]:
    """The vars a TOML task declares, which mise's listing leaves out: a file
    under mise-tasks/ holds its tasks at the top, mise.toml under ``tasks``."""

    if task["file"]:
        return {}
    config = _config(task["source"])
    return config.get(task["name"], config.get("tasks", {}).get(task["name"], {})).get("vars", {})


def writes(task: dict[str, Any]) -> list[str]:
    """Each file, or git glob of files, the task writes whole from a source:
    its ``vars.writes``, the one declaration of a derived file
    (docs/Development.md, Derived files)."""

    return task_vars(task).get("writes", "").split()


def runs(task: dict[str, Any]) -> list[Path]:
    """The files of this checkout a task's run names: a script by its path, or
    a module the dotted way (``python -m a.b``, ``manage.py test a.b.Case``).

    A file task is its own script, so it names none."""

    if task["file"]:
        return []
    return named(body(task))


def named(run: str) -> list[Path]:
    """The files of this checkout a script names, as ``runs`` reads a task's run."""

    scripts = [ROOT / path for path in re.findall(r"[\w/.-]+\.(?:sh|py)\b", run) if (ROOT / path).is_file()]
    for dotted in re.findall(r"\b[a-z_]+(?:\.\w+)+", run):
        parts = dotted.split(".")
        found = next(
            (
                ROOT.joinpath(*parts[:end]).with_suffix(".py")
                for end in range(len(parts), 0, -1)
                if ROOT.joinpath(*parts[:end]).with_suffix(".py").is_file()
            ),
            None,
        )
        if found and found not in scripts:
            scripts.append(found)
    return scripts


def matched(path: PurePath, sources: Sequence[str]) -> bool:
    """Whether mise counts ``path``, relative to the task's dir, among ``sources``: the last entry it
    matches decides, one starting with ``!`` taking it out. A glob is gitignore's, as globset reads
    it: ``*`` stays within a segment and ``**`` spans any number, a trailing one reaching the files
    beneath, which is what PurePath.full_match answers."""

    counted = False
    for entry in sources:
        if path.full_match(entry.removeprefix("!")):
            counted = not entry.startswith("!")
    return counted


@functools.cache
def run_files() -> frozenset[str]:
    """Every file of this checkout a task's run names, from its root."""

    return frozenset(path.relative_to(ROOT).as_posix() for task in mise_tasks().values() for path in runs(task))


def locks(name: str) -> list[str]:
    """The locks the task takes, as mise resolves them, templates applied."""

    # Absent, false or true (the task's own name in its repository), or a list of names.
    lock = mise_tasks()[name].get("lock")
    return lock if isinstance(lock, list) else []


# The machine's heavy turn, the lock tools/gate/turn.py names; hq's tests read
# this module and may not import tools/.
HEAVY_LOCK = "heavy"
