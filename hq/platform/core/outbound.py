"""Nothing outside the process is waited on while somebody waits here: a request
being served, or every other writer while a thread holds the write lock.

Held by the interpreter rather than a list of names: the audit event (PEP 578)
of any connection, name lookup, process or sleep raises ``OutboundInRequest``
or ``OutboundInWrite`` before the call leaves, so no code can come to wait by
importing something new. ``outbound_allowed`` holds every exception a request
has, with why, and lets only the places that wait import it. The write lock
has none, on a request or off it.

It raises where a developer sees it (``SEVERINO_STRICT_REQUESTS``). In
production neither a page nor a job fails for it: the call goes, and is kept as
its request's error, or logged once for its operation off a request.
"""

import functools
import inspect
import logging
import socket
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from types import TracebackType
from typing import Any

from django.conf import settings
from django.db import connections

from . import bound_operation, outbound_allowed
from .outbound_events import FETCH
lazy from . import database

logger = logging.getLogger("severino.request")

# What is refused: to reach a network, resolve a name, start a process, or
# sleep. Named by the interpreter's own audit events, so every library that
# does one of these raises it, and by the one HQ's own read raises.
REFUSED_EVENTS = frozenset(
    {
        FETCH,
        "socket.connect",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
        "subprocess.Popen",
        "os.system",
        "os.posix_spawn",
        "os.exec",
        "time.sleep",
    }
)

# The first of each event the request being served was let through, logged once it is answered.
_let_through: ContextVar[dict[str, RuntimeError]] = ContextVar("hq_outbound_let_through")
# The operation, off a request, whose wait under the write lock was logged last.
_logged: ContextVar[str | None] = ContextVar("hq_outbound_logged", default=None)


class OutboundInRequest(RuntimeError):
    """A request tried to wait on something outside the process."""


class OutboundInWrite(RuntimeError):
    """A thread holding the write lock tried to wait on something outside the process."""


@contextmanager
def serving(request: Any) -> Iterator[None]:
    """Mark everything inside as part of serving ``request``."""

    let_through: dict[str, RuntimeError] = {}
    with outbound_allowed.serving.set(f"{request.method} {request.path}"), _let_through.set(let_through):
        yield
    for event, reached in let_through.items():
        logger.error(str(reached), exc_info=reached, extra={"event": "outbound.in_request", "audit_event": event})


def serving_request() -> str:
    """The request this context is serving ("POST /example/"), or ""."""

    return outbound_allowed.serving.get()


def _sends_nothing(event: str, args: tuple[Any, ...]) -> bool:
    """A datagram socket's connect only records where it would send: no packet
    leaves and nothing is waited for (how HQ learns its own addresses)."""

    # socket.connect is raised with the socket itself first.
    return event == "socket.connect" and args[0].type == socket.SOCK_DGRAM


def _holds_write_lock() -> bool:
    """Whether this thread keeps every other writer waiting. A block a
    ``TestCase`` wraps its tests in, which Django marks, is nobody's work."""

    opened = (block for connection in connections.all(initialized_only=True) for block in connection.atomic_blocks)
    return any(not getattr(block, "_from_testcase", False) for block in opened) and database.holds_write_lock()


def _led_here() -> TracebackType | None:
    """The calls that led to the hook's caller, as an error raised there would carry them."""

    hook = inspect.currentframe()
    frame = hook.f_back.f_back if hook and hook.f_back else None
    led: TracebackType | None = None
    while frame is not None:
        led = TracebackType(led, frame, frame.f_lasti, frame.f_lineno)
        frame = frame.f_back
    return led


def _hook(event: str, args: tuple[Any, ...]) -> None:
    if event not in REFUSED_EVENTS or _sends_nothing(event, args):
        return
    request = outbound_allowed.serving.get()
    reached: RuntimeError
    if request and not outbound_allowed.entered.get():
        reached = OutboundInRequest(
            f"{request} tried {event}. A request never waits on anything outside the "
            "process: ask the controller for a reading or start a job, and answer at once."
        )
    elif _holds_write_lock():
        reached = OutboundInWrite(
            f"{request or 'Work'} tried {event} while holding the write lock, which every other "
            "writer waits for: ask first, then open the transaction that stores the answer."
        )
    else:
        return
    if settings.SEVERINO_STRICT_REQUESTS:
        raise reached
    if request:
        if event not in (let_through := _let_through.get()):
            let_through[event] = reached.with_traceback(_led_here())
        return
    bound = bound_operation.OPERATION.get()
    operation = bound.operation_id if bound is not None else ""
    if operation != _logged.get():
        _logged.set(operation)
        reached = reached.with_traceback(_led_here())
        logger.error(str(reached), exc_info=reached, extra={"event": "outbound.in_write", "audit_event": event})


@functools.cache
def install() -> None:
    """Add the audit hook, once for the life of the process."""

    sys.addaudithook(_hook)
