"""A request never waits on anything outside the process.

Held by the interpreter rather than a list of names: while a request is served,
the audit event (PEP 578) of any connection, name lookup, process or sleep
raises ``OutboundInRequest`` before the call leaves, so a view cannot come to
wait by importing something new. ``outbound_allowed`` holds every exception,
with why, and lets only the places that wait import it.

It raises where a developer sees it (``SEVERINO_STRICT_REQUESTS``). A served
page never fails for it: the call goes, and is kept as its request's error.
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

from . import outbound_allowed

logger = logging.getLogger("severino.request")

# What a request may not do: reach a network, resolve a name, start a process,
# or sleep. Named by the interpreter's own audit events, so every library that
# does one of these raises it.
REFUSED_EVENTS = frozenset(
    {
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
_let_through: ContextVar[dict[str, OutboundInRequest]] = ContextVar("hq_outbound_let_through")


class OutboundInRequest(RuntimeError):
    """A request tried to wait on something outside the process."""


@contextmanager
def serving(request: Any) -> Iterator[None]:
    """Mark everything inside as part of serving ``request``."""

    let_through: dict[str, OutboundInRequest] = {}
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
    if event not in REFUSED_EVENTS:
        return
    request = outbound_allowed.serving.get()
    if not request or outbound_allowed.entered.get() or _sends_nothing(event, args):
        return
    reached = OutboundInRequest(
        f"{request} tried {event}. A request never waits on anything outside the "
        "process: ask the controller for a reading or start a job, and answer at once."
    )
    if settings.SEVERINO_STRICT_REQUESTS:
        raise reached
    if event not in (let_through := _let_through.get()):
        let_through[event] = reached.with_traceback(_led_here())


@functools.cache
def install() -> None:
    """Add the audit hook, once for the life of the process."""

    sys.addaudithook(_hook)
