"""The order writers take SQLite's one write lock in, which SQLite does not keep.

A connection waiting for the lock sleeps and tries again, so one that commits
and begins again at once beats it every time. Here each writer takes a place
behind every writer already waiting, and tries for the lock only when none is
ahead: the ticket lock, held across processes as byte locks on a file beside
the database. A writer that commits and begins again is then behind whoever
waited, and passes nobody twice. The lock itself stays SQLite's.

A place belongs to the open file, not the process, so two threads of one
process queue too, and the kernel gives it up when its holder dies.
"""

import fcntl
import os
import struct
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager

# Held only while a place is chosen; the places are the bytes after it.
DOOR = 0
# The commands for a lock that belongs to an open file, by the numbers each
# system's ABI fixes (Linux's asm-generic/fcntl.h, macOS's sys/fcntl.h): uv's
# Python for Linux is built on headers older than their names in ``fcntl``.
# And the C ``struct flock``, whose fields each orders its own way.
_LINUX = sys.platform == "linux"
_QUERY, _SET, _WAIT = (36, 37, 38) if _LINUX else (92, 90, 91)
_FLOCK = struct.Struct("hhqqi0q" if _LINUX else "qqihh")


def _lock(file: int, command: int, kind: int, start: int, length: int) -> tuple[int, int, int]:
    """Ask for a byte lock; a query answers the kind, start and length of one in the way."""

    whence = os.SEEK_SET
    fields = (kind, whence, start, length, 0) if _LINUX else (start, length, 0, kind, whence)
    answer = _FLOCK.unpack(fcntl.fcntl(file, command, _FLOCK.pack(*fields)))
    return (answer[0], answer[2], answer[3]) if _LINUX else (answer[3], answer[0], answer[1])


def _taken(file: int, start: int, length: int) -> int | None:
    """Where the place another writer holds in this range ends, if one does (a length of 0 is the rest)."""

    kind, held, size = _lock(file, _QUERY, fcntl.F_WRLCK, start, length)
    return None if kind == fcntl.F_UNLCK else held + size


def _choose(file: int) -> int:
    """Hold the first place behind every one held."""

    _lock(file, _WAIT, fcntl.F_WRLCK, DOOR, 1)
    place = DOOR + 1
    while (end := _taken(file, place, 0)) is not None:
        place = end
    _lock(file, _SET, fcntl.F_WRLCK, place, 1)
    _lock(file, _SET, fcntl.F_UNLCK, DOOR, 1)
    return place


@contextmanager
def queued(database: str) -> Iterator[Callable[[], bool]]:
    """Hold a place in the queue for ``database`` within the block, given whether it is first.

    A database with no file is one connection's, or shared with no other
    process, and has no queue. Nor has one whose directory takes no file: its
    writers wait as SQLite has them, since the queue decides only their order.
    """

    try:
        file = os.open(f"{database}-queue", os.O_RDWR | os.O_CREAT, 0o600) if on_disk(database) else None
    except OSError:
        file = None
    if file is None:
        yield lambda: True
        return
    try:
        place = _choose(file)
        yield lambda: place == DOOR + 1 or _taken(file, DOOR + 1, place - DOOR - 1) is None
    finally:
        # Given up by name: closing would leave it with a child forked meanwhile.
        _lock(file, _SET, fcntl.F_UNLCK, 0, 0)
        os.close(file)


def on_disk(database: str) -> bool:
    return bool(database) and database != ":memory:" and not str(database).startswith("file:")
