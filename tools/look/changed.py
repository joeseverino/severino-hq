"""The shots a look against a base drew differently: a report, never a
verdict, so a layout that got worse reaches a reader before it lands.

Both sides are drawn on one machine, in one engine, on one clock, so a shot
that holds still is the same file byte for byte, and any byte that differs is
a pixel that moved. Comparing the files needs no image library: Playwright's
Python port has no screenshot assertion of its own (``toHaveScreenshot`` is
@playwright/test's), and a decoded pixel diff would only say how much moved,
which the shots beside each other say better.
"""

import html
import shutil
import struct
from dataclasses import dataclass
from pathlib import Path

# The folder of a run a look against a base fills with each changed pair and
# the pages that show them: what CI keeps as the pull request's artifact.
CHANGED = "changed"
# Its index, the pairs side by side, and its summary, a pull request's job summary.
INDEX = "index.html"
SUMMARY = "summary.md"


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
    its index and summary, ``said`` naming the two trees compared; the folder."""

    folder = into / CHANGED
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    rows, figures = [], []
    for each in found:
        shutil.copyfile(each.before, folder / f"{each.stem}.before.png")
        shutil.copyfile(each.after, folder / f"{each.stem}.after.png")
        was, now = each.heights
        rows.append(f"| `{each.name}` | {each.width} | {was} | {now} | `{each.stem}` |")
        figures.append(
            f"<section><h2>{html.escape(each.name)} at {each.width}</h2><div>"
            f'<figure><figcaption>Before, {was} px</figcaption><img src="{each.stem}.before.png" alt=""></figure>'
            f'<figure><figcaption>After, {now} px</figcaption><img src="{each.stem}.after.png" alt=""></figure>'
            "</div></section>"
        )
    head = f"{len(found)} of {looked} shots drew differently: {said}"
    table = ["| Page | Width | Height before | Height after | Shots |", "| --- | --- | --- | --- | --- |", *rows]
    summary = ["## Layout changes", "", head, "", *(table if rows else [])]
    (folder / SUMMARY).write_text("\n".join(summary) + "\n", encoding="utf-8")
    style = (
        "body{font:14px system-ui;margin:1rem}section>div{display:flex;gap:1rem;align-items:flex-start}"
        "figure{margin:0;flex:1;min-width:0}img{max-width:100%;border:1px solid #888}"
    )
    page = (
        f'<!doctype html><meta charset="utf-8"><title>Layout changes</title><style>{style}</style>'
        f"<h1>Layout changes</h1><p>{html.escape(head)}</p>{''.join(figures)}"
    )
    (folder / INDEX).write_text(page + "\n", encoding="utf-8")
    return folder
