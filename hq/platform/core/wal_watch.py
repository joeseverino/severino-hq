"""A wait that ends when any process commits to a SQLite database.

In WAL mode every commit appends its frames to ``<database>-wal`` with a
write (sqlite.org/wal.html), whichever process commits, and every process on
one WAL database shares one host, since the log's index is shared memory.
So the kernel's file events, inotify on Linux and kqueue on the Mac, see
every commit with no cooperation from the writer. Only the wait comes from
here: what was committed is read from the database (``PRAGMA data_version``
and ``core.revisions``), so a wake with nothing new behind it costs one read.

The log is watched through its directory, by name. A checkpoint that
truncates it, or the last connection's close that deletes it, leaves the
watch in place for the next commit, which writes it again. An event that lands
while nobody waits is queued by the kernel, so a commit between two waits ends
the second at once.
"""

import math
import os
import select
import sys
from contextlib import suppress
from pathlib import Path
from time import monotonic
from types import TracebackType

if sys.platform != "darwin":
    import ctypes
    import struct

    # inotify(7). The flags of inotify_init1 are the file status flags they name.
    IN_MODIFY = 0x002
    IN_MOVED_TO = 0x080
    IN_CREATE = 0x100
    IN_Q_OVERFLOW = 0x4000
    # struct inotify_event: wd, mask, cookie, len, then len bytes of name.
    EVENT = struct.Struct("iIII")
    _libc = ctypes.CDLL(None, use_errno=True)
    _libc.inotify_init1.argtypes = [ctypes.c_int]
    _libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]


class Watch:
    """The write-ahead log of the database at ``database``, watched until closed."""

    def __init__(self, database: Path) -> None:
        self._log = database.with_name(f"{database.name}-wal")
        # Readable once rung, until the wait it ends reads it.
        self._bell, self._ringer = os.pipe()
        self._open()

    def ring(self) -> None:
        """End the wait in progress, or the next one."""

        with suppress(OSError):
            os.write(self._ringer, b"\0")

    def wait(self, timeout: float | None) -> bool:
        """Whether the log was written before ``timeout`` seconds passed (never,
        when None) or the watch was rung."""

        deadline = None if timeout is None else monotonic() + timeout
        while True:
            left = None if deadline is None else max(0.0, deadline - monotonic())
            woken = self._woken(left)
            if woken is not None:
                return woken
            if left == 0:
                return False

    def _answered(self) -> bool:
        """Every ring so far read, so the next wait waits again."""

        os.read(self._bell, 4096)
        return False

    def __enter__(self) -> Watch:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        self._close()
        os.close(self._bell)
        os.close(self._ringer)

    if sys.platform == "darwin":

        def _open(self) -> None:
            self._queue = select.kqueue()
            # A directory's own write is a name made or removed in it.
            self._directory = os.open(self._log.parent, os.O_EVTONLY)
            self._file: int | None = None
            self._queue.control(
                [
                    select.kevent(self._bell, select.KQ_FILTER_READ, select.KQ_EV_ADD),
                    self._change(self._directory, select.KQ_NOTE_WRITE),
                ],
                0,
            )
            self._follow()

        @staticmethod
        def _change(fd: int, fflags: int) -> select.kevent:
            return select.kevent(fd, select.KQ_FILTER_VNODE, select.KQ_EV_ADD | select.KQ_EV_CLEAR, fflags)

        def _follow(self) -> None:
            """Watch the log the name now holds, which a closing connection may
            have deleted and an opening one made again."""

            if self._file is not None:
                # Closing a descriptor removes its events from Notifications.
                os.close(self._file)
                self._file = None
            try:
                self._file = os.open(self._log, os.O_EVTONLY)
            except FileNotFoundError:
                return
            written = select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME
            self._queue.control([self._change(self._file, written)], 0)

        def _woken(self, left: float | None) -> bool | None:
            events = self._queue.control(None, 4, left)
            if not events:
                return False
            if any(event.ident == self._bell for event in events):
                return self._answered()
            gone = select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME
            if any(event.ident == self._directory or event.fflags & gone for event in events):
                self._follow()
            return True

        def _close(self) -> None:
            if self._file is not None:
                os.close(self._file)
            os.close(self._directory)
            self._queue.close()

    else:

        def _open(self) -> None:
            self._name = os.fsencode(self._log.name)
            self._inotify = _libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            if self._inotify < 0:
                raise OSError(ctypes.get_errno(), "inotify_init1")
            mask = IN_MODIFY | IN_CREATE | IN_MOVED_TO
            if _libc.inotify_add_watch(self._inotify, os.fsencode(self._log.parent), mask) < 0:
                errno = ctypes.get_errno()
                os.close(self._inotify)
                raise OSError(errno, "inotify_add_watch", str(self._log.parent))
            self._poll = select.poll()
            self._poll.register(self._bell, select.POLLIN)
            self._poll.register(self._inotify, select.POLLIN)

        def _woken(self, left: float | None) -> bool | None:
            ready = {fd for fd, _ in self._poll.poll(None if left is None else math.ceil(left * 1000))}
            if not ready:
                return False
            if self._bell in ready:
                return self._answered()
            # Another file in the directory changed: wait on.
            return True if self._drained() else None

        def _drained(self) -> bool:
            """Whether the events queued so far, every one read, name the log."""

            named = False
            while True:
                try:
                    events = os.read(self._inotify, 64 * 1024)
                except BlockingIOError:
                    return named
                offset = 0
                while offset < len(events):
                    _watch, mask, _cookie, length = EVENT.unpack_from(events, offset)
                    start = offset + EVENT.size
                    name = events[start : start + length].rstrip(b"\0")
                    named = named or bool(mask & IN_Q_OVERFLOW) or name == self._name
                    offset = start + length

        def _close(self) -> None:
            os.close(self._inotify)
