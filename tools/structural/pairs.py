"""The near-duplicate pairs among the functions the code graph fingerprints."""

from __future__ import annotations

import json
import math
import re
import subprocess
from collections import defaultdict
from collections.abc import Iterable
from itertools import combinations, pairwise
from operator import eq
from pathlib import Path
from typing import NamedTuple

COLUMNS = ["f.file_path", "f.name", "f.parent_class", "f.fp", "f.start_line", "f.end_line"]
SLOTS = 64
# A pair is near when this share of its MinHash slots agree. The graph draws
# SIMILAR_TO only at 0.95, where every pair outside tests is generated code;
# 0.85 is where the pairs a reader finds by hand appear.
THRESHOLD = 0.85


class Unit(NamedTuple):
    path: str
    name: str
    owner: str
    slots: tuple[str, ...]
    lines: range

    def label(self) -> str:
        return f"{self.path}::{self.owner + '.' if self.owner else ''}{self.name}"

    def encloses(self, other: Unit) -> bool:
        """Whether other is defined inside this unit, whose fingerprint then reads other's body too."""

        return (
            self.path == other.path
            and self.lines != other.lines
            and other.lines.start in self.lines
            and other.lines.stop - 1 in self.lines
        )


def fingerprints(pages):
    """The fingerprinted functions of one query, from every page of its answer,
    refused unless the pages are whole: a partial answer would read as fewer
    duplicates than there are."""

    units = [unit for row in whole_rows(pages) if (unit := fingerprinted(row))]
    if not units:
        raise ValueError("graph holds no fingerprinted function: the index is empty")
    return units


def whole_rows(pages):
    """Every row of the answer, once its pages agree on one exact total, the
    last says nothing more follows, and the rows add up to it."""

    rows, total = [], None
    for answer in map(page_answer, pages):
        if answer.get("total_relation") != "eq" or total not in (None, answer.get("total")):
            raise ValueError("graph total is not exact")
        total = answer["total"]
        rows += answer["rows"]
    if total is None or (pages[-1] and json.loads(pages[-1]["content"][0]["text"]).get("has_more")):
        raise ValueError("graph answer is not whole")
    if len(rows) != total:
        raise ValueError("graph row count mismatch")
    return rows


def page_answer(payload):
    """One page's answer, refused when the query failed or answered other columns."""

    if payload.get("isError"):
        raise ValueError("graph query failed")
    answer = json.loads(payload["content"][0]["text"])
    if answer.get("columns") != COLUMNS:
        raise ValueError("unexpected graph columns")
    return answer


def fingerprinted(row):
    """The unit a well-formed row names, or None for a body the graph left
    too small to compare without a fingerprint."""

    if len(row) != 6 or not all(isinstance(cell, str) for cell in row) or not row[0] or not row[1]:
        raise ValueError("malformed function row")
    path, name, owner, fp, start, end = row
    if not (start.isdigit() and end.isdigit() and int(start) <= int(end)):
        raise ValueError("malformed function lines")
    if not fp:
        return None
    # 64 slots of 8 hex digits; the query answers all but the last digit,
    # so the last slot compares on its first seven, as the graph's own
    # SIMILAR_TO scores agree.
    if not re.fullmatch(f"[0-9a-f]{{{SLOTS * 8 - 1},{SLOTS * 8}}}", fp):
        raise ValueError("malformed fingerprint")
    slots = tuple(fp[i : i + 8] for i in range(0, SLOTS * 8, 8))
    return Unit(path, name, owner.rsplit(".", 1)[-1], slots, range(int(start), int(end) + 1))


def near_pairs(units):
    """Each pair of same-language units whose fingerprints agree on THRESHOLD
    of their slots. Agreeing on 55 of 64 slots leaves at most 9 that differ,
    so cut into 10 bands, every such pair matches whole on at least one band:
    banding finds every such pair, never a sample of them, and wide bands
    leave few candidates to compare. A unit and one defined inside it never
    pair: the graph reads the inner body into both fingerprints."""

    agreeing = THRESHOLD * SLOTS
    bands = SLOTS - math.ceil(agreeing) + 1
    edges = [SLOTS * band // bands for band in range(bands + 1)]
    # Only units of one language pair, so the language is part of the bucket.
    buckets = defaultdict(list)
    for index, unit in enumerate(units):
        language = Path(unit.path).suffix
        for band, (start, end) in enumerate(pairwise(edges)):
            buckets[(language, band, unit.slots[start:end])].append(index)
    seen = set()
    for members in buckets.values():
        for i, j in combinations(members, 2):
            if (i, j) in seen:
                continue
            seen.add((i, j))
            a, b = units[i], units[j]
            if a.encloses(b) or b.encloses(a):
                continue
            if sum(map(eq, a.slots, b.slots, strict=True)) >= agreeing:
                yield a, b


TEST = re.compile(r"(^|/)(test_[^/]*|tests|[^/]*_tests)\.py$|(^|/)tests/|_test\.go$")


def is_test(unit):
    return bool(TEST.search(unit.path)) or (unit.path.endswith(".py") and unit.name.startswith("test_"))


def generated(root: Path, paths: Iterable[str]) -> set[str]:
    """Those of ``paths`` a task declares it writes, which .gitattributes marks
    and its drift gate holds to that task's own output."""

    asked = subprocess.run(
        ["git", "check-attr", "-z", "--stdin", "linguist-generated"],
        cwd=root,
        input="\0".join(sorted(paths)),
        check=True,
        capture_output=True,
        text=True,
    )
    answers = asked.stdout.split("\0")
    return {path for path, value in zip(answers[::3], answers[2::3], strict=False) if value == "set"}


def similar_pairs(root: Path, pages: list[dict]) -> list[str]:
    """Every near-duplicate pair outside tests, as its baseline line, sorted.
    Two functions of generated files are no pair: their one source is what
    they are generated from."""

    units = [unit for unit in fingerprints(pages) if not is_test(unit)]
    written = generated(root, {unit.path for unit in units})
    return sorted(
        {
            " <> ".join(sorted((a.label(), b.label())))
            for a, b in near_pairs(units)
            if a.path not in written or b.path not in written
        }
    )
