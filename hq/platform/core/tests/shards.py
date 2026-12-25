"""A CI job's share of a browser gate, when CI runs it as several jobs side by side.

A job is told its share as ``HQ_SHARD=i/n``; with none set it is the
whole gate. A sweep runs in every share and keeps its share of what it reads
(``share``); every other test runs in one share, chosen by its id
(``runs_here``). Either way each item lands in exactly one of the n shares, so
the shares together run what the whole gate runs. A sweep is a test marked
``@sweep``, keeping its share of the pages.

Django hands a parallel worker a whole class, so a sweep that is a class of
its own would run on one core. A class that says ``spread`` is dealt again
across the run's workers: the runner makes a class of it for each
(``parts``), which keeps its part of the job's share (``within``).

GitHub's matrix has no sharding of its own and Django's runner none either;
Playwright's ``--shard`` belongs to its own test runner, which HQ does not use.
"""

import copyreg
import os
import re
import zlib
from collections.abc import Callable, Iterable, Mapping
from functools import cache
from typing import Any
from unittest import TestCase

from django.test import tag

from hq.platform.core.heavy import TAG

VARIABLE = "HQ_SHARD"


def shard(environ: Mapping[str, str] = os.environ) -> tuple[int, int]:
    """This job's share as ``(i, n)``, from 1: ``(1, 1)`` when none is set."""

    said = environ.get(VARIABLE, "")
    if not said:
        return 1, 1
    found = re.fullmatch(r"([1-9]\d*)/([1-9]\d*)", said)
    if not found or int(found[1]) > int(found[2]):
        raise ValueError(f"{VARIABLE} must be i/n with 1 <= i <= n, not {said!r}")
    return int(found[1]), int(found[2])


def _turn(test_id: str) -> int:
    return zlib.crc32(test_id.encode())


def runs_here(test_id: str, at: tuple[int, int] | None = None) -> bool:
    """Whether the test ``test_id`` names runs in this share."""

    index, total = at or shard()
    return _turn(test_id) % total == index - 1


def share[T](items: Iterable[T], test_id: str, at: tuple[int, int] | None = None) -> list[T]:
    """This share's items of a sweep: every n-th, starting where the sweep's
    id turns, so the shares of several short sweeps do not all start in the
    first share."""

    index, total = at or shard()
    start = (index - 1 - _turn(test_id)) % total
    return list(items)[start::total]


def sweep[F: Callable[..., Any]](test: F) -> F:
    """Marks a test that reads its pages through ``BrowserGate.mine``: it runs
    in every share, each reading its own share of the pages. Whole, it is heavy (``hq.platform.core.heavy``)."""

    vars(test)["sweeps"] = True
    return tag(TAG)(test)


def sweeps(test: Any) -> bool:
    return getattr(getattr(test, getattr(test, "_testMethodName", ""), None), "sweeps", False)


def within(part: tuple[int, int], at: tuple[int, int] | None = None) -> tuple[int, int]:
    """Part ``(k, m)`` of this job's share, as a share of the whole gate: the
    m parts of a share deal out its items, each to one of them."""

    (index, total), (turn, parts) = at or shard(), part
    return index + total * (turn - 1), total * parts


class _Part(type):
    """The type of a class ``part_of`` makes. No module holds one by name, so
    it pickles to a worker as the call that makes it there."""


@cache
def part_of(kind: type[TestCase], turn: int, parts: int) -> type[TestCase]:
    """``kind`` keeping one part of what it reads, under ``kind``'s own name:
    a finding, a failure and the label that runs it again are the class's."""

    named = {"__module__": kind.__module__, "__qualname__": kind.__qualname__, "part": (turn, parts)}
    return _Part(kind.__name__, (kind,), named)


copyreg.pickle(_Part, lambda made: (part_of, (made.__base__, *made.part)))  # type: ignore[attr-defined]  # part_of's


def parts(test: TestCase, workers: int) -> list[TestCase]:
    """``test`` for each of ``workers`` to run a part of, when it is a sweep
    of a class that says ``spread``, else ``test`` alone."""

    if workers < 2 or not getattr(test, "spread", False) or not sweeps(test):
        return [test]
    return [part_of(type(test), turn, workers)(test._testMethodName) for turn in range(1, workers + 1)]
