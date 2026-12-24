"""An ASGI application served on a Unix socket only this account can reach.

The socket is the authorization: this account's own, mode 0600, in a directory
nobody else can enter, and a peer the kernel does not name as this account is
dropped before a byte of its request is read. Each rule fails closed. Nothing
here listens on a network address, and the application is given to no other
listener.
"""

import asyncio
import contextlib
import logging
import os
import socket
import stat
import threading
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, override

import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol

from hq_bridge.protocol import peer_uid

# Lazily: the image's server is built on this module's listener and protocol.
lazy from hq.config.serve import GRACEFUL_SHUTDOWN_SECONDS

logger = logging.getLogger("severino.unix_server")

SOCKET_MODE = 0o600
# How long the server may take to start accepting before the caller is told it did not.
START_SECONDS = 10.0
# Calls in flight at once; the next is answered 503.
CONCURRENT_CALLS = 32


class SocketRefused(RuntimeError):
    """The socket's path cannot be served safely."""


class Answering:
    """The one moment this process begins to answer for HQ: at once, or, started beside a web that
    still does, once it holds HQ's port. What ``serving`` serves is at its path from then on."""

    def __init__(self) -> None:
        self._waiting: list[Callable[[], None]] | None = None

    def wait(self) -> None:
        self._waiting = []

    def then(self, publish: Callable[[], None]) -> None:
        if self._waiting is None:
            publish()
        else:
            self._waiting.append(publish)

    def begin(self) -> None:
        waiting, self._waiting = self._waiting or [], None
        for publish in waiting:
            publish()


ANSWERING = Answering()


def private_listener(path: str, *, backlog: int = 64, mode: int = SOCKET_MODE) -> tuple[socket.socket, tuple[int, int]]:
    """Bind and listen on ``path``, or refuse; the listener and the file it bound.

    The directory must be this account's, a real directory, and closed to
    group and other, but for root's group, which may enter it. Whatever is at the path must be this account's own
    socket, left by a previous run; it is replaced. Anything else is refused.
    The file is named by its device and inode, so its server removes that
    file alone, never one a later server bound at the same path.
    """

    if not Path(path).is_absolute() or os.path.normpath(path) != path:
        raise SocketRefused("The socket path is not an absolute, normal path.")
    directory = str(Path(path).parent)
    owner = os.geteuid()
    try:
        held = os.lstat(directory)
    except OSError as exc:
        raise SocketRefused("The socket's directory does not exist.") from exc
    if not stat.S_ISDIR(held.st_mode):
        raise SocketRefused("The socket's directory is not a directory.")
    if held.st_uid != owner:
        raise SocketRefused("The socket's directory belongs to another account.")
    # Root enters any directory, and by its group where it holds no capability.
    if stat.S_IMODE(held.st_mode) & (0o067 if held.st_gid == 0 else 0o077):
        raise SocketRefused("The socket's directory is open to another account.")
    if replaceable(path):
        Path(path).unlink()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        # bind refuses a path that exists, so nothing placed here in between is adopted.
        listener.bind(path)
        # Before listen: nothing can connect until the mode is the one served.
        Path(path).chmod(mode)
        bound = os.lstat(path)
        listener.listen(backlog)
    except OSError as exc:
        listener.close()
        raise SocketRefused("The socket could not be bound.") from exc
    listener.setblocking(False)
    return listener, (bound.st_dev, bound.st_ino)


def replaceable(path: str) -> bool:
    """Whether this account's own socket is at ``path``; anything else there is refused."""

    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.geteuid():
        raise SocketRefused("The socket path holds something that is not this account's socket.")
    return True


class PeerCheckedProtocol(H11Protocol):
    """HTTP/1.1 for peers that are this account; anyone else is disconnected unheard."""

    @override
    def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]  # uvicorn narrows the transport too
        super().connection_made(transport)
        peer = peer_uid(transport.get_extra_info("socket"))
        if peer != os.geteuid():
            logger.warning("unix_server.peer_refused uid=%s", "unknown" if peer is None else peer)
            transport.abort()


def remove_bound(path: str, bound: tuple[int, int]) -> None:
    """Remove the socket at ``path`` while it is still the file ``bound`` names."""

    with contextlib.suppress(OSError):
        held = os.lstat(path)
        if (held.st_dev, held.st_ino) == bound:
            Path(path).unlink()


@contextlib.asynccontextmanager
async def serving(application: Any, path: str) -> AsyncIterator[None]:
    """Serve ``application`` on the private socket at ``path`` for the life of the block.

    The server runs on a thread and an event loop of its own, so it shares
    neither a listener nor a routing table with whatever the caller serves.
    It is accepting when the block is entered, at ``path`` once this process
    answers for HQ (``ANSWERING``), and the socket it bound is gone when the
    block is left, unless another server has bound the path since.
    """

    beside = path + ".next"
    replaceable(path)
    listener, bound = private_listener(beside)

    def publish() -> None:
        replaceable(path)
        Path(beside).rename(path)

    config = uvicorn.Config(
        application,
        http=PeerCheckedProtocol,
        ws="none",
        lifespan="off",
        log_config=None,
        limit_concurrency=CONCURRENT_CALLS,
        # The web's lifespan ends with this server, so HQ's stop waits on it.
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, name="unix-server", daemon=True)
    thread.start()
    try:
        waited = 0.0
        while not server.started:
            if not thread.is_alive() or waited >= START_SECONDS:
                raise SocketRefused("The socket's server did not start.")
            await asyncio.sleep(0.01)
            waited += 0.01
        ANSWERING.then(publish)
        logger.info("unix_server.listening")
        yield
    finally:
        server.should_exit = True
        await asyncio.to_thread(thread.join)
        for held in (beside, path):
            remove_bound(held, bound)
