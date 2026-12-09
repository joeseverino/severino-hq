"""The shots a look against a base drew differently: a report, never a
verdict, so a layout that got worse reaches a reader before it lands.

Both sides are drawn on one machine, in one engine, on one clock, so a shot
that holds still is the same file byte for byte, and any byte that differs is
a pixel that moved. Comparing the files needs no image library: Playwright's
Python port has no screenshot assertion of its own (``toHaveScreenshot`` is
@playwright/test's), and a decoded pixel diff would only say how much moved,
which the shots beside each other say better.

A catalog entry is shot only where the change can draw it differently: its
markup or the content security policy its page is answered under differ
between the two trees, or a static file its page loads does (`unchanged`). The two sides' markup is read alike, each by its own catalog
in a process of its own on the run's clock, so an entry neither side shoots
is one whose drawing nothing in the change reaches.
"""

import hashlib
import json
import os
import shutil
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

from tools import task
lazy from hq.platform.core.tests.browser import catalog
lazy from tools.look.reach import reach

# The folder of a run a look against a base fills with each changed pair,
# named before and after, and its summary: what CI keeps as the pull
# request's artifact and job summary.
CHANGED = "changed"
SUMMARY = "summary.md"


# Run in a tree's own Django, each catalog entry named on stdin drawn on the
# clock in MARKUP_AT, held before the catalog is imported, and the digest of
# its markup and the content security policy every catalog page is answered
# under, as Django's middleware builds it, printed as JSON by name.
_MARKUP = """
import hashlib, json, os, sys
from datetime import UTC, datetime
from hq.platform.application import derivation_testing
at = datetime.fromtimestamp(float(os.environ["MARKUP_AT"]), UTC)
derivation_testing.hold(lambda: at)
from django.conf import settings
from django.utils.csp import build_policy
from hq.platform.core.tests.browser import catalog
answered = build_policy(settings.SECURE_CSP)
names = [name for name in sys.stdin.read().split() if name in catalog.CATALOG]
print(json.dumps({name: hashlib.sha256((answered + catalog.page(name)).encode()).hexdigest() for name in names}))
"""


def markup(names: list[str], python: list[str], tree: Path, env: dict[str, str], at: float) -> dict[str, str]:
    """The digest of each of ``names`` the catalog at ``tree`` draws, by name;
    one it does not hold is left out. ``python`` runs Python there with its settings."""

    done = subprocess.run(
        [*python, "-c", _MARKUP],
        input="\n".join(names),
        cwd=tree,
        env=env | {"MARKUP_AT": str(at)},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout.strip().splitlines()[-1])


def _static(tree: Path) -> dict[str, str]:
    """Each file under ``tree``'s static/ git does not ignore, by its path, with its digest."""

    listed = task.names("ls-files", "--cached", "--others", "--exclude-standard", "--", "static", root=tree)
    return {path: hashlib.sha256((tree / path).read_bytes()).hexdigest() for path in listed if (tree / path).is_file()}


def unchanged(names: list[str], here: dict[str, str], there: dict[str, str], base: Path, commit: str) -> set[str]:
    """Each catalog entry of ``names`` both trees draw alike: the same markup
    (``here`` and ``there``, by `markup`) and no static file changed that it
    can load. A changed sheet reaches the entries one of its changed rules can
    match (`reach`, against ``commit``); any other static file, a script or a
    face, reaches every entry."""

    ours, theirs = _static(task.ROOT), _static(base)
    moved = sorted(path for path in ours.keys() | theirs.keys() if ours.get(path) != theirs.get(path))
    reached: set[str] = set()
    for path in moved:
        if not path.endswith(".css"):
            return set()
        with mock.patch.dict(os.environ, {task.FAST_BASE: commit}):
            reached |= set(reach(path).entries) if path in ours else set(catalog.CATALOG)
    return {name for name in names if name in here and here[name] == there.get(name) and name not in reached}


@dataclass(frozen=True)
class Changed:
    """One page at one width drawn differently, with its height on each side."""

    name: str
    width: int
    before: Path
    after: Path

    @property
    def heights(self) -> tuple[int, int]:
        return _height(self.before), _height(self.after)

    @property
    def stem(self) -> str:
        return self.after.stem


def _height(png: Path) -> int:
    """A PNG's height, read from its header (IHDR, the first chunk)."""

    with png.open("rb") as file:
        head = file.read(24)
    return struct.unpack(">I", head[20:24])[0]


def changed(looked: list[tuple[str, int, Path]], base: Path) -> list[Changed]:
    """Each of ``looked`` (a page, its width and its shot) whose shot differs
    from the one of the same name in ``base``; one the base has no shot of is
    left out, since the look says those apart (``DRAWN_ONLY_HERE``)."""

    found = []
    for name, width, shot in looked:
        before = base / shot.name
        if shot.is_file() and before.is_file() and shot.read_bytes() != before.read_bytes():
            found.append(Changed(name, width, before, shot))
    return found


def line(each: Changed) -> str:
    """What a look prints of one changed shot."""

    was, now = each.heights
    tall = f"{was} px tall, as before" if was == now else f"{was} px tall before, {now} now"
    return f"drew differently: {each.name} at {each.width}, {tall}"


def write(found: list[Changed], looked: int, into: Path, said: str) -> Path:
    """The pairs of ``found`` copied into ``into``'s ``CHANGED`` folder, with
    its summary, ``said`` naming the two trees compared; the folder."""

    folder = into / CHANGED
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    rows = []
    for each in found:
        shutil.copyfile(each.before, folder / f"{each.stem}.before.png")
        shutil.copyfile(each.after, folder / f"{each.stem}.after.png")
        was, now = each.heights
        rows.append(f"| `{each.name}` | {each.width} | {was} | {now} | `{each.stem}` |")
    head = f"{len(found)} of {looked} shots drew differently: {said}"
    table = ["| Page | Width | Height before | Height after | Shots |", "| --- | --- | --- | --- | --- |", *rows]
    summary = ["## Layout changes", "", head, "", *(table if rows else [])]
    (folder / SUMMARY).write_text("\n".join(summary) + "\n", encoding="utf-8")
    return folder
