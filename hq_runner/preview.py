"""What a run's playbook wrote of what it changes, or would change in check
mode, one file per machine in the directory the worker hands it
(``PREVIEW_DIR``), as AWX keeps a job's stdout and CI a job's artifact: the
report carries it whole beside the run's outcome, never through ``set_stats``.

A file is kept whole or left out whole, never cut, so what HQ shows of a
machine is everything the playbook wrote of it or nothing.
"""

import os
import stat
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import contract
from .events import ELSEWHERE, PAST_BOUNDS, strike

# The environment variable naming the directory, on the controller, a run's
# playbook writes each machine's file in, named as the run's hosts name it.
PREVIEW_DIR = "HQ_PREVIEW_DIR"
# The most bytes, in UTF-8, of every
# machine's text of one run together.
PREVIEW_BYTES = contract.limit("PreviewText", "maxLength")
# Why a file is not reported beyond the reasons a stated part has.
NOT_A_FILE = "not a regular file"


def handed(directory: Path) -> dict[str, bytes | None]:
    """Each file a playbook wrote in ``directory``, by name: its bytes, read
    to one past ``PREVIEW_BYTES``, or None for one that is no regular file.
    A link is never followed."""

    found: dict[str, bytes | None] = {}
    for entry in os.scandir(directory):
        try:
            descriptor = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            found[entry.name] = None
            continue
        with os.fdopen(descriptor, "rb") as handle:
            regular = stat.S_ISREG(os.fstat(handle.fileno()).st_mode)
            data = handle.read(PREVIEW_BYTES + 1) if regular else b""
        found[entry.name] = data if regular else None
    return found


@dataclass(frozen=True, slots=True)
class Preview:
    """Each machine's text a report carries, and how many files were left out and why."""

    texts: dict[str, str] = field(default_factory=dict)
    left_out: dict[str, int] = field(default_factory=dict)


def kept(files: Mapping[str, bytes | None], hosts: Collection[str], secrets: Collection[str] = ()) -> Preview:
    """The files of ``hosts`` alone, each struck of ``secrets``, in the order
    of ``hosts`` while together they fit ``PREVIEW_BYTES``."""

    texts: dict[str, str] = {}
    left_out: dict[str, int] = {}

    def leave_out(why: str, count: int = 1) -> None:
        if count:
            left_out[why] = left_out.get(why, 0) + count

    leave_out(ELSEWHERE, len(files.keys() - set(hosts)))
    room = PREVIEW_BYTES
    for host in hosts:
        if host not in files:
            continue
        if (data := files[host]) is None:
            leave_out(NOT_A_FILE)
            continue
        text = strike(data.decode("utf-8", errors="replace"), secrets)
        size = len(text.encode())
        if size > room:
            leave_out(PAST_BOUNDS)
            continue
        room -= size
        texts[host] = text
    return Preview(texts, left_out)
